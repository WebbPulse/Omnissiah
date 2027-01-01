"""Tests for the local chat with the root SME: turns, streamed events, stops and their audit."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.core.ask import (
    ASK_TOOL,
    OPERATOR,
    REPLY_TOOL,
    OperatorReplyRuntime,
    TurnEvent,
    TurnEventKind,
    ask_ids,
)
from omnissiah.core.delegation import (
    DelegationEnd,
    DelegationOutcome,
    DelegationTarget,
    completed_event,
    started_event,
)
from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import AgentId, AuditOutcome, TurnOutcome, TurnResult, Wake
from omnissiah.core.registry import ChangeKind, Sme, SmeChange, SmeStatus
from omnissiah.core.sme_tree import NodeKind, NodeState
from omnissiah.local.ask import OperatorChannel
from omnissiah.local.audit_store import AuditReader, SqliteAuditSink
from omnissiah.local.chat import (
    DECISION_TOOL,
    STOP_TOOL,
    STOPPED_STATUS,
    ChatError,
    ChatService,
    ChatTiming,
)
from omnissiah.local.chat_store import (
    ChatMessage,
    DelegationCompleted,
    DelegationStarted,
    MessageCancelled,
    MessageDelivered,
    MessageDelta,
    MessageQueued,
    StoredEvent,
    ToolCall,
    TurnFailed,
)
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.reload import ReloadState, write_reload_state
from omnissiah.local.turn_stream import SqliteTurnStream, StreamObservers

if TYPE_CHECKING:
    from pathlib import Path

    from omnissiah.core.models import RuntimeStatus, SessionRef

pytestmark = [pytest.mark.anyio, pytest.mark.component]

ROOT: Final = AgentId("workspace-acme")
NOW: Final = datetime(2026, 12, 11, 12, tzinfo=UTC)
FAST: Final = timedelta(milliseconds=10)
TIMING: Final = ChatTiming(
    poll=FAST, ping=timedelta(milliseconds=50), reply_timeout=timedelta(seconds=20)
)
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
  - id: hub
    description: Route cross-area work.
    tracker: {kind: workspace, id: acme}
    repos: []
    checks: []
    model: claude-opus-5-5
"""
STREAMED: Final = (
    TurnEvent(kind=TurnEventKind.TEXT, text="Looking"),
    TurnEvent(kind=TurnEventKind.TOOL_CALL, tool="Read", tool_use_id="t-1", text='{"p": 1}'),
    TurnEvent(kind=TurnEventKind.TOOL_DECISION, tool="Read", tool_use_id="t-1", allowed=True),
    TurnEvent(kind=TurnEventKind.TOOL_CALL, tool="Bash", tool_use_id="t-2", text="rm -rf"),
    TurnEvent(
        kind=TurnEventKind.TOOL_DECISION,
        tool="Bash",
        tool_use_id="t-2",
        text="rm is not allowed",
        allowed=False,
    ),
    TurnEvent(kind=TurnEventKind.TOOL_RESULT, tool_use_id="t-1", text="file body"),
)
TEAM: Final = DelegationTarget(
    agent_id=AgentId("team-core"),
    scope_id="core",
    name="Core team",
    kind=NodeKind.TEAM,
    state=NodeState.ACTIVE,
    parent_id="workspace",
)
PAUSED: Final = DelegationTarget(
    agent_id=AgentId("project-web"),
    scope_id="web",
    name="Web project",
    kind=NodeKind.PROJECT,
    state=NodeState.ACTIVE,
    parent_id="core",
)
TEAM_ASK: Final = "ask-team"
DELEGATED: Final = (
    TurnEvent(kind=TurnEventKind.TEXT, text="Checking the board"),
    TurnEvent(kind=TurnEventKind.TOOL_CALL, tool="Grep", tool_use_id="d-1", text="release"),
    TurnEvent(kind=TurnEventKind.TOOL_DECISION, tool="Grep", tool_use_id="d-1", allowed=True),
    TurnEvent(kind=TurnEventKind.TOOL_RESULT, tool_use_id="d-1", text="3 matches"),
)
DELEGATING: Final = (
    started_event(ROOT, TEAM, TEAM_ASK, "When can we ship?"),
    completed_event(
        ROOT,
        TEAM,
        TEAM_ASK,
        timedelta(seconds=2),
        DelegationEnd(DelegationOutcome.ANSWERED, "Friday."),
    ),
    started_event(ROOT, PAUSED, "", "Is the site ready?"),
    completed_event(
        ROOT,
        PAUSED,
        "",
        timedelta(0),
        DelegationEnd(DelegationOutcome.REFUSED, "Web project is paused"),
    ),
)
STREAMED_TYPES: Final = (
    "turn.started",
    "message.delta",
    "tool.call",
    "tool.decision",
    "tool.call",
    "tool.decision",
    "tool.result",
    "turn.completed",
)


