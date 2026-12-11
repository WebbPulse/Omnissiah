"""Tests for the comments and audit events a full daily budget produces."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.core import (
    Actor,
    ActorKind,
    AuditOutcome,
    BudgetRefusal,
    Event,
    Issue,
    IssueKey,
    Reservation,
    Status,
    StatusCategory,
    Wake,
    WakeReason,
)
from omnissiah.core.budget import BudgetAlarm, budget_pause_comment
from omnissiah.core.manifest import parse_manifest
from omnissiah.core.models import AgentId
from omnissiah.local import budget_notices
from omnissiah.local.budget_notices import (
    BudgetNotices,
    audited_alarms,
    open_budget,
    scope_caps,
)
from omnissiah.local.budget_store import SqliteBudget
from omnissiah.local.config import load_config
from tests.fakes import EPOCH, InMemoryAuditSink, InMemoryTracker, ManualClock

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.anyio

BOT = Actor(actor_id="bot", name="Omnissiah", kind=ActorKind.APP)
ALPHA = AgentId("alpha")
TODO = Status("Todo", StatusCategory.UNSTARTED)
REFUSAL = BudgetRefusal(scope_id="web", resets_at=EPOCH + timedelta(days=1))
MANIFEST = """\
version: 1
scopes:
  - id: web
    tracker: {kind: project, id: WEB}
    repos:
      - repo: WebbPulse/web
        paths: ["**"]
    checks: []
    model: claude-opus-5-5
    daily_budget_usd: 2.5
  - id: docs
    tracker: {kind: project, id: DOCS}
    repos:
      - repo: WebbPulse/docs
        paths: ["**"]
    checks: []
    model: claude-opus-5-5
    daily_budget_usd: 4
    enabled: false
  - id: site
    tracker: {kind: project, id: SITE}
    repos:
      - repo: WebbPulse/site
        paths: ["**"]
    checks: []
    model: claude-opus-5-5
"""
CONFIG = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "standupless"
workspace_id = "ws-1"
"""


def wake(*issues: str | None) -> Wake:
    """Build a wake with one event per issue.

    Args:
        issues: Each event's issue key, or None for an event about no issue.

    Returns:
        The wake.
    """
    events = tuple(
        Event(
            event_id=f"e{index}",
            agent_id=ALPHA,
            reason=WakeReason.COMMENT,
            occurred_at=EPOCH,
            issue=None if issue is None else IssueKey(issue),
        )
        for index, issue in enumerate(issues)
    )
    return Wake(agent_id=ALPHA, events=events)


def tracker(*keys: str) -> InMemoryTracker:
    """Build a tracker holding the given issues.

    Args:
        keys: The issue keys.

    Returns:
        The tracker.
    """
    held = InMemoryTracker(BOT)
    for key in keys:
        held.add_issue(Issue(IssueKey(key), "work", TODO, ""))
    return held


def comments(held: InMemoryTracker, key: str) -> list[str]:
    """List the bodies of an issue's comments.

    Args:
        held: The tracker.
        key: The issue key.

    Returns:
        The comment bodies, oldest first.
    """
    return [comment.body for comment in held.comments[IssueKey(key)]]


async def test_each_paused_issue_gets_one_comment_a_day(tmp_path: Path) -> None:
    """Every issue a refused wake was about is told once, however often the wake is refused."""
    clock = ManualClock()
    budget = SqliteBudget(tmp_path, 1_000, clock=clock)
    held = tracker("WEB-1", "WEB-2")
    notices = BudgetNotices(budget, held)
    await notices.paused(wake("WEB-1", "WEB-2", "WEB-1"), REFUSAL)
    await notices.paused(wake("WEB-1"), REFUSAL)
    body = budget_pause_comment(REFUSAL)
    assert comments(held, "WEB-1") == [body]
    assert comments(held, "WEB-2") == [body]
    clock.advance(timedelta(days=1))
    await notices.paused(wake("WEB-1"), REFUSAL)
    assert comments(held, "WEB-1") == [body, body]


