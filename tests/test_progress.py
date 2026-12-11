"""Tests for reporting a turn into the tracker's native agent session."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import pytest

from omnissiah.adapters.linear.client import LinearError
from omnissiah.adapters.standupless.tracker import AgentSessionsUnavailableError
from omnissiah.core.manifest import Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import (
    ActivityKind,
    Actor,
    ActorKind,
    AgentActivity,
    AgentId,
    AgentSessionRef,
    AuditEvent,
    AuditOutcome,
    AuthMode,
    Event,
    Issue,
    IssueKey,
    RuntimeStatus,
    SessionRef,
    Status,
    StatusCategory,
    TurnOutcome,
    TurnResult,
    Wake,
    WakeReason,
)
from omnissiah.core.progress import (
    ACKNOWLEDGEMENT,
    CRASHED_ERROR,
    DONE_RESPONSE,
    OUTCOME_ERRORS,
    REFUSAL_REASON_LIMIT,
    STOPPED_RESPONSE,
    LiveSessions,
    SessionProgress,
    closing_activity,
    refusal_reason,
)
from omnissiah.core.registry import DEFAULT_AUTONOMY, Sme, SmeStatus
from omnissiah.core.stop import StopBoard
from omnissiah.core.turn import run_sme_turn
from omnissiah.observability import TrackerAuditMirror
from omnissiah.observability.redaction import REDACTED, Redactor
from tests.fakes import (
    EPOCH,
    InMemoryAuditSink,
    InMemoryRegistryStore,
    InMemorySessionStore,
    InMemoryTracker,
)

pytestmark = pytest.mark.anyio

OMNI = AgentId("omni")
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
ISSUE = IssueKey("OMNI-1")
PROJECT_KEY = "work-omni"


class WatchingRuntime:
    """A runtime that notes what the tracker showed when the model started, then returns."""

    def __init__(
        self,
        tracker: InMemoryTracker,
        result: TurnResult | None = None,
        *,
        audit: TrackerAuditMirror | None = None,
        crash: bool = False,
        hang: bool = False,
    ) -> None:
        """Create the runtime.

        Args:
            tracker: The tracker to watch.
            result: What the turn returns, or None for a completed turn without a summary.
            audit: Where the turn records a tracker write, or None to write nothing.
            crash: Whether the turn raises instead of returning.
            hang: Whether the turn waits until cancelled instead of returning.
        """
        self.tracker = tracker
        self.result = result
        self.audit = audit
        self.crash = crash
        self.hang = hang
        self.seen: list[AgentActivity] | None = None
        self.started = asyncio.Event()

    async def preflight(self) -> RuntimeStatus:
        """Report a fixed status.

        Returns:
            The status.
        """
        return RuntimeStatus(auth_mode=AuthMode.SUBSCRIPTION, autocompact_threshold_tokens=1)

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Note the session's activities, then write, crash, hang or return.

        Args:
            wake: The wake.
            session: The session to resume.

        Returns:
            The scripted result.

        Raises:
            RuntimeError: If the runtime was told to crash.
        """
        self.seen = [activity for log in self.tracker.activities.values() for activity in log]
        self.started.set()
        if self.audit is not None:
            await self.audit.record(
                AuditEvent(
                    agent_id=wake.agent_id,
                    tool="set_issue_status",
                    outcome=AuditOutcome.DONE,
                    at=EPOCH,
                    target=ISSUE,
                    writes=True,
                    issue=ISSUE,
                )
            )
        if self.crash:
            msg = "crashed"
            raise RuntimeError(msg)
        if self.hang:
            await asyncio.Event().wait()
        return self.result or TurnResult(wake.agent_id, TurnOutcome.COMPLETED, session, 0)


def _sme() -> Sme:
    """Build the OMNI SME.

    Returns:
        The SME.
    """
    return Sme(
        agent_id=OMNI,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
        name="Omnissiah",
        status=SmeStatus.DORMANT,
        autonomy=DEFAULT_AUTONOMY,
        model=Model.FABLE,
        scope_ids=(),
    )


def _tracker(*, sessions: bool = True) -> InMemoryTracker:
    """Build a tracker holding OMNI-1.

    Args:
        sessions: Whether it advertises native agent sessions.

    Returns:
        The tracker.
    """
    tracker = InMemoryTracker(BOT) if sessions else InMemoryTracker(BOT, capabilities=frozenset())
    tracker.add_issue(Issue(ISSUE, "t", Status("Todo", StatusCategory.UNSTARTED)))
    return tracker


