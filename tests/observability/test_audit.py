"""Tests for mirroring the audit trail onto the tracker."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING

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
    TrackerCapability,
    Wake,
    WakeReason,
)
from omnissiah.core.progress import LiveSessions
from omnissiah.observability import (
    TrackerAuditMirror,
    audit_heading,
    is_mirrored,
    render_mirror,
    render_turn,
)
from omnissiah.observability.audit import DETAIL_LIMIT, HEADING
from tests.fakes import EPOCH, InMemoryAuditSink, InMemoryTracker

if TYPE_CHECKING:
    from collections.abc import Sequence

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


def _setup(
    *, sessions: bool = False, live: LiveSessions | None = None, limit: int | None = None
) -> tuple[InMemoryAuditSink, InMemoryTracker, TrackerAuditMirror]:
    """Build a mirror over an in-memory sink and a tracker holding OMNI-1 and OMNI-2.

    Without `sessions` the tracker is shaped like Standupless, with them like Linear.
    """
    inner = InMemoryAuditSink()
    capabilities = frozenset(TrackerCapability) if sessions else frozenset[TrackerCapability]()
    tracker = InMemoryTracker(BOT, capabilities=capabilities)
    for key in (FIRST, SECOND):
        tracker.add_issue(Issue(key, "t", Status("Todo", StatusCategory.UNSTARTED)))
    if limit is None:
        return inner, tracker, TrackerAuditMirror(inner, tracker, live=live)
    return inner, tracker, TrackerAuditMirror(inner, tracker, live=live, comment_limit=limit)


async def _turn(
    mirror: TrackerAuditMirror, events: Sequence[AuditEvent], wake: Wake = WAKE
) -> None:
    """Record events inside one turn."""
    async with mirror.turn(wake):
        for event in events:
            await mirror.record(event)


async def _live_session(tracker: InMemoryTracker) -> tuple[LiveSessions, AgentSessionRef]:
    """Open a session on OMNI-1 and mark it as the one SME's turn reports into."""
    live = LiveSessions()
    session = await tracker.open_agent_session(FIRST)
    live.start(SME, session)
    return live, session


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


async def test_without_sessions_a_turn_writes_one_audit_comment_per_issue() -> None:
    """Each affected issue gets one audit comment naming the wake and listing its actions."""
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


async def test_without_sessions_later_turns_edit_the_same_comment() -> None:
    """Turn after turn, the issue keeps one audit comment that grows by editing."""
    _, tracker, mirror = _setup()
    await _turn(mirror, [_event("set_issue_status")])
    (created,) = tracker.comments[FIRST]
    later = Wake(SME, (replace(CAUSE, event_id="comment:def", actor=Actor("u-2", "ada")),))
    await _turn(mirror, [_event("attach_link")], later)
    await _turn(mirror, [_event("merge_pull_request", AuditOutcome.DENIED)], later)
    (edited,) = tracker.comments[FIRST]
    assert edited.comment_id == created.comment_id
    assert edited.body.startswith(audit_heading(SME))
    assert edited.body.count(audit_heading(SME)) == 1
    assert "by tyler" in edited.body
    assert edited.body.count("by ada") == 2
    order = ["`set_issue_status`", "`attach_link`", "`merge_pull_request` denied"]
    assert sorted(order, key=edited.body.index) == order


async def test_without_sessions_a_restarted_mirror_finds_its_comment_again() -> None:
    """A new mirror over the same tracker edits the audit comment it finds on the issue."""
    inner, tracker, mirror = _setup()
    await _turn(mirror, [_event("set_issue_status")])
    await tracker.comment(FIRST, "A human reply in between.")
    restarted = TrackerAuditMirror(inner, tracker)
    await _turn(restarted, [_event("attach_link")])
    audit, reply = tracker.comments[FIRST]
    assert reply.body == "A human reply in between."
    assert "`set_issue_status`" in audit.body
    assert "`attach_link`" in audit.body


async def test_without_sessions_each_agent_keeps_its_own_audit_comment() -> None:
    """Two agents acting on one issue each edit their own audit comment."""
    _, tracker, mirror = _setup()
    await _turn(mirror, [_event("set_issue_status")])
    await _turn(mirror, [_event("attach_link", agent_id=OTHER)], Wake(OTHER, (CAUSE,)))
    await _turn(mirror, [_event("set_issue_status")])
    mine, theirs = tracker.comments[FIRST]
    assert mine.body.startswith(audit_heading(SME))
    assert mine.body.count("`set_issue_status`") == 2
    assert theirs.body.startswith(audit_heading(OTHER))
    assert "`attach_link`" in theirs.body