async def test_a_wake_about_no_issue_only_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A refused wake with no issue posts nothing and logs why."""
    held = tracker()
    caplog.set_level(logging.INFO, logger=budget_notices.__name__)
    await BudgetNotices(SqliteBudget(tmp_path, 1_000, clock=ManualClock()), held).paused(
        wake(None), REFUSAL
    )
    assert held.comments == {}
    assert "nothing to comment on" in caplog.text


async def test_a_failed_comment_is_logged_and_not_retried_that_day(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A comment the tracker refuses is logged, and the issue is not told again that day."""
    held = tracker()
    notices = BudgetNotices(SqliteBudget(tmp_path, 1_000, clock=ManualClock()), held)
    await notices.paused(wake("WEB-9"), REFUSAL)
    assert "posting a budget pause comment failed" in caplog.text
    held.add_issue(Issue(IssueKey("WEB-9"), "work", TODO, ""))
    await notices.paused(wake("WEB-9"), REFUSAL)
    assert comments(held, "WEB-9") == []


@pytest.mark.parametrize(
    ("percent", "outcome"), [(80, AuditOutcome.DONE), (100, AuditOutcome.DENIED)]
)
async def test_the_80_and_100_percent_alarms_are_audited(
    percent: int, outcome: AuditOutcome
) -> None:
    """The 80% and 100% alarms become audit events naming the budget."""
    audit = InMemoryAuditSink()
    hook = audited_alarms(audit, ManualClock())
    await hook(BudgetAlarm(EPOCH.date(), percent, 2_000_000, 2_500_000, "web"))
    await hook(BudgetAlarm(EPOCH.date(), percent, 9_000_000, 10_000_000))
    scoped, ceiling = audit.events
    assert (scoped.agent_id, scoped.tool, scoped.outcome) == (
        AgentId("budget"),
        "daily_budget_alarm",
        outcome,
    )
    assert (scoped.target, ceiling.target) == ("web", "global")
    assert scoped.at == EPOCH
    assert "$2.00 of $2.50" in scoped.detail


async def test_the_50_percent_alarm_is_not_audited() -> None:
    """Only the 80% and 100% thresholds reach the audit log."""
    audit = InMemoryAuditSink()
    await audited_alarms(audit, ManualClock())(BudgetAlarm(EPOCH.date(), 50, 5, 10))
    assert audit.events == []


def test_scope_caps_cover_only_opted_in_budgeted_scopes() -> None:
    """An opted-out scope's budget and a scope without one are left out."""
    assert scope_caps(parse_manifest(MANIFEST)) == {"web": 2_500_000}


async def test_open_budget_records_spend_even_when_nothing_is_capped(tmp_path: Path) -> None:
    """With no ceiling and no scope budget the ledger still opens and records each scope."""
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    config = load_config(path, {})
    unbudgeted = parse_manifest(MANIFEST.replace("    daily_budget_usd: 2.5\n", ""))
    budget = open_budget(config, unbudgeted, clock=ManualClock())
    try:
        assert (budget.cap_micro_usd, budget.scope_caps) == (None, {})
        reservation = await budget.reserve(ALPHA, 10**9, ("web",))
        assert isinstance(reservation, Reservation)
        await budget.settle(reservation, 1_250_000)
        assert await budget.spent_micro_usd("web") == 1_250_000
    finally:
        budget.close()


def test_open_budget_applies_each_scope_budget_without_a_ceiling(tmp_path: Path) -> None:
    """A scope budget alone opens a ledger with that cap and no ceiling."""
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    budget = open_budget(load_config(path, {}), parse_manifest(MANIFEST), clock=ManualClock())
    try:
        assert (budget.cap_micro_usd, budget.scope_caps) == (None, {"web": 2_500_000})
    finally:
        budget.close()