def _event(
    reason: WakeReason = WakeReason.MENTION,
    *,
    issue: IssueKey | None = ISSUE,
    session_id: str | None = None,
    event_id: str = "e1",
) -> Event:
    """Build an event for OMNI.

    Args:
        reason: Why it woke the agent.
        issue: The issue it concerns.
        session_id: The agent session it arrived on.
        event_id: Its ID.

    Returns:
        The event.
    """
    return Event(
        event_id=event_id,
        agent_id=OMNI,
        reason=reason,
        occurred_at=EPOCH + timedelta(seconds=1),
        issue=issue,
        agent_session_id=session_id,
    )


async def _turn(
    tracker: InMemoryTracker,
    runtime: WatchingRuntime,
    wake: Wake,
    *,
    progress: SessionProgress | None = None,
    stop: StopBoard | None = None,
) -> TurnResult:
    """Run one turn for OMNI.

    Args:
        tracker: The tracker the turn reports into.
        runtime: The runtime.
        wake: The wake.
        progress: The session reporter, or None to build one over `tracker`.
        stop: Where mid-turn stops arrive.

    Returns:
        The turn's result.
    """
    registry = InMemoryRegistryStore()
    registry.smes[OMNI] = _sme()
    return await run_sme_turn(
        wake,
        registry=registry,
        sessions=InMemorySessionStore(),
        runtime=runtime,
        project_key=lambda _: PROJECT_KEY,
        clock=lambda: EPOCH,
        stop=stop,
        progress=progress or SessionProgress(tracker),
    )


def _kinds(tracker: InMemoryTracker, session_id: str) -> list[ActivityKind]:
    """List the kinds of a session's activities, in order.

    Args:
        tracker: The tracker.
        session_id: The session.

    Returns:
        The kinds.
    """
    return [activity.kind for activity in tracker.activities[session_id]]


async def test_a_mention_opens_a_session_and_acknowledges_before_the_model_runs() -> None:
    """A wake without a session opens one and thinks in it before the model starts."""
    tracker = _tracker()
    runtime = WatchingRuntime(tracker)
    await _turn(tracker, runtime, Wake(OMNI, (_event(),)))
    session = tracker.sessions[ISSUE]
    assert runtime.seen == [AgentActivity(ActivityKind.THOUGHT, ACKNOWLEDGEMENT)]
    assert tracker.activities[session.session_id] == [
        AgentActivity(ActivityKind.THOUGHT, ACKNOWLEDGEMENT),
        AgentActivity(ActivityKind.RESPONSE, DONE_RESPONSE),
    ]


async def test_a_delegation_reuses_the_session_it_arrived_on() -> None:
    """A wake naming a session reports into it and opens none, closing with the summary."""
    tracker = _tracker()
    tracker.activities["linear-1"] = []
    result = TurnResult(OMNI, TurnOutcome.COMPLETED, None, 0, summary="Fixed it.")
    runtime = WatchingRuntime(tracker, result)
    wake = Wake(
        OMNI,
        (_event(issue=None), _event(WakeReason.DELEGATION, session_id="linear-1", event_id="e2")),
    )
    await _turn(tracker, runtime, wake)
    assert ISSUE not in tracker.sessions
    assert tracker.activities["linear-1"] == [
        AgentActivity(ActivityKind.THOUGHT, ACKNOWLEDGEMENT),
        AgentActivity(ActivityKind.RESPONSE, "Fixed it."),
    ]


@pytest.mark.parametrize(
    "outcome",
    [TurnOutcome.FAILED, TurnOutcome.RATE_LIMITED, TurnOutcome.AUTH_FAILED],
)
async def test_a_turn_that_does_not_complete_ends_with_one_error(outcome: TurnOutcome) -> None:
    """Every ending but completion closes the session with exactly one error."""
    tracker = _tracker()
    runtime = WatchingRuntime(tracker, TurnResult(OMNI, outcome, None, 0, summary="ignored"))
    await _turn(tracker, runtime, Wake(OMNI, (_event(),)))
    session = tracker.sessions[ISSUE]
    assert tracker.activities[session.session_id][-1] == AgentActivity(
        ActivityKind.ERROR, OUTCOME_ERRORS[outcome]
    )
    assert _kinds(tracker, session.session_id) == [ActivityKind.THOUGHT, ActivityKind.ERROR]


async def test_a_capped_turn_reports_its_limit() -> None:
    """A turn that failed at its limits is reported as capped, not as a plain failure."""
    tracker = _tracker()
    failed = TurnResult(OMNI, TurnOutcome.FAILED, None, 0, notes=("result: error_max_turns",))
    await _turn(tracker, WatchingRuntime(tracker, failed), Wake(OMNI, (_event(),)))
    (_, closing) = tracker.activities[tracker.sessions[ISSUE].session_id]
    assert closing == AgentActivity(ActivityKind.ERROR, OUTCOME_ERRORS[TurnOutcome.CAPPED])