class ScriptedRuntime:
    """A runtime that replies with a set message, or waits until cancelled."""

    def __init__(self, reply: str | None) -> None:
        """Script the turn.

        Args:
            reply: The model's final message; None makes the turn wait until cancelled.
        """
        self.reply = reply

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
        """
        del session
        if self.reply is None:
            await asyncio.Event().wait()
        return TurnResult(
            agent_id=wake.agent_id,
            outcome=TurnOutcome.COMPLETED,
            session=None,
            cost_micro_usd=0,
            summary=self.reply or "",
        )


async def register_root(data_dir: Path, status: SmeStatus = SmeStatus.DORMANT) -> None:
    """Register the workspace hub, the root SME.

    Args:
        data_dir: The data directory.
        status: Its status.
    """
    store = SqliteRegistryStore(data_dir)
    sme = Sme(
        agent_id=ROOT,
        tracker=TrackerScope(TrackerScopeKind.WORKSPACE, "acme"),
        name="Workspace hub",
        status=status,
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        scope_ids=("hub",),
    )
    try:
        await store.apply([SmeChange(kind=ChangeKind.CREATED, after=sme)])
    finally:
        store.close()


async def install(
    tmp_path: Path,
    *,
    status: SmeStatus | None = SmeStatus.DORMANT,
    running: bool = True,
) -> LocalConfigService:
    """Write a config and manifest, register the root and mark `omnissiah up` running.

    Args:
        tmp_path: The directory to write into.
        status: The root's status, or None to register no root.
        running: Whether `omnissiah up` reads as running.

    Returns:
        The config service over the install.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    if status is not None:
        await register_root(data_dir, status)
    if running:
        write_reload_state(data_dir, ReloadState(applied_at=NOW))
    return LocalConfigService(path)


def fast_chat(service: LocalConfigService) -> ChatService:
    """Build a chat that polls quickly.

    Args:
        service: The install's config service.

    Returns:
        The chat.
    """
    channel = OperatorChannel(service, poll_interval=FAST)
    return ChatService(service, channel=channel, timing=TIMING)


async def serve(data_dir: Path, events: tuple[TurnEvent, ...], reply: str | None) -> Wake:
    """Act as `omnissiah up` for one ask: claim it, stream its events and answer it.

    Args:
        data_dir: The data directory.
        events: What the turn streams.
        reply: The model's final message; None runs the turn until an interrupt stops it.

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
        runtime = OperatorReplyRuntime(ScriptedRuntime(reply), audit)
        turn = asyncio.create_task(runtime.run_turn(lease.wake, None))
        if reply is None:
            while True:
                if ROOT in await stream.take_interrupts():
                    break
                await asyncio.sleep(FAST.total_seconds())
            turn.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await turn
        await queue.complete(lease)
        return lease.wake
    finally:
        queue.close()
        stream.close()
        audit.close()


async def logged(chat: ChatService, thread_id: str, after: int = 0) -> list[StoredEvent]:
    """Read a thread's logged events without waiting for more.

    Args:
        chat: The chat.
        thread_id: The thread.
        after: The sequence number to read after.

    Returns:
        The events, oldest first.
    """
    return [item async for item in chat.follow(thread_id, after, follow=False) if item]


async def test_a_message_streams_its_turn_into_the_thread(tmp_path: Path) -> None:
    """A message reaches the root, and its turn's events and reply fill the thread."""
    chat = fast_chat(await install(tmp_path))
    try:
        thread = await chat.create_thread(None)
        assert await chat.resume_point(thread.id, None) == 0
        accepted = await chat.post(thread.id, "what changed?")
        wake = await serve(tmp_path / "data", STREAMED, "All clear.")
        await chat.drain()
        assert accepted.turn_id == ask_ids(wake)[0]
        items = await logged(chat, thread.id)
        assert tuple(item.event.type for item in items) == STREAMED_TYPES
        seqs = [item.seq for item in items]
        assert seqs == sorted(set(seqs))
        assert all(item.event.turn_id == accepted.turn_id for item in items)
        messages = (await chat.messages(thread.id)).messages
        assert [message.role for message in messages] == ["user", "tool", "tool", "assistant"]
        assert messages[0].text == "what changed?"
        assert (messages[-1].text, messages[-1].agent_id) == ("All clear.", ROOT)
        read, bash = messages[1].tool, messages[2].tool
        assert read is not None
        assert (read.name, read.decision, read.result_summary) == ("Read", "allowed", "file body")
        assert bash is not None
        assert (bash.name, bash.decision, bash.reason) == ("Bash", "denied", "rm is not allowed")
        [listed] = (await chat.threads()).threads
        assert listed.title == "what changed?"
        assert listed.last_message_preview == "All clear."
    finally:
        await chat.aclose()
    entries = await AuditReader(tmp_path / "data").by_tool(
        ROOT, (ASK_TOOL, REPLY_TOOL, DECISION_TOOL)
    )
    assert sorted(entry.tool for entry in entries) == sorted(
        (ASK_TOOL, DECISION_TOOL, DECISION_TOOL, REPLY_TOOL)
    )
    assert {entry.target for entry in entries} == {OPERATOR.name}
    [denied] = [entry for entry in entries if entry.outcome is AuditOutcome.DENIED]
    assert denied.tool == DECISION_TOOL
    assert "rm is not allowed" in denied.detail


