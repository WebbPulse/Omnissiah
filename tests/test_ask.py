"""Tests for operator asks: the core pieces, the streamed turn events and the local channel."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    PermissionResultAllow,
    PermissionResultDeny,
    StreamEvent,
    TextBlock,
    ToolPermissionContext,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from omnissiah.core.ask import (
    ASK_HEADING,
    ASK_SOURCE,
    ASK_TOOL,
    OPERATOR,
    REPLY_TOOL,
    STOPPED_REPLY,
    OperatorReplyRuntime,
    TurnEvent,
    TurnEventKind,
    ask_event,
    ask_ids,
    asked_record,
    emit_safely,
    is_ask,
    reply_of,
)
from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentId,
    AuditOutcome,
    Event,
    TurnOutcome,
    TurnResult,
    Wake,
    WakeReason,
)
from omnissiah.core.registry import ChangeKind, Sme, SmeChange, SmeStatus
from omnissiah.core.stop import StopBoard
from omnissiah.core.turn import render_wake
from omnissiah.local import control
from omnissiah.local.ask import (
    AskOptions,
    AskRefusedError,
    OperatorChannel,
    ReplyTimeoutError,
)
from omnissiah.local.audit_store import AuditReader, SqliteAuditSink
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.reload import ReloadState, write_reload_state
from omnissiah.local.turn_stream import (
    InterruptPoller,
    SqliteTurnStream,
    StreamedEvent,
    StreamObservers,
)
from omnissiah.observability.redaction import Redactor
from omnissiah.runtime.agent_sdk import PREAPPROVED_REASON, observed_check, turn_events
from tests.fakes import InMemoryAuditSink

if TYPE_CHECKING:
    from pathlib import Path

    from claude_agent_sdk.types import PermissionResult

    from omnissiah.core.models import RuntimeStatus, SessionRef

pytestmark = [pytest.mark.anyio, pytest.mark.component]

CORE: Final = AgentId("project-OMNI")
NOW: Final = datetime(2026, 12, 11, 12, tzinfo=UTC)
CREDENTIAL: Final = "sk-ask-test-secret-0123456789"
CONFIG: Final = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "standupless"
workspace_id = "ws-1"
"""
MANIFEST: Final = """\
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
"""
FAST: Final = timedelta(milliseconds=10)


class _Runtime:
    """A runtime that returns, raises or hangs as a test sets."""

    def __init__(
        self, result: TurnResult | None = None, *, error: BaseException | None = None
    ) -> None:
        """Script the turn.

        Args:
            result: What the turn returns; None makes it wait until cancelled.
            error: What the turn raises instead, if anything.
        """
        self.result = result
        self.error = error
        self.turns: list[Wake] = []

    async def preflight(self) -> RuntimeStatus:
        """Refuse: the tests never preflight.

        Raises:
            NotImplementedError: Always.
        """
        raise NotImplementedError

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Run the scripted turn.

        Args:
            wake: The wake.
            session: The session, unused.

        Returns:
            The scripted result.

        Raises:
            BaseException: The scripted error.
        """
        del session
        self.turns.append(wake)
        if self.error is not None:
            raise self.error
        if self.result is None:
            await asyncio.Event().wait()
        assert self.result is not None
        return self.result


class _Observer:
    """A turn observer that keeps every event, or fails on each."""

    def __init__(self, *, broken: bool = False) -> None:
        """Create the observer.

        Args:
            broken: Whether every emit raises.
        """
        self.events: list[TurnEvent] = []
        self.broken = broken

    async def emit(self, event: TurnEvent) -> None:
        """Keep one event.

        Args:
            event: The event.

        Raises:
            RuntimeError: If the observer is broken.
        """
        if self.broken:
            msg = "observer down"
            raise RuntimeError(msg)
        self.events.append(event)


def _completed(summary: str) -> TurnResult:
    """Build a completed turn's result.

    Args:
        summary: The model's final message.

    Returns:
        The result.
    """
    return TurnResult(
        agent_id=CORE,
        outcome=TurnOutcome.COMPLETED,
        session=None,
        cost_micro_usd=0,
        summary=summary,
    )


def _other_event() -> Event:
    """Build an event that is not an ask.

    Returns:
        A manual wake event.
    """
    return Event(
        event_id="manual-1",
        agent_id=CORE,
        reason=WakeReason.MANUAL,
        occurred_at=NOW,
        subject="look at OMNI-1",
        source="omnissiah:wake",
    )


async def _register(data_dir: Path, status: SmeStatus = SmeStatus.DORMANT) -> None:
    """Register the core SME.

    Args:
        data_dir: The data directory.
        status: Its status.
    """
    store = SqliteRegistryStore(data_dir)
    sme = Sme(
        agent_id=CORE,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
        name="Omnissiah",
        status=status,
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        scope_ids=("omnissiah",),
    )
    try:
        await store.apply([SmeChange(kind=ChangeKind.CREATED, after=sme)])
    finally:
        store.close()


async def _install(
    tmp_path: Path,
    *,
    status: SmeStatus = SmeStatus.DORMANT,
    running: bool = True,
    config: str = CONFIG,
) -> OperatorChannel:
    """Write a config and manifest, register the core SME and open a channel.

    Args:
        tmp_path: The directory to write into.
        status: The SME's status.
        running: Whether `omnissiah up` reads as running.
        config: The config file's text.

    Returns:
        A channel over the install that polls quickly.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(config)
    await _register(tmp_path / "data", status)
    if running:
        write_reload_state(tmp_path / "data", ReloadState(applied_at=NOW))
    return OperatorChannel(LocalConfigService(path), poll_interval=FAST)