async def test_a_crashed_turn_still_ends_with_an_error_and_raises() -> None:
    """A runtime that raises leaves the session closed with an error, and the error rises."""
    tracker = _tracker()
    live = LiveSessions()
    with pytest.raises(RuntimeError, match="crashed"):
        await _turn(
            tracker,
            WatchingRuntime(tracker, crash=True),
            Wake(OMNI, (_event(),)),
            progress=SessionProgress(tracker, live),
        )
    session = tracker.sessions[ISSUE]
    assert tracker.activities[session.session_id][-1] == AgentActivity(
        ActivityKind.ERROR, CRASHED_ERROR
    )
    assert live.current(OMNI) is None


async def test_a_stop_wake_closes_the_session_without_running() -> None:
    """A wake ending in a stop runs nothing and answers the stop in its session."""
    tracker = _tracker()
    tracker.activities["linear-1"] = []
    runtime = WatchingRuntime(tracker)
    stop = _event(WakeReason.STOP, session_id="linear-1", event_id="s1")
    await _turn(tracker, runtime, Wake(OMNI, (_event(), stop)))
    assert runtime.seen is None
    assert tracker.activities["linear-1"] == [
        AgentActivity(ActivityKind.RESPONSE, STOPPED_RESPONSE)
    ]


async def test_a_stop_mid_turn_closes_the_session_as_stopped() -> None:
    """A stop that cancels the running turn is answered with one response."""
    tracker = _tracker()
    runtime = WatchingRuntime(tracker, hang=True)
    board = StopBoard()
    turn = asyncio.create_task(_turn(tracker, runtime, Wake(OMNI, (_event(),)), stop=board))
    await runtime.started.wait()
    board.request(OMNI)
    await asyncio.wait_for(turn, timeout=5)
    session = tracker.sessions[ISSUE]
    assert tracker.activities[session.session_id] == [
        AgentActivity(ActivityKind.THOUGHT, ACKNOWLEDGEMENT),
        AgentActivity(ActivityKind.RESPONSE, STOPPED_RESPONSE),
    ]


async def test_tracker_writes_post_as_actions_between_thought_and_response() -> None:
    """Sharing the board, the audit mirror posts the turn's writes into its session."""
    tracker = _tracker()
    live = LiveSessions()
    mirror = TrackerAuditMirror(InMemoryAuditSink(), tracker, live=live)
    wake = Wake(OMNI, (_event(),))
    async with mirror.turn(wake):
        await _turn(
            tracker,
            WatchingRuntime(tracker, audit=mirror),
            wake,
            progress=SessionProgress(tracker, live),
        )
    assert tracker.activities[tracker.sessions[ISSUE].session_id] == [
        AgentActivity(ActivityKind.THOUGHT, ACKNOWLEDGEMENT),
        AgentActivity.of_action("set_issue_status", ISSUE),
        AgentActivity(ActivityKind.RESPONSE, DONE_RESPONSE),
    ]
    assert not tracker.comments[ISSUE]


async def test_a_tracker_without_sessions_gets_no_activities_or_comments() -> None:
    """Without native sessions the turn opens nothing and posts nothing, as before."""
    tracker = _tracker(sessions=False)
    runtime = WatchingRuntime(tracker)
    result = await _turn(tracker, runtime, Wake(OMNI, (_event(),)))
    assert result.outcome is TurnOutcome.COMPLETED
    assert runtime.seen == []
    assert not tracker.sessions
    assert not tracker.activities
    assert not tracker.comments[ISSUE]


async def test_a_wake_naming_no_issue_reports_nothing() -> None:
    """A wake with no issue, such as a forge event, has no session to report into."""
    tracker = _tracker()
    await _turn(tracker, WatchingRuntime(tracker), Wake(OMNI, (_event(issue=None),)))
    assert not tracker.sessions
    assert not tracker.activities