async def test_streams_resume_after_the_last_event_seen(tmp_path: Path) -> None:
    """A stream resumes after the client's last event ID, else carries only new events."""
    chat = fast_chat(await install(tmp_path))
    try:
        thread = await chat.create_thread("Resume")
        await chat.post(thread.id, "hello")
        await serve(tmp_path / "data", STREAMED, "Hi.")
        await chat.drain()
        items = await logged(chat, thread.id)
        newest = items[-1].seq
        assert await chat.resume_point(thread.id, None) == newest
        assert await chat.resume_point(thread.id, str(items[2].seq)) == items[2].seq
        assert await logged(chat, thread.id, items[2].seq) == items[3:]
        with pytest.raises(ChatError) as invalid:
            await chat.resume_point(thread.id, "abc")
        assert invalid.value.problem.status == 422
        with pytest.raises(ChatError) as missing:
            await chat.resume_point("nope", None)
        assert missing.value.problem.status == 404
        stream = chat.follow(thread.id, newest, follow=True)
        assert await anext(stream) is None
        await stream.aclose()
    finally:
        await chat.aclose()


async def test_a_message_posted_during_a_turn_is_queued_and_runs_next(tmp_path: Path) -> None:
    """A second message queues behind the running turn, which a stop ends; then it runs."""
    data_dir = tmp_path / "data"
    chat = fast_chat(await install(tmp_path))
    try:
        thread = await chat.create_thread(None)
        assert (await chat.stop(thread.id)).turn_id is None
        accepted = await chat.post(thread.id, "long job")
        assert accepted.state == "delivered"
        stopped = accepted.turn_id
        assert stopped is not None
        worker = asyncio.create_task(serve(data_dir, (), None))
        queued = await chat.post(thread.id, "again")
        assert (queued.state, queued.turn_id) == ("queued", None)
        assert queued.queued_id is not None
        [waiting] = (await chat.messages(thread.id)).queued
        assert (waiting.id, waiting.text, waiting.state) == (queued.queued_id, "again", "queued")
        assert (await chat.stop(thread.id)).turn_id == stopped
        await worker
        wake = await serve(data_dir, (), "Done again.")
        await chat.drain()
        events = [item.event for item in await logged(chat, thread.id)]
        failed = [event for event in events if isinstance(event, TurnFailed)]
        assert [event.turn_id for event in failed] == [stopped]
        assert failed[0].problem.status == STOPPED_STATUS
        [delivered] = [event for event in events if isinstance(event, MessageDelivered)]
        assert delivered.queued_id == queued.queued_id
        assert ask_ids(wake) == (delivered.turn_id,)
        assert delivered.turn_id != stopped
        assert [event.type for event in events if event.turn_id == delivered.turn_id] == [
            "message.delivered",
            "turn.started",
            "turn.completed",
        ]
        listed = await chat.messages(thread.id)
        assert [(message.role, message.turn_id) for message in listed.messages] == [
            ("user", stopped),
            ("system", stopped),
            ("user", delivered.turn_id),
            ("assistant", delivered.turn_id),
        ]
        assert listed.messages[-1].text == "Done again."
        assert listed.queued == ()
    finally:
        await chat.aclose()
    [entry] = await AuditReader(data_dir).by_tool(ROOT, (STOP_TOOL,))
    assert entry.target == OPERATOR.name
    assert stopped in entry.detail


