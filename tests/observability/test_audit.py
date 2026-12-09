"""Tests for mirroring the audit trail onto the tracker."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta

import pytest

from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentActivity,
    AgentId,
    AgentSessionRef,
    AuditEvent,
    AuditOutcome,
    Event,
    Issue,
    IssueKey,
    Status,
    StatusCategory,
    Wake,
    WakeReason,
)
from omnissiah.core.progress import LiveSessions
from omnissiah.observability import TrackerAuditMirror, is_mirrored, render_mirror
from omnissiah.observability.audit import DETAIL_LIMIT, HEADING
from tests.fakes import EPOCH, InMemoryAuditSink, InMemoryTracker

pytestmark = [pytest.mark.anyio, pytest.mark.component]

BOT = Actor("app-1", "omnissiah", ActorKind.APP)
HUMAN = Actor("u-1", "tyler")
SME = AgentId("project-OMNI")
OTHER = AgentId("project-WEB")
FIRST = IssueKey("OMNI-1")
SECOND = IssueKey("OMNI-2")
CAUSE = Event(
    event_id="comment:abc",
    agent_id=SME,
    reason=WakeReason.COMMENT,
    occurred_at=EPOCH,
    actor=HUMAN,
    issue=FIRST,
)
WAKE = Wake(SME, (CAUSE,))


def _event(  # noqa: PLR0913
    tool: str,
    outcome: AuditOutcome = AuditOutcome.DONE,
    *,
    issue: IssueKey | None = FIRST,
    writes: bool = True,
    shadow: bool = False,
    detail: str = "",
    agent_id: AgentId = SME,
) -> AuditEvent:
    """Build an audited action."""
    return AuditEvent(
        agent_id=agent_id,
        tool=tool,
        outcome=outcome,
        at=EPOCH + timedelta(minutes=1),
        target=issue or "owner/repo 4",
        detail=detail,
        writes=writes,
        shadow=shadow,
        issue=issue,
    )


def _setup() -> tuple[InMemoryAuditSink, InMemoryTracker, TrackerAuditMirror]:
    """Build a mirror over an in-memory sink and a tracker holding OMNI-1 and OMNI-2."""
    inner = InMemoryAuditSink()
    tracker = InMemoryTracker(BOT)
    for key in (FIRST, SECOND):
        tracker.add_issue(Issue(key, "t", Status("Todo", StatusCategory.UNSTARTED)))
    return inner, tracker, TrackerAuditMirror(inner, tracker)


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (_event("set_issue_status"), True),
        (_event("merge_pull_request", AuditOutcome.DENIED), True),
        (_event("open_pull_request", AuditOutcome.FAILED), True),
        (_event("comment_on_issue"), False),
        (_event("comment_on_issue", AuditOutcome.FAILED), True),
        (_event("get_issue", writes=False), False),
        (_event("set_issue_status", AuditOutcome.SHADOWED, shadow=True), False),
        (_event("merge_pull_request", AuditOutcome.DENIED, shadow=True), False),
    ],
)
def test_only_visible_side_effects_are_mirrored(event: AuditEvent, *, expected: bool) -> None:
    """Writes outside shadow are mirrored, except successes already shown on the ticket."""
    assert is_mirrored(event) is expected


async def test_a_turn_posts_one_comment_per_issue_with_its_cause() -> None:
    """Each affected issue gets one comment naming the wake and listing its actions."""
    inner, tracker, mirror = _setup()
    async with mirror.turn(WAKE):
        await mirror.record(_event("set_issue_status"))
        await mirror.record(_event("get_issue", writes=False))
        await mirror.record(_event("attach_link", issue=SECOND))
        await mirror.record(_event("open_pull_request", issue=None))
        assert tracker.comments[FIRST] == []
    assert len(inner.events) == 4
    assert {event.cause for event in inner.events} == {("comment:abc",)}
    (first,) = tracker.comments[FIRST]
    (second,) = tracker.comments[SECOND]
    assert first.body.startswith(f"**{HEADING}** for `project-OMNI`")
    assert "Woken by: comment on OMNI-1 by tyler" in first.body
    assert "`set_issue_status` done (OMNI-1)" in first.body
    assert "`open_pull_request` done (owner/repo 4)" in first.body
    assert "get_issue" not in first.body
    assert "`attach_link` done (OMNI-2)" in second.body
    assert "set_issue_status" not in second.body


async def test_a_turn_with_nothing_visible_posts_nothing() -> None:
    """Reads, quiet successes and shadowed calls never reach the tracker."""
    inner, tracker, mirror = _setup()
    async with mirror.turn(WAKE):
        await mirror.record(_event("get_issue", writes=False))
        await mirror.record(_event("comment_on_issue"))
        await mirror.record(_event("set_issue_status", AuditOutcome.SHADOWED, shadow=True))
    assert len(inner.events) == 3
    assert tracker.comments == {FIRST: [], SECOND: []}


async def test_actions_naming_no_issue_need_a_wake_that_does() -> None:
    """With no issue on the action or the wake, the action stays in the local trail."""
    inner, tracker, mirror = _setup()
    wake = Wake(SME, (Event("ci:1", SME, WakeReason.CI_FAILED, EPOCH, pull_request=4),))
    async with mirror.turn(wake):
        await mirror.record(_event("push_branch", issue=None))
    assert [event.cause for event in inner.events] == [("ci:1",)]
    assert tracker.comments == {FIRST: [], SECOND: []}


async def test_outside_a_turn_events_reach_the_inner_sink_only() -> None:
    """Without a turn there is no cause and nothing is mirrored."""
    inner, tracker, mirror = _setup()
    async with mirror.turn(WAKE):
        await mirror.record(_event("set_issue_status", agent_id=OTHER))
    await mirror.record(_event("set_issue_status"))
    assert [event.cause for event in inner.events] == [(), ()]
    assert tracker.comments[FIRST] == []


async def _failing_turn(mirror: TrackerAuditMirror) -> None:
    """Run a turn that writes and then raises."""
    async with mirror.turn(WAKE):
        await mirror.record(_event("set_issue_status"))
        raise RuntimeError


async def test_the_mirror_is_posted_when_the_turn_raises() -> None:
    """A turn that fails still shows what it did."""
    _, tracker, mirror = _setup()
    with pytest.raises(RuntimeError):
        await _failing_turn(mirror)
    assert len(tracker.comments[FIRST]) == 1


async def test_a_refused_comment_is_logged_and_the_rest_still_post(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mirroring is best effort: one issue failing does not stop the others."""
    _, tracker, mirror = _setup()
    missing = IssueKey("OMNI-404")
    with caplog.at_level(logging.WARNING, logger="omnissiah.observability.audit"):
        async with mirror.turn(WAKE):
            await mirror.record(_event("set_issue_status", issue=missing))
            await mirror.record(_event("set_issue_status", issue=SECOND))
    assert len(tracker.comments[SECOND]) == 1
    assert "audit mirror to OMNI-404 failed" in caplog.text