async def _serve_one(data_dir: Path, events: list[TurnEvent], reply: str) -> Wake:
    """Act as `omnissiah up` for one ask: claim it, stream its events and record a reply.

    Args:
        data_dir: The data directory.
        events: What the turn streams.
        reply: The model's final message.

    Returns:
        The wake the turn handled.
    """
    queue = SqliteLockQueue(data_dir)
    stream = SqliteTurnStream(data_dir)
    audit = SqliteAuditSink(data_dir)
    try:
        lease = None
        while lease is None:
            lease = await queue.claim("worker", timedelta(minutes=1))
            if lease is None:
                await asyncio.sleep(FAST.total_seconds())
        observer = await StreamObservers(stream)(lease.wake)
        assert observer is not None
        for event in events:
            await observer.emit(event)
        runtime = OperatorReplyRuntime(_Runtime(_completed(reply)), audit)
        await runtime.run_turn(lease.wake, None)
        await queue.complete(lease)
        return lease.wake
    finally:
        queue.close()
        stream.close()
        audit.close()


def test_an_ask_is_a_manual_event_from_the_operator() -> None:
    """An ask carries the operator, the message and its own source."""
    operator = Actor(actor_id="u-1", name="Ada", kind=ActorKind.HUMAN)
    event = ask_event(CORE, NOW, "what changed?", operator)
    assert event.reason is WakeReason.MANUAL
    assert event.source == ASK_SOURCE
    assert event.subject == "what changed?"
    assert event.actor == operator
    assert is_ask(event)
    assert not is_ask(_other_event())
    assert ask_ids(Wake(agent_id=CORE, events=(_other_event(), event))) == (event.event_id,)


def test_a_wake_with_an_ask_says_how_to_answer() -> None:
    """Only a wake carrying an ask renders the ask heading."""
    asked = Wake(agent_id=CORE, events=(ask_event(CORE, NOW, "hi"),))
    assert ASK_HEADING in render_wake(asked)
    assert ASK_HEADING not in render_wake(Wake(agent_id=CORE, events=(_other_event(),)))


def test_the_ask_record_names_the_operator_and_masks_tokens() -> None:
    """The audit record of an ask names who asked and masks token shapes."""
    event = ask_event(CORE, NOW, "use ghp_abcdefghijklmnopqrstuvwxyz0123456789 please")
    record = asked_record(event)
    assert record.tool == ASK_TOOL
    assert record.target == OPERATOR.name
    assert record.cause == (event.event_id,)
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in record.detail


def test_a_completed_turn_replies_with_its_final_message() -> None:
    """A completed turn's reply is its final message; a raised turn's is a failure."""
    assert reply_of(_completed("all good")) == (AuditOutcome.DONE, "all good")
    outcome, _ = reply_of(None)
    assert outcome is AuditOutcome.FAILED


async def test_a_turn_without_an_ask_records_no_reply() -> None:
    """The reply runtime passes other turns straight through."""
    audit = InMemoryAuditSink()
    inner = _Runtime(_completed("done"))
    wake = Wake(agent_id=CORE, events=(_other_event(),))
    assert (await OperatorReplyRuntime(inner, audit).run_turn(wake, None)).summary == "done"
    assert audit.events == []