async def test_messages_queued_behind_a_turn_run_in_order_once_each(tmp_path: Path) -> None:
    """Messages posted while turns run each become one turn, in order, with one reply each."""
    data_dir = tmp_path / "data"
    texts = ("first", "second", "third", "fourth")
    chat = fast_chat(await install(tmp_path))
    try:
        thread = await chat.create_thread(None)
        accepted = [await chat.post(thread.id, text) for text in texts]
        assert [turn.state for turn in accepted] == ["delivered", "queued", "queued", "queued"]
        queued_ids = [turn.queued_id for turn in accepted[1:]]
        listed = (await chat.messages(thread.id)).queued
        assert [(message.id, message.text) for message in listed] == list(
            zip(queued_ids, texts[1:], strict=True)
        )
        wakes = [await serve(data_dir, (), f"re: {text}") for text in texts]
        await chat.drain()
        events = [item.event for item in await logged(chat, thread.id)]
        assert [
            event.queued_id for event in events if isinstance(event, MessageQueued)
        ] == queued_ids
        delivered = [event for event in events if isinstance(event, MessageDelivered)]
        assert [event.queued_id for event in delivered] == queued_ids
        turns = [accepted[0].turn_id, *(event.turn_id for event in delivered)]
        assert len(set(turns)) == len(texts)
        assert [ask_ids(wake) for wake in wakes] == [(turn,) for turn in turns]
        messages = (await chat.messages(thread.id)).messages
        assert [(message.role, message.text, message.turn_id) for message in messages] == [
            entry
            for text, turn in zip(texts, turns, strict=True)
            for entry in (("user", text, turn), ("assistant", f"re: {text}", turn))
        ]
        assert (await chat.messages(thread.id)).queued == ()
    finally:
        await chat.aclose()


async def test_a_queued_message_can_be_cancelled_only_before_it_is_sent(tmp_path: Path) -> None:
    """A cancel drops a waiting message; once a message was sent or cancelled it is refused."""
    data_dir = tmp_path / "data"
    chat = fast_chat(await install(tmp_path))
    try:
        thread = await chat.create_thread(None)
        await chat.post(thread.id, "long job")
        dropped = (await chat.post(thread.id, "never mind")).queued_id
        kept = (await chat.post(thread.id, "and then")).queued_id
        assert dropped is not None
        assert kept is not None
        cancelled = await chat.cancel(thread.id, dropped)
        assert (cancelled.id, cancelled.text, cancelled.state) == (
            dropped,
            "never mind",
            "cancelled",
        )
        with pytest.raises(ChatError) as again:
            await chat.cancel(thread.id, dropped)
        assert again.value.problem.status == 409
        with pytest.raises(ChatError) as unknown:
            await chat.cancel(thread.id, "nope")
        assert unknown.value.problem.status == 404
        with pytest.raises(ChatError) as elsewhere:
            await chat.cancel("nope", kept)
        assert elsewhere.value.problem.status == 404
        assert [message.id for message in (await chat.messages(thread.id)).queued] == [kept]
        await serve(data_dir, (), "Done.")
        await serve(data_dir, (), "Then done.")
        await chat.drain()
        with pytest.raises(ChatError) as sent:
            await chat.cancel(thread.id, kept)
        assert sent.value.problem.status == 409
        messages = (await chat.messages(thread.id)).messages
        assert [message.text for message in messages if message.role == "user"] == [
            "long job",
            "and then",
        ]
        events = [item.event for item in await logged(chat, thread.id)]
        [gone] = [event for event in events if isinstance(event, MessageCancelled)]
        assert gone.queued_id == dropped
        [delivered] = [event for event in events if isinstance(event, MessageDelivered)]
        assert delivered.queued_id == kept
    finally:
        await chat.aclose()


