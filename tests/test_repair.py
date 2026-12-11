"""Tests for routing pull request wakes to repairs and capping repair attempts."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from omnissiah.core.models import AgentId, Event, Wake, WakeReason
from omnissiah.core.repair import (
    Repair,
    RepairKind,
    RepairPolicy,
    count_attempts,
    over_cap,
    plan_repairs,
    render_repairs,
    repair_for,
    repair_limits,
)
from omnissiah.core.turn import REPAIR_HEADING, WAKE_PREAMBLE, render_wake
from tests.fakes import InMemoryRepairLedger

pytestmark = pytest.mark.anyio

AGENT = AgentId("sme-omni")
REPO = "WebbPulse/Omnissiah"
SOURCE = f"github:{REPO}"
NOW = datetime(2026, 12, 10, tzinfo=UTC)


def _event(
    reason: WakeReason, number: int | None = 7, *, source: str = SOURCE, event_id: str = "e"
) -> Event:
    """Build a forge event.

    Args:
        reason: Why it wakes the SME.
        number: The pull request it concerns, if any.
        source: The stream it came from.
        event_id: Its identifier.

    Returns:
        The event.
    """
    return Event(
        event_id=event_id,
        agent_id=AGENT,
        reason=reason,
        occurred_at=NOW,
        pull_request=number,
        source=source,
    )


def _wake(*events: Event) -> Wake:
    """Wrap events in a wake for the test SME.

    Args:
        *events: The events.

    Returns:
        The wake.
    """
    return Wake(agent_id=AGENT, events=events)


@pytest.mark.parametrize(
    ("reason", "kind"),
    [
        (WakeReason.CI_FAILED, RepairKind.FIX_CI),
        (WakeReason.PR_REVIEW, RepairKind.ANSWER_REVIEW),
        (WakeReason.COMMENT, RepairKind.ANSWER_REVIEW),
        (WakeReason.MENTION, RepairKind.ANSWER_REVIEW),
        (WakeReason.MERGE_CONFLICT, RepairKind.REBASE),
    ],
)
def test_each_pull_request_reason_routes_to_its_repair(
    reason: WakeReason, kind: RepairKind
) -> None:
    """A forge event on a pull request asks for the repair its reason names."""
    assert repair_for(_event(reason)) == Repair(kind, REPO, 7)


@pytest.mark.parametrize(
    "event",
    [
        _event(WakeReason.CI_PASSED),
        _event(WakeReason.PR_MERGED),
        _event(WakeReason.COMMENT, None),
        _event(WakeReason.COMMENT, source="standupless:OMNI"),
        _event(WakeReason.ISSUE_ENTERED_SCOPE),
    ],
)
def test_other_events_ask_for_no_repair(event: Event) -> None:
    """Passing checks, closes, tracker events and events without a pull request route nowhere."""
    assert repair_for(event) is None


def test_plan_repairs_lists_each_repair_once_in_arrival_order() -> None:
    """Repeated events for one repair collapse to the first."""
    wake = _wake(
        _event(WakeReason.PR_REVIEW, event_id="1"),
        _event(WakeReason.CI_FAILED, event_id="2"),
        _event(WakeReason.COMMENT, event_id="3"),
    )

    assert plan_repairs(wake) == (
        Repair(RepairKind.ANSWER_REVIEW, REPO, 7),
        Repair(RepairKind.FIX_CI, REPO, 7),
    )


def test_render_wake_carries_repair_guidance_before_the_events() -> None:
    """A repair wake gets guidance naming the pull request and the no-retry rule."""
    rendered = render_wake(_wake(_event(WakeReason.CI_FAILED)))

    assert rendered.startswith(f"{WAKE_PREAMBLE}\n\n{REPAIR_HEADING}\n\n{REPO}#7 (fix_ci)")
    assert "read_check_log" in rendered
    assert "file_follow_up" in rendered
    assert "Never re-run a check" in rendered
    assert rendered.index("comment_on_issue") < rendered.index('"events"')


def test_render_wake_without_repairs_is_unchanged() -> None:
    """A wake that asks for no repair carries no guidance."""
    rendered = render_wake(_wake(_event(WakeReason.CI_PASSED)))

    assert REPAIR_HEADING not in rendered


def test_guidance_covers_each_repair() -> None:
    """Rebase guidance names the lease and the continue step; review guidance the threads."""
    text = render_repairs(
        (Repair(RepairKind.REBASE, REPO, 1), Repair(RepairKind.ANSWER_REVIEW, REPO, 2))
    )

    assert "rebase_branch" in text
    assert "lease" in text
    assert "`continue`" in text
    assert "reply_to_review_thread" in text
    assert "resolve_review_thread" in text


async def test_capped_repairs_count_each_wake_and_pass_the_cap() -> None:
    """The fourth red CI wake on one pull request is over a cap of three."""
    ledger = InMemoryRepairLedger()
    policy = RepairPolicy(max_attempts=3)
    counts: dict[tuple[str, int], int] = {}
    for attempt in range(4):
        counts = await count_attempts(
            ledger, _wake(_event(WakeReason.CI_FAILED, event_id=str(attempt)))
        )
        if attempt < 3:
            assert over_cap(counts, policy) == {}

    assert over_cap(counts, policy) == {(REPO.casefold(), 7): 4}


async def test_review_answers_are_never_capped() -> None:
    """Answering reviews counts no attempt."""
    ledger = InMemoryRepairLedger()

    counts = await count_attempts(ledger, _wake(_event(WakeReason.PR_REVIEW)))

    assert counts == {}
    assert ledger.counts == {}


async def test_passing_ci_clears_the_capped_counts() -> None:
    """A green head starts both counts over, so successive good rebases never hit the cap."""
    ledger = InMemoryRepairLedger()
    await count_attempts(ledger, _wake(_event(WakeReason.CI_FAILED)))
    await count_attempts(ledger, _wake(_event(WakeReason.MERGE_CONFLICT)))
    await count_attempts(ledger, _wake(_event(WakeReason.CI_PASSED, 8)))
    assert len(ledger.counts) == 2

    await count_attempts(ledger, _wake(_event(WakeReason.CI_PASSED)))

    assert ledger.counts == {}


@pytest.mark.parametrize("reason", [WakeReason.PR_MERGED, WakeReason.PR_CLOSED])
async def test_merging_or_closing_clears_every_count(reason: WakeReason) -> None:
    """A finished pull request needs no more repairs."""
    ledger = InMemoryRepairLedger()
    await count_attempts(ledger, _wake(_event(WakeReason.CI_FAILED)))
    await count_attempts(ledger, _wake(_event(WakeReason.MERGE_CONFLICT)))

    await count_attempts(ledger, _wake(_event(reason)))

    assert ledger.counts == {}


async def test_repair_limits_escalate_once_and_hold_for_every_turn() -> None:
    """The wake that passes the cap escalates; later turns, whatever woke them, stay closed."""
    ledger = InMemoryRepairLedger()
    policy = RepairPolicy(max_attempts=1)
    key = (REPO.casefold(), 7)
    first = await repair_limits(ledger, AGENT, _wake(_event(WakeReason.CI_FAILED)), policy)
    crossing = await repair_limits(
        ledger, AGENT, _wake(_event(WakeReason.MERGE_CONFLICT, event_id="b")), policy
    )
    crossing_again = await repair_limits(
        ledger, AGENT, _wake(_event(WakeReason.MERGE_CONFLICT, event_id="c")), policy
    )
    tracker_turn = await repair_limits(ledger, AGENT, None, policy)

    assert first.exhausted == {}
    assert crossing.exhausted == {}
    assert crossing_again.exhausted == {key: 2}
    assert crossing_again.escalated == frozenset()
    assert tracker_turn.exhausted == {key: 2}
    assert tracker_turn.escalated == frozenset({key})


def test_policy_refuses_a_cap_below_one() -> None:
    """A cap of zero would forbid every repair, so it is refused."""
    with pytest.raises(ValueError, match="at least 1"):
        RepairPolicy(max_attempts=0)