async def test_a_tracker_refusing_the_session_does_not_stop_the_turn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If the session cannot be opened the turn still runs, and the refusal is logged."""
    tracker = _tracker()
    runtime = WatchingRuntime(tracker)
    with caplog.at_level(logging.WARNING, logger="omnissiah.core.progress"):
        result = await _turn(tracker, runtime, Wake(OMNI, (_event(issue=IssueKey("OMNI-404")),)))
    assert result.outcome is TurnOutcome.COMPLETED
    assert runtime.seen == []
    assert "agent session open on OMNI-404 failed: KeyError" in caplog.text


async def test_a_refused_activity_is_logged_and_the_turn_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A session the tracker no longer has refuses activities without failing the turn."""
    tracker = _tracker()
    runtime = WatchingRuntime(tracker)
    wake = Wake(OMNI, (_event(session_id="gone"),))
    with caplog.at_level(logging.WARNING, logger="omnissiah.core.progress"):
        result = await _turn(tracker, runtime, wake)
    assert result.outcome is TurnOutcome.COMPLETED
    assert "agent session thought on OMNI-1 failed: KeyError" in caplog.text
    assert "agent session response on OMNI-1 failed: KeyError" in caplog.text


def test_closing_activity_covers_every_ending() -> None:
    """A completed turn answers with its summary or a fixed line; a crash is an error."""
    done = TurnResult(OMNI, TurnOutcome.COMPLETED, None, 0)
    assert closing_activity(done) == AgentActivity(ActivityKind.RESPONSE, DONE_RESPONSE)
    assert closing_activity(done, stopped=True).body == STOPPED_RESPONSE
    assert closing_activity(None) == AgentActivity(ActivityKind.ERROR, CRASHED_ERROR)
    assert set(OUTCOME_ERRORS) == set(TurnOutcome) - {TurnOutcome.COMPLETED}


class RefusingTracker(InMemoryTracker):
    """A tracker that refuses every agent session step with one error."""

    def __init__(self, error: Exception) -> None:
        """Hold OMNI-1 and the error to raise.

        Args:
            error: What each session step raises.
        """
        super().__init__(BOT)
        self.add_issue(Issue(ISSUE, "t", Status("Todo", StatusCategory.UNSTARTED)))
        self.error = error

    async def open_agent_session(self, key: IssueKey) -> AgentSessionRef:
        """Refuse to open a session.

        Args:
            key: The issue the session is for.

        Raises:
            Exception: The configured error, always.
        """
        del key
        raise self.error

    async def post_activity(self, session: AgentSessionRef, activity: AgentActivity) -> None:
        """Refuse to post an activity.

        Args:
            session: The session to report into.
            activity: The progress to report.

        Raises:
            Exception: The configured error, always.
        """
        del session, activity
        raise self.error


async def test_a_linear_refusal_to_open_logs_linears_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Linear's reason for refusing a session reaches the log, not only the error type."""
    error = LinearError("Linear agentSessionCreateOnIssue failed: agent sessions disabled")
    progress = SessionProgress(RefusingTracker(error))
    with caplog.at_level(logging.WARNING, logger="omnissiah.core.progress"):
        assert await progress.open(Wake(OMNI, (_event(),))) is None
    assert (
        "agent session open on OMNI-1 failed: LinearError: "
        "Linear agentSessionCreateOnIssue failed: agent sessions disabled"
    ) in caplog.text


async def test_a_standupless_refusal_to_open_logs_its_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Standupless's reason for refusing a session reaches the log."""
    error = AgentSessionsUnavailableError("this Standupless key may not open agent sessions")
    progress = SessionProgress(RefusingTracker(error))
    with caplog.at_level(logging.WARNING, logger="omnissiah.core.progress"):
        assert await progress.open(Wake(OMNI, (_event(),))) is None
    assert (
        "agent session open on OMNI-1 failed: AgentSessionsUnavailableError: "
        "this Standupless key may not open agent sessions"
    ) in caplog.text


async def test_a_refusal_reason_is_logged_without_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Token shapes and the process's known secrets never reach the logged reason."""
    shaped = "lin_api_" + "a" * 40
    known = "minted-installation-credential-value"
    error = LinearError(f"Linear agentActivityCreate failed: bad {shaped} or {known}")
    progress = SessionProgress(RefusingTracker(error), redactor=Redactor([known]))
    session = AgentSessionRef(session_id="s1", issue=ISSUE)
    with caplog.at_level(logging.WARNING, logger="omnissiah.core.progress"):
        await progress.acknowledge(session)
    assert shaped not in caplog.text
    assert known not in caplog.text
    assert (
        "agent session thought on OMNI-1 failed: LinearError: "
        f"Linear agentActivityCreate failed: bad {REDACTED} or {REDACTED}" in caplog.text
    )


def test_a_long_refusal_reason_is_cut_and_an_empty_one_is_the_type() -> None:
    """The reason stays bounded, and an error with no message is named by its type."""
    reason = refusal_reason(LinearError("x" * 1000))
    assert reason.startswith("LinearError: xxx")
    assert len(reason) == len("LinearError: ") + REFUSAL_REASON_LIMIT
    assert refusal_reason(LinearError()) == "LinearError"