async def test_a_paused_root_or_engaged_kill_switch_locks_the_chat(tmp_path: Path) -> None:
    """A paused root and an engaged kill switch refuse a message with 423."""
    chat = fast_chat(await install(tmp_path, status=SmeStatus.PAUSED))
    try:
        thread = await chat.create_thread(None)
        with pytest.raises(ChatError) as paused:
            await chat.post(thread.id, "hi")
        assert paused.value.problem.status == 423
        messages = (await chat.messages(thread.id)).messages
        assert [message.role for message in messages] == ["user", "system"]
        assert messages[0].text == "hi"
        assert messages[1].text.startswith("Turn blocked: ")
        assert await chat.resume_point(thread.id, None) == 0
    finally:
        await chat.aclose()
    other = tmp_path / "killed"
    other.mkdir()
    chat = fast_chat(await install(other))
    registry = SqliteRegistryStore(other / "data")
    try:
        await registry.engage_kill_switch("runaway spend", NOW)
    finally:
        registry.close()
    try:
        thread = await chat.create_thread(None)
        with pytest.raises(ChatError, match="runaway spend") as killed:
            await chat.post(thread.id, "hi")
        assert killed.value.problem.status == 423
    finally:
        await chat.aclose()


@pytest.mark.parametrize(
    ("status", "running", "text", "expected"),
    [
        (None, True, "hi", 503),
        (SmeStatus.DORMANT, False, "hi", 503),
        (SmeStatus.DORMANT, True, "   ", 422),
    ],
)
async def test_messages_without_a_root_runtime_or_text_are_refused(
    tmp_path: Path, status: SmeStatus | None, *, running: bool, text: str, expected: int
) -> None:
    """No root, no running `omnissiah up` and an empty message are each refused."""
    chat = fast_chat(await install(tmp_path, status=status, running=running))
    try:
        thread = await chat.create_thread(None)
        with pytest.raises(ChatError) as refused:
            await chat.post(thread.id, text)
        assert refused.value.problem.status == expected
        messages = (await chat.messages(thread.id)).messages
        if expected == 422:
            assert messages == ()
        else:
            assert [message.role for message in messages] == ["user", "system"]
            assert messages[1].text.endswith(refused.value.problem.detail)
        with pytest.raises(ChatError) as missing:
            await chat.post("nope", "hi")
        assert missing.value.problem.status == 404
    finally:
        await chat.aclose()


async def test_a_message_refused_for_want_of_a_root_stays_in_the_thread(
    tmp_path: Path,
) -> None:
    """A refused message and its reason survive a reload, and a later message still runs."""
    service = await install(tmp_path, status=None)
    chat = fast_chat(service)
    try:
        thread = await chat.create_thread(None)
        with pytest.raises(ChatError) as refused:
            await chat.post(thread.id, "what changed?")
        assert refused.value.problem.title == "No root SME"
    finally:
        await chat.aclose()
    reloaded = fast_chat(service)
    try:
        messages = (await reloaded.messages(thread.id)).messages
        assert [message.role for message in messages] == ["user", "system"]
        assert messages[0].text == "what changed?"
        assert messages[1].text == f"No root SME: {refused.value.problem.detail}"
        assert messages[0].turn_id == messages[1].turn_id
        [listed] = (await reloaded.threads()).threads
        assert listed.title == "what changed?"
        await register_root(tmp_path / "data")
        accepted = await reloaded.post(thread.id, "and now?")
        await serve(tmp_path / "data", (), "Done.")
        await reloaded.drain()
        roles = [message.role for message in (await reloaded.messages(thread.id)).messages]
        assert roles == ["user", "system", "user", "assistant"]
        assert accepted.turn_id != messages[0].turn_id
    finally:
        await reloaded.aclose()


async def test_a_restarted_chat_picks_up_a_running_turn(tmp_path: Path) -> None:
    """A turn still running when the chat closed is watched again and finished on reopen."""
    service = await install(tmp_path)
    first = fast_chat(service)
    try:
        thread = await first.create_thread(None)
        await first.post(thread.id, "keep going")
    finally:
        await first.aclose()
    await serve(tmp_path / "data", (TurnEvent(kind=TurnEventKind.TEXT, text="Done"),), "Done.")
    second = fast_chat(service)
    try:
        await second.messages(thread.id)
        await second.drain()
        messages = (await second.messages(thread.id)).messages
        assert [message.role for message in messages] == ["user", "assistant"]
        types = [item.event.type for item in await logged(second, thread.id)]
        assert types == ["turn.started", "message.delta", "turn.completed"]
    finally:
        await second.aclose()