async def test_a_turn_with_an_ask_records_the_reply() -> None:
    """The reply is recorded under the reply tool, caused by the ask, naming the asker."""
    audit = InMemoryAuditSink()
    operator = Actor(actor_id="u-1", name="Ada")
    event = ask_event(CORE, NOW, "status?", operator)
    wake = Wake(agent_id=CORE, events=(event,))
    redactor = Redactor([CREDENTIAL])
    runtime = OperatorReplyRuntime(
        _Runtime(_completed(f"fine, key {CREDENTIAL}")), audit, redactor, clock=lambda: NOW
    )
    await runtime.run_turn(wake, None)
    [record] = audit.events
    assert record.tool == REPLY_TOOL
    assert record.outcome is AuditOutcome.DONE
    assert record.target == "Ada"
    assert record.cause == (event.event_id,)
    assert record.at == NOW
    assert CREDENTIAL not in record.detail
    assert record.detail.startswith("fine, key ")


async def test_an_ask_delivered_into_a_running_turn_gets_its_reply() -> None:
    """An ask absorbed by a turn woken for something else is answered by that turn."""
    audit = InMemoryAuditSink()
    operator = Actor(actor_id="u-1", name="Ada")
    other = _other_event()
    asked = ask_event(CORE, NOW, "status?", operator)
    absorbed = replace(_completed("on it"), absorbed=(asked,))
    runtime = OperatorReplyRuntime(_Runtime(absorbed), audit, clock=lambda: NOW)
    await runtime.run_turn(Wake(agent_id=CORE, events=(other,)), None)
    [record] = audit.events
    assert record.tool == REPLY_TOOL
    assert record.target == "Ada"
    assert record.cause == (other.event_id, asked.event_id)
    assert record.detail == "on it"


async def test_a_turn_with_an_ask_replies_to_absorbed_asks_on_their_own() -> None:
    """An ask that joined a turn already answering one gets its own reply record."""
    audit = InMemoryAuditSink()
    operator = Actor(actor_id="u-1", name="Ada")
    first = ask_event(CORE, NOW, "status?", operator)
    second = ask_event(CORE, NOW + timedelta(seconds=1), "and the PR?", operator)
    absorbed = replace(_completed("both done"), absorbed=(second,))
    runtime = OperatorReplyRuntime(_Runtime(absorbed), audit, clock=lambda: NOW)
    await runtime.run_turn(Wake(agent_id=CORE, events=(first,)), None)
    assert [record.cause for record in audit.events] == [(first.event_id,), (second.event_id,)]
    assert all(record.detail.startswith("both done") for record in audit.events)


async def test_absorbed_events_without_an_ask_record_no_reply() -> None:
    """A turn that absorbed only non-ask events still records nothing."""
    audit = InMemoryAuditSink()
    absorbed = replace(_completed("done"), absorbed=(_other_event(),))
    runtime = OperatorReplyRuntime(_Runtime(absorbed), audit)
    await runtime.run_turn(Wake(agent_id=CORE, events=(_other_event(),)), None)
    assert audit.events == []


async def test_a_failed_turn_records_a_failed_reply() -> None:
    """A turn that raises still answers the ask, as a failure, and re-raises."""
    audit = InMemoryAuditSink()
    wake = Wake(agent_id=CORE, events=(ask_event(CORE, NOW, "hi"),))
    runtime = OperatorReplyRuntime(_Runtime(error=RuntimeError("sdk down")), audit)
    with pytest.raises(RuntimeError, match="sdk down"):
        await runtime.run_turn(wake, None)
    [record] = audit.events
    assert record.outcome is AuditOutcome.FAILED


async def test_a_stopped_turn_records_the_stopped_reply() -> None:
    """Cancelling a turn answers its ask as stopped."""
    audit = InMemoryAuditSink()
    wake = Wake(agent_id=CORE, events=(ask_event(CORE, NOW, "hi"),))
    task = asyncio.create_task(OperatorReplyRuntime(_Runtime(), audit).run_turn(wake, None))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [record] = audit.events
    assert record.outcome is AuditOutcome.FAILED
    assert record.detail == STOPPED_REPLY


async def test_a_broken_observer_does_not_break_the_turn() -> None:
    """Emitting to an observer that raises is logged, not raised."""
    await emit_safely(_Observer(broken=True), TurnEvent(kind=TurnEventKind.TEXT, text="x"))
    await emit_safely(None, TurnEvent(kind=TurnEventKind.TEXT, text="x"))