def test_render_shortens_and_redacts_details() -> None:
    """Refusal details are cut to one line and secrets never reach the tracker."""
    secret = "ghp_" + "a" * 36
    long_detail = "gate\nclosed " + "x" * (DETAIL_LIMIT * 2)
    body = render_mirror(
        SME,
        Wake(SME, ()),
        [
            _event("merge_pull_request", AuditOutcome.DENIED, detail=long_detail),
            _event("push_branch", AuditOutcome.FAILED, detail=f"token {secret}"),
        ],
    )
    assert "Woken by: no recorded event" in body
    assert "gate closed" in body
    assert "x" * DETAIL_LIMIT not in body
    assert secret not in body


async def test_actions_on_the_session_issue_post_to_the_session_not_the_comment() -> None:
    """With a live session, its issue's actions become activities and leave its comment."""
    inner, tracker, _ = _setup()
    live = LiveSessions()
    mirror = TrackerAuditMirror(inner, tracker, live=live)
    session = await tracker.open_agent_session(FIRST)
    live.start(SME, session)
    async with mirror.turn(Wake(SME, (CAUSE, replace(CAUSE, event_id="e2", issue=SECOND)))):
        await mirror.record(_event("set_issue_status"))
        await mirror.record(_event("merge_pull_request", AuditOutcome.DENIED, detail="no\nreview"))
        await mirror.record(_event("open_pull_request", issue=None))
        await mirror.record(_event("set_issue_status", issue=SECOND))
    assert tracker.activities[session.session_id] == [
        AgentActivity.of_action("set_issue_status", FIRST),
        AgentActivity.of_action("merge_pull_request", FIRST, result="denied: no review"),
        AgentActivity.of_action("open_pull_request", "owner/repo 4"),
    ]
    assert not tracker.comments[FIRST]
    (comment,) = tracker.comments[SECOND]
    assert "`open_pull_request`" in comment.body
    assert "`set_issue_status`" in comment.body
    assert "merge_pull_request" not in comment.body


async def test_a_refused_action_activity_falls_back_to_the_comment(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An action the session refuses is logged and still lands in the issue's comment."""
    inner, tracker, _ = _setup()
    live = LiveSessions()
    mirror = TrackerAuditMirror(inner, tracker, live=live)
    live.start(SME, AgentSessionRef("gone", FIRST))
    with caplog.at_level(logging.WARNING, logger="omnissiah.observability.audit"):
        async with mirror.turn(WAKE):
            await mirror.record(_event("set_issue_status"))
    (comment,) = tracker.comments[FIRST]
    assert "`set_issue_status`" in comment.body
    assert "audit action to session on OMNI-1 failed" in caplog.text


async def test_without_a_live_session_actions_only_comment() -> None:
    """A mirror sharing a board on which the agent has no session behaves as before."""
    inner, tracker, _ = _setup()
    mirror = TrackerAuditMirror(inner, tracker, live=LiveSessions())
    async with mirror.turn(WAKE):
        await mirror.record(_event("set_issue_status"))
    (comment,) = tracker.comments[FIRST]
    assert "`set_issue_status`" in comment.body
    assert not any(tracker.activities.values())