def assert_delegation_history(messages: tuple[ChatMessage, ...]) -> None:
    """Check the history of a turn that delegated once with an answer and once refused.

    Args:
        messages: The thread's history.
    """
    assert [message.role for message in messages] == [
        "user",
        "delegation",
        "tool",
        "delegation",
        "assistant",
    ]
    team, grep, web = messages[1].delegation, messages[2].tool, messages[3].delegation
    assert team is not None
    assert (team.delegation_id, team.sme.name, team.task) == (
        TEAM_ASK,
        "Core team",
        "When can we ship?",
    )
    assert (team.result_summary, team.is_error) == ("Friday.", False)
    assert grep is not None
    assert messages[2].delegation_id == TEAM_ASK
    assert (grep.name, grep.decision, grep.result_summary) == ("Grep", "allowed", "3 matches")
    assert web is not None
    assert (web.task, web.result_summary, web.is_error) == (
        "Is the site ready?",
        "Web project is paused",
        True,
    )


async def test_delegations_stream_their_ask_progress_and_answer(tmp_path: Path) -> None:
    """Each delegation streams its SME and ask, the SME's own turn, then its answer."""
    chat = fast_chat(await install(tmp_path))
    stream = SqliteTurnStream(tmp_path / "data")
    try:
        for event in DELEGATED:
            await stream.append(TEAM.agent_id, (TEAM_ASK,), event)
    finally:
        stream.close()
    try:
        thread = await chat.create_thread(None)
        accepted = await chat.post(thread.id, "ship date?")
        await serve(tmp_path / "data", DELEGATING, "Friday.")
        await chat.drain()
        events = [item.event for item in await logged(chat, thread.id)]
        assert [event.type for event in events] == [
            "turn.started",
            "delegation.started",
            "message.delta",
            "tool.call",
            "tool.decision",
            "tool.result",
            "delegation.completed",
            "delegation.started",
            "delegation.completed",
            "turn.completed",
        ]
        assert all(event.turn_id == accepted.turn_id for event in events)
        started, delta, call = events[1], events[2], events[3]
        assert isinstance(started, DelegationStarted)
        assert (started.delegation_id, started.parent_delegation_id) == (TEAM_ASK, None)
        assert (started.sme.id, started.sme.name, started.sme.kind) == (
            "team-core",
            "Core team",
            "team",
        )
        assert started.task == "When can we ship?"
        assert isinstance(delta, MessageDelta)
        assert (delta.delegation_id, delta.text) == (TEAM_ASK, "Checking the board")
        assert isinstance(call, ToolCall)
        assert (call.delegation_id, call.name, call.input_summary) == (TEAM_ASK, "Grep", "release")
        assert {event.model_dump()["delegation_id"] for event in events[2:7]} == {TEAM_ASK}
        answered = events[6]
        assert isinstance(answered, DelegationCompleted)
        assert (answered.result_summary, answered.is_error) == ("Friday.", False)
        refused_start, refused = events[7], events[8]
        assert isinstance(refused_start, DelegationStarted)
        assert isinstance(refused, DelegationCompleted)
        assert refused.delegation_id == refused_start.delegation_id != TEAM_ASK
        assert (refused_start.sme.kind, refused_start.task) == ("project", "Is the site ready?")
        assert (refused.result_summary, refused.is_error) == ("Web project is paused", True)
        assert_delegation_history((await chat.messages(thread.id)).messages)
    finally:
        await chat.aclose()
    [decided] = await AuditReader(tmp_path / "data").by_tool(TEAM.agent_id, (DECISION_TOOL,))
    assert decided.outcome is AuditOutcome.DONE
    assert accepted.turn_id in decided.cause


async def test_two_chats_relay_a_turn_once(tmp_path: Path) -> None:
    """A second chat leaves a turn to the chat holding its watch lease, then takes it over."""
    service = await install(tmp_path)
    first, second = fast_chat(service), fast_chat(service)
    try:
        thread = await first.create_thread(None)
        await first.post(thread.id, "what changed?")
        await second.messages(thread.id)
        await second.catch_up(thread.id)
        await serve(tmp_path / "data", STREAMED, "All clear.")
        await first.drain()
        await second.drain()
        assert tuple(item.event.type for item in await logged(second, thread.id)) == STREAMED_TYPES
        roles = [message.role for message in (await second.messages(thread.id)).messages]
        assert roles == ["user", "tool", "tool", "assistant"]
        await second.post(thread.id, "and now?")
        await second.aclose()
        await first.catch_up(thread.id)
        await serve(tmp_path / "data", (), "Nothing new.")
        await first.catch_up(thread.id)
        assert await first.running(thread.id) is None
        assert (await first.messages(thread.id)).messages[-1].text == "Nothing new."
    finally:
        await first.aclose()
        await second.aclose()