def test_text_deltas_stream_but_a_subagent_s_do_not() -> None:
    """A top-level text delta streams as text; a subagent's and other events do not."""
    delta = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hel"}}
    top = StreamEvent(uuid="u", session_id="s", event=delta)
    sub = StreamEvent(uuid="u", session_id="s", event=delta, parent_tool_use_id="t-1")
    start = StreamEvent(uuid="u", session_id="s", event={"type": "message_start"})
    known = Redactor()
    assert turn_events(top, known) == [TurnEvent(kind=TurnEventKind.TEXT, text="Hel")]
    assert turn_events(sub, known) == []
    assert turn_events(start, known) == []


def test_tool_calls_and_results_stream_masked() -> None:
    """Tool calls, pre-approved decisions and results stream, with credentials masked."""
    known = Redactor([CREDENTIAL])
    call = AssistantMessage(
        content=[
            TextBlock(text="checking"),
            ToolUseBlock(id="t-1", name="Bash", input={"command": f"echo {CREDENTIAL}"}),
            ToolUseBlock(id="t-2", name="mcp__omnissiah__comment", input={"body": "hi"}),
        ],
        model="claude-opus-5-5",
    )
    events = turn_events(call, known, frozenset({"mcp__omnissiah__comment"}))
    assert [(event.kind, event.tool, event.tool_use_id) for event in events] == [
        (TurnEventKind.TOOL_CALL, "Bash", "t-1"),
        (TurnEventKind.TOOL_CALL, "mcp__omnissiah__comment", "t-2"),
        (TurnEventKind.TOOL_DECISION, "mcp__omnissiah__comment", "t-2"),
    ]
    assert CREDENTIAL not in events[0].text
    assert events[2].allowed is True
    assert events[2].text == PREAPPROVED_REASON
    result = UserMessage(
        content=[
            ToolResultBlock(
                tool_use_id="t-1",
                content=[{"type": "text", "text": CREDENTIAL}, {"type": "image"}],
                is_error=True,
            )
        ]
    )
    [streamed] = turn_events(result, known)
    assert streamed.kind is TurnEventKind.TOOL_RESULT
    assert streamed.tool_use_id == "t-1"
    assert streamed.is_error
    assert CREDENTIAL not in streamed.text
    assert "[image]" in streamed.text