async def test_without_sessions_a_deleted_audit_comment_is_replaced(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When the audit comment cannot be edited, a new one is posted and used from then on."""
    _, tracker, mirror = _setup()
    await _turn(mirror, [_event("set_issue_status")])
    tracker.comments[FIRST].clear()
    with caplog.at_level(logging.WARNING, logger="omnissiah.observability.audit"):
        await _turn(mirror, [_event("attach_link")])
    await _turn(mirror, [_event("merge_pull_request", AuditOutcome.DENIED)])
    (replacement,) = tracker.comments[FIRST]
    assert "set_issue_status" not in replacement.body
    assert "`attach_link`" in replacement.body
    assert "`merge_pull_request`" in replacement.body
    assert "audit comment on OMNI-1 could not be edited" in caplog.text


async def test_without_sessions_the_oldest_turns_are_dropped_to_fit_the_limit() -> None:
    """An audit comment over its limit keeps its heading and newest turns."""
    _, tracker, mirror = _setup(limit=400)
    for index in range(10):
        await _turn(mirror, [_event(f"tool_{index}")])
    (comment,) = tracker.comments[FIRST]
    assert len(comment.body) <= 400
    assert comment.body.startswith(audit_heading(SME))
    assert "`tool_9`" in comment.body
    assert "`tool_0`" not in comment.body


async def test_without_sessions_a_live_session_is_ignored() -> None:
    """A tracker without native sessions gets the audit comment, never an action activity."""
    live = LiveSessions()
    _, tracker, mirror = _setup(live=live)
    live.start(SME, await tracker.open_agent_session(FIRST))
    await _turn(mirror, [_event("set_issue_status")])
    assert not any(tracker.activities.values())
    (comment,) = tracker.comments[FIRST]
    assert "`set_issue_status`" in comment.body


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


async def test_the_mirror_is_written_when_the_turn_raises() -> None:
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
    turn = render_turn(
        Wake(SME, ()),
        [
            _event("merge_pull_request", AuditOutcome.DENIED, detail=long_detail),
            _event("push_branch", AuditOutcome.FAILED, detail=f"token {secret}"),
        ],
    )
    body = render_mirror(SME, turn)
    assert body.startswith(audit_heading(SME))
    assert "Woken by: no recorded event" in body
    assert "gate closed" in body
    assert "\n\n" not in turn
    assert "x" * DETAIL_LIMIT not in body
    assert secret not in body


def test_render_cuts_a_lone_turn_that_outgrows_the_limit() -> None:
    """A single turn longer than the limit is cut short rather than dropped."""
    turn = render_turn(WAKE, [_event(f"tool_{index}") for index in range(50)])
    body = render_mirror(SME, turn, limit=200)
    assert len(body) == 200
    assert body.startswith(audit_heading(SME))
    assert body.endswith("\N{HORIZONTAL ELLIPSIS}")


async def test_with_a_session_actions_become_activities_and_no_comment() -> None:
    """On a tracker with sessions, the session's actions are activities and nothing comments."""
    inner, tracker, _ = _setup(sessions=True)
    live, session = await _live_session(tracker)
    mirror = TrackerAuditMirror(inner, tracker, live=live)
    await _turn(
        mirror,
        [
            _event("set_issue_status"),
            _event("merge_pull_request", AuditOutcome.DENIED, detail="no\nreview"),
            _event("open_pull_request", issue=None),
            _event("get_issue", writes=False),
        ],
    )
    assert tracker.activities[session.session_id] == [
        AgentActivity.of_action("set_issue_status", FIRST),
        AgentActivity.of_action("merge_pull_request", FIRST, result="denied: no review"),
        AgentActivity.of_action("open_pull_request", "owner/repo 4"),
    ]
    assert tracker.comments == {FIRST: [], SECOND: []}
    assert [event.tool for event in inner.events] == [
        "set_issue_status",
        "merge_pull_request",
        "open_pull_request",
        "get_issue",
    ]


async def test_with_sessions_an_action_on_another_issue_stays_local(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An action naming an issue other than the session's is neither posted nor commented."""
    inner, tracker, _ = _setup(sessions=True)
    live, session = await _live_session(tracker)
    mirror = TrackerAuditMirror(inner, tracker, live=live)
    with caplog.at_level(logging.WARNING, logger="omnissiah.observability.audit"):
        await _turn(mirror, [_event("set_issue_status", issue=SECOND)])
    assert tracker.activities[session.session_id] == []
    assert tracker.comments == {FIRST: [], SECOND: []}
    assert [event.tool for event in inner.events] == ["set_issue_status"]
    assert "audit of 1 action(s) on OMNI-2 kept local" in caplog.text


async def test_with_sessions_a_refused_activity_stays_local(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An action the session refuses is logged and kept in the local trail, not commented."""
    inner, tracker, _ = _setup(sessions=True)
    live = LiveSessions()
    live.start(SME, AgentSessionRef("gone", FIRST))
    mirror = TrackerAuditMirror(inner, tracker, live=live)
    with caplog.at_level(logging.WARNING, logger="omnissiah.observability.audit"):
        await _turn(mirror, [_event("set_issue_status")])
    assert tracker.comments[FIRST] == []
    assert [event.tool for event in inner.events] == ["set_issue_status"]
    assert "audit action to session on OMNI-1 failed" in caplog.text
    assert "audit of 1 action(s) on OMNI-1 kept local" in caplog.text


async def test_with_sessions_but_none_open_actions_stay_local(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When no session opened for the turn, no per-turn audit comment is created."""
    inner, tracker, mirror = _setup(sessions=True, live=LiveSessions())
    with caplog.at_level(logging.WARNING, logger="omnissiah.observability.audit"):
        await _turn(mirror, [_event("set_issue_status"), _event("attach_link")])
    assert tracker.comments == {FIRST: [], SECOND: []}
    assert not any(tracker.activities.values())
    assert len(inner.events) == 2
    assert "audit of 2 action(s) on OMNI-1 kept local" in caplog.text
