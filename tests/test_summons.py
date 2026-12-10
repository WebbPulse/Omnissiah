"""Tests for summons routing: scope SME or ad-hoc SME, and the events a summons wakes."""

from datetime import UTC, datetime

import pytest

from omnissiah.core.events import event_key
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentId,
    Event,
    Issue,
    IssueKey,
    Scope,
    Status,
    StatusCategory,
    WakeReason,
)
from omnissiah.core.registry import ADHOC_AGENT_ID
from omnissiah.core.summons import (
    Summons,
    SummonsKind,
    route_summons,
    summons_event,
    summons_owner,
    without_scope_entries,
)

WHEN = datetime(2026, 12, 9, 12, tzinfo=UTC)
TODO = Status("Todo", StatusCategory.UNSTARTED)
PERSON = Actor("user-1", "tyler", ActorKind.HUMAN)
WEB_SME = AgentId("project-WEB")
PLATFORM_SME = AgentId("initiative-PLATFORM")
OWNERS = (
    (WEB_SME, Scope(project_ids=frozenset({"WEB"}))),
    (PLATFORM_SME, Scope(project_ids=frozenset({"WEB", "UI"}))),
)


def _issue(key: str, project_id: str | None) -> Issue:
    """Build an issue in a project.

    Args:
        key: The issue key.
        project_id: The project, or None for none.

    Returns:
        The issue.
    """
    return Issue(IssueKey(key), f"{key} title", TODO, project_id=project_id)


def _summons(kind: SummonsKind, issue: Issue, upstream_id: str = "up-1") -> Summons:
    """Build a summons from the tracker.

    Args:
        kind: How the agent was summoned.
        issue: The issue.
        upstream_id: The summoning change's upstream ID.

    Returns:
        The summons.
    """
    return Summons(kind, issue, upstream_id, WHEN, "standupless", actor=PERSON)


@pytest.mark.parametrize("kind", list(SummonsKind))
def test_out_of_scope_summons_routes_to_the_adhoc_sme(kind: SummonsKind) -> None:
    """A delegation, assignment or mention on an issue no scope holds wakes the ad-hoc SME."""
    event = route_summons(_summons(kind, _issue("CAR-1", "CAR")), OWNERS)
    assert event.agent_id == ADHOC_AGENT_ID
    assert event.issue == "CAR-1"


@pytest.mark.parametrize("kind", list(SummonsKind))
def test_in_scope_summons_routes_to_the_scope_sme(kind: SummonsKind) -> None:
    """A summons on an issue an enabled scope holds wakes that scope's SME."""
    event = route_summons(_summons(kind, _issue("UI-3", "UI")), OWNERS)
    assert event.agent_id == PLATFORM_SME


def test_first_owner_whose_scope_holds_the_issue_wins() -> None:
    """When two scopes hold the issue, the earlier, more specific owner gets the summons."""
    assert summons_owner(_issue("WEB-2", "WEB"), OWNERS) == WEB_SME
    assert summons_owner(_issue("WEB-2", "WEB"), OWNERS[::-1]) == PLATFORM_SME


def test_no_owners_routes_everything_to_the_adhoc_sme() -> None:
    """With no enabled scope at all, every summons goes to the ad-hoc SME."""
    assert summons_owner(_issue("WEB-2", "WEB"), ()) == ADHOC_AGENT_ID
    assert summons_owner(_issue("X-1", None), ()) == ADHOC_AGENT_ID


def test_delegation_and_mention_share_the_existing_key_recipes() -> None:
    """A delegation summons is keyed by its agent session and a mention by its comment."""
    issue = _issue("CAR-1", "CAR")
    delegated = summons_event(_summons(SummonsKind.DELEGATION, issue, "session-9"), WEB_SME)
    mentioned = summons_event(_summons(SummonsKind.MENTION, issue, "comment-4"), WEB_SME)
    assert delegated.reason is WakeReason.DELEGATION
    assert delegated.event_id == event_key(WakeReason.DELEGATION, "standupless", "session-9")
    assert mentioned.reason is WakeReason.MENTION
    assert mentioned.event_id == event_key(WakeReason.COMMENT, "standupless", "comment-4")


def test_assignment_wakes_as_delegation_keyed_apart_from_sessions() -> None:
    """An assignment wakes with the delegation reason under its own key."""
    issue = _issue("CAR-1", "CAR")
    event = summons_event(_summons(SummonsKind.ASSIGNMENT, issue, "act-7"), ADHOC_AGENT_ID)
    assert event.reason is WakeReason.DELEGATION
    assert event.event_id == event_key(
        WakeReason.DELEGATION, "standupless", "assigned", "CAR-1", "act-7"
    )
    assert event.event_id != event_key(WakeReason.DELEGATION, "standupless", "act-7")


def test_summons_event_carries_the_issue_actor_and_time() -> None:
    """The event names the issue, who summoned, when, and falls back to the issue title."""
    issue = _issue("CAR-1", "CAR")
    event = summons_event(_summons(SummonsKind.MENTION, issue), ADHOC_AGENT_ID)
    assert event.subject == "CAR-1 title"
    assert event.actor == PERSON
    assert event.occurred_at == WHEN
    assert event.source == "standupless"
    worded = Summons(SummonsKind.MENTION, issue, "c-1", WHEN, "linear", subject="please look")
    assert summons_event(worded, ADHOC_AGENT_ID).subject == "please look"


def test_delegation_keeps_its_agent_session() -> None:
    """A summons that opened an agent session passes the session on to the event."""
    summons = Summons(
        SummonsKind.DELEGATION,
        _issue("CAR-1", "CAR"),
        "session-9",
        WHEN,
        "linear",
        agent_session_id="session-9",
    )
    assert summons_event(summons, ADHOC_AGENT_ID).agent_session_id == "session-9"


@pytest.mark.parametrize(
    ("upstream_id", "source", "occurred_at"),
    [("", "linear", WHEN), ("c-1", "", WHEN), ("c-1", "linear", datetime(2026, 12, 9))],  # noqa: DTZ001
)
def test_summons_rejects_missing_identifiers_and_naive_times(
    upstream_id: str, source: str, occurred_at: datetime
) -> None:
    """A summons needs an upstream ID, a source and an aware time."""
    with pytest.raises(ValueError, match="summons"):
        Summons(SummonsKind.MENTION, _issue("CAR-1", "CAR"), upstream_id, occurred_at, source)


def test_scope_entry_events_are_dropped_and_others_kept_in_order() -> None:
    """An issue entering a scope wakes nothing; every other event passes through."""

    def event(reason: WakeReason, upstream_id: str) -> Event:
        """Build an event.

        Args:
            reason: The wake reason.
            upstream_id: The upstream ID.

        Returns:
            The event.
        """
        return Event(event_key(reason, "s", upstream_id), WEB_SME, reason, WHEN)

    entered = event(WakeReason.ISSUE_ENTERED_SCOPE, "a")
    comment = event(WakeReason.COMMENT, "b")
    delegated = event(WakeReason.DELEGATION, "c")
    assert without_scope_entries([entered, comment, entered, delegated]) == (comment, delegated)
    assert without_scope_entries([entered]) == ()