async def test_policy_decisions_stream_with_the_reason() -> None:
    """The wrapped permission check streams each allow and deny, and decides unchanged."""
    observer = _Observer()

    async def check(
        tool: str, arguments: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResult:
        """Allow Read and deny everything else.

        Args:
            tool: The tool.
            arguments: Its input, unused.
            context: The context, unused.

        Returns:
            The decision.
        """
        del arguments, context
        if tool == "Read":
            return PermissionResultAllow()
        return PermissionResultDeny(message=f"Bash is not granted ({CREDENTIAL})")

    wrapped = observed_check(check, observer, Redactor([CREDENTIAL]))
    allowed = await wrapped("Read", {}, ToolPermissionContext(tool_use_id="t-1"))
    denied = await wrapped("Bash", {}, ToolPermissionContext(tool_use_id="t-2"))
    assert isinstance(allowed, PermissionResultAllow)
    assert isinstance(denied, PermissionResultDeny)
    first, second = observer.events
    assert (first.kind, first.tool, first.tool_use_id, first.allowed) == (
        TurnEventKind.TOOL_DECISION,
        "Read",
        "t-1",
        True,
    )
    assert (second.tool, second.tool_use_id, second.allowed) == ("Bash", "t-2", False)
    assert "Bash is not granted" in second.text
    assert CREDENTIAL not in second.text


async def test_the_stream_keeps_each_ask_s_events_in_order(tmp_path: Path) -> None:
    """Events are read back per ask, oldest first, after a sequence number."""
    stream = SqliteTurnStream(tmp_path)
    try:
        first = TurnEvent(kind=TurnEventKind.TEXT, text="a")
        second = TurnEvent(kind=TurnEventKind.TOOL_DECISION, tool="Bash", allowed=False, text="no")
        await stream.append(CORE, ("ask-1",), first)
        await stream.append(CORE, ("ask-2",), TurnEvent(kind=TurnEventKind.TEXT, text="b"))
        await stream.append(CORE, ("ask-1", "ask-3"), second)
        read = await stream.events_for(CORE, "ask-1")
        assert [item.event for item in read] == [first, second]
        later = await stream.events_for(CORE, "ask-1", after=read[0].seq)
        assert [item.event for item in later] == [second]
        assert [item.event for item in await stream.events_for(CORE, "ask-3")] == [second]
        assert await stream.events_for(AgentId("other"), "ask-1") == ()
    finally:
        stream.close()


async def test_old_streamed_events_are_dropped_on_open(tmp_path: Path) -> None:
    """Events past the retention window are gone the next time the store opens."""
    stream = SqliteTurnStream(tmp_path, clock=lambda: NOW)
    await stream.append(CORE, ("ask-1",), TurnEvent(kind=TurnEventKind.TEXT, text="a"))
    stream.close()
    reopened = SqliteTurnStream(tmp_path, clock=lambda: NOW + timedelta(days=2))
    try:
        assert await reopened.events_for(CORE, "ask-1") == ()
    finally:
        reopened.close()


async def test_interrupts_reach_the_stop_board_once(tmp_path: Path) -> None:
    """A pending interrupt stops the SME's waiting turn and is then handled."""
    stream = SqliteTurnStream(tmp_path)
    board = StopBoard()
    try:
        waiting = asyncio.create_task(board.stopped(CORE))
        await asyncio.sleep(0)
        await stream.request_interrupt(CORE)
        await stream.request_interrupt(CORE)
        await InterruptPoller(stream, board).poll_once()
        await asyncio.wait_for(waiting, timeout=1)
        assert await stream.take_interrupts() == []
    finally:
        stream.close()


async def test_ask_threads_are_kept_with_their_operator(tmp_path: Path) -> None:
    """Each ask's thread and operator read back by its event ID."""
    stream = SqliteTurnStream(tmp_path)
    try:
        operator = Actor(actor_id="u-1", name="Ada")
        await stream.record_ask(CORE, "ask-1", "thread-1", operator, NOW)
        threads = await stream.threads(CORE)
        assert threads["ask-1"].thread_id == "thread-1"
        assert threads["ask-1"].operator == operator
        assert await stream.threads(AgentId("other")) == {}
    finally:
        stream.close()


async def test_only_turns_answering_an_ask_stream(tmp_path: Path) -> None:
    """The observer factory opens nothing for a wake without an ask."""
    stream = SqliteTurnStream(tmp_path)
    try:
        observers = StreamObservers(stream)
        assert await observers(Wake(agent_id=CORE, events=(_other_event(),))) is None
        event = ask_event(CORE, NOW, "hi")
        observer = await observers(Wake(agent_id=CORE, events=(event,)))
        assert observer is not None
        await observer.emit(TurnEvent(kind=TurnEventKind.TEXT, text="hello"))
        [item] = await stream.events_for(CORE, event.event_id)
        assert item.event.text == "hello"
    finally:
        stream.close()


async def test_asking_an_unknown_sme_is_refused(tmp_path: Path) -> None:
    """An SME the registry does not hold is named."""
    channel = await _install(tmp_path)
    with pytest.raises(control.UnknownSmeError):
        await channel.send(AgentId("nobody"), "hi")


@pytest.mark.parametrize(
    ("status", "expected"),
    [(SmeStatus.PAUSED, "is paused"), (SmeStatus.RETIRED, "is retired")],
)
async def test_a_paused_or_retired_sme_refuses(
    tmp_path: Path, status: SmeStatus, expected: str
) -> None:
    """A paused or retired SME takes no ask."""
    channel = await _install(tmp_path, status=status)
    with pytest.raises(AskRefusedError, match=expected):
        await channel.send(CORE, "hi")


async def test_the_kill_switch_refuses(tmp_path: Path) -> None:
    """An engaged kill switch refuses the ask."""
    channel = await _install(tmp_path)
    store = SqliteRegistryStore(tmp_path / "data")
    try:
        await store.engage_kill_switch("runaway spend", NOW)
    finally:
        store.close()
    with pytest.raises(AskRefusedError, match="runaway spend"):
        await channel.send(CORE, "hi")


async def test_asking_while_up_is_not_running_is_refused(tmp_path: Path) -> None:
    """Without a running `omnissiah up`, the ask is refused and nothing is queued."""
    channel = await _install(tmp_path, running=False)
    with pytest.raises(AskRefusedError, match="not running"):
        await channel.send(CORE, "hi")
    with pytest.raises(AskRefusedError, match="not running"):
        await channel.interrupt(CORE)


async def test_a_full_budget_refuses(tmp_path: Path) -> None:
    """A global ceiling below one turn's reservation refuses the ask."""
    channel = await _install(tmp_path, config="daily_budget_usd = 1\n" + CONFIG)
    with pytest.raises(AskRefusedError, match="global daily budget"):
        await channel.send(CORE, "hi")


async def test_an_empty_message_or_bad_thread_is_refused(tmp_path: Path) -> None:
    """Blank messages and blank thread IDs are refused before anything is written."""
    channel = await _install(tmp_path)
    with pytest.raises(ValueError, match="empty"):
        await channel.send(CORE, "   ")
    with pytest.raises(ValueError, match="thread ID"):
        await channel.send(CORE, "hi", thread_id=" ")


async def test_sending_records_and_queues_the_ask(tmp_path: Path) -> None:
    """A sent ask is in the audit trail, the thread table and the queue."""
    channel = await _install(tmp_path)
    operator = Actor(actor_id="u-1", name="Ada")
    sent = await channel.send(CORE, " what changed? ", thread_id="t-1", operator=operator)
    assert (sent.message, sent.thread_id, sent.operator) == ("what changed?", "t-1", "Ada")
    data = tmp_path / "data"
    [entry] = await AuditReader(data).by_tool(CORE, (ASK_TOOL,))
    assert entry.cause == (sent.event_id,)
    assert entry.target == "Ada"
    stream = SqliteTurnStream(data)
    try:
        assert (await stream.threads(CORE))[sent.event_id].thread_id == "t-1"
    finally:
        stream.close()
    queue = SqliteLockQueue(data)
    try:
        lease = await queue.claim("test", timedelta(minutes=1))
    finally:
        queue.close()
    assert lease is not None
    assert ask_ids(lease.wake) == (sent.event_id,)
    assert lease.wake.events[0].actor == operator


async def test_ask_streams_the_turn_and_returns_the_reply(tmp_path: Path) -> None:
    """The entry point hands over every streamed event, then the recorded reply."""
    channel = await _install(tmp_path)
    streamed = [
        TurnEvent(kind=TurnEventKind.TEXT, text="Look"),
        TurnEvent(kind=TurnEventKind.TOOL_CALL, tool="Read", tool_use_id="t-1", text="{}"),
        TurnEvent(kind=TurnEventKind.TOOL_DECISION, tool="Read", tool_use_id="t-1", allowed=True),
        TurnEvent(kind=TurnEventKind.TOOL_RESULT, tool_use_id="t-1", text="file"),
    ]
    seen: list[StreamedEvent] = []

    async def on_event(item: StreamedEvent) -> None:
        """Keep one streamed event.

        Args:
            item: The event.
        """
        seen.append(item)

    worker = asyncio.create_task(_serve_one(tmp_path / "data", streamed, "All clear."))
    reply = await channel.ask(
        CORE,
        "anything new?",
        AskOptions(thread_id="t-9", on_event=on_event, wait=timedelta(seconds=10)),
    )
    wake = await worker
    assert reply.ok
    assert reply.text == "All clear."
    assert reply.event_id == ask_ids(wake)[0]
    assert [item.event for item in seen] == streamed
    conversation = await channel.conversation(CORE, thread_id="t-9")
    assert [(item.role, item.text) for item in conversation.messages] == [
        ("operator", "anything new?"),
        ("sme", "All clear."),
    ]
    assert conversation.waiting == ()
    assert (await channel.conversation(CORE, thread_id="other")).messages == ()


async def test_an_unanswered_ask_times_out_and_waits(tmp_path: Path) -> None:
    """No reply in time raises, and the ask is listed as waiting."""
    channel = await _install(tmp_path)
    with pytest.raises(ReplyTimeoutError):
        await channel.ask(CORE, "hello?", AskOptions(wait=timedelta(milliseconds=30)))
    conversation = await channel.conversation(CORE)
    [message] = conversation.messages
    assert conversation.waiting == (message.event_ids[0],)
    assert message.operator == OPERATOR.name


async def test_interrupt_is_written_for_up_to_take(tmp_path: Path) -> None:
    """An interrupt request waits in the turn stream for the running `up`."""
    channel = await _install(tmp_path)
    await channel.interrupt(CORE)
    with pytest.raises(control.UnknownSmeError):
        await channel.interrupt(AgentId("nobody"))
    stream = SqliteTurnStream(tmp_path / "data")
    try:
        assert await stream.take_interrupts() == [CORE]
    finally:
        stream.close()


def test_turn_events_serialize_tool_input_as_json() -> None:
    """A tool call's input streams as JSON text."""
    call = AssistantMessage(
        content=[ToolUseBlock(id="t-1", name="Read", input={"path": "a.py"})], model="m"
    )
    [event] = turn_events(call, Redactor())
    assert json.loads(event.text) == {"path": "a.py"}
