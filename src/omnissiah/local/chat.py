"""The chat the local UI holds with the root SME: threads, turns, stops and the event log.

A person talks only to the root SME, the workspace hub, which delegates to the others.
`ChatService` sends each message through `OperatorChannel`, the path every ask takes, and
watches the turn in the background: each streamed text piece, tool call, policy decision
and tool result becomes a chat event in the thread's log, and tool calls also enter the
thread's history. `follow` replays that log from any point, so a client that reconnects
with `Last-Event-ID` misses nothing.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Final

from omnissiah.core.ask import OPERATOR, STOPPED_REPLY, TurnEvent, TurnEventKind
from omnissiah.core.manifest import TrackerScopeKind
from omnissiah.core.models import AgentId, AuditEvent, AuditOutcome
from omnissiah.core.registry import SmeStatus
from omnissiah.local.ask import (
    NOT_RUNNING,
    AskRefusedError,
    AskSent,
    OperatorChannel,
    Reply,
    ReplyTimeoutError,
)
from omnissiah.local.audit_store import SqliteAuditSink
from omnissiah.local.chat_store import (
    ChatEvent,
    ChatMessage,
    ChatProblem,
    ChatThread,
    ChatTurn,
    Decision,
    MessageDelta,
    MessageList,
    SqliteChatStore,
    StoredEvent,
    ThreadList,
    ToolCall,
    ToolDecisionEvent,
    ToolKey,
    ToolRecord,
    ToolResult,
    TurnCompleted,
    TurnFailed,
    TurnStarted,
    TurnState,
    clip,
)
from omnissiah.local.config_service import LocalConfigService, View
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.turn_stream import StreamedEvent

LOG: Final = logging.getLogger(__name__)
STOP_TOOL: Final = "operator.stop"
DECISION_TOOL: Final = "operator.tool_decision"
INPUT_LENGTH: Final = 500
RESULT_LENGTH: Final = 2_000
STOPPED_STATUS: Final = 499
NO_ROOT: Final = (
    "The manifest configures no workspace scope, so there is no root SME to talk to. "
    "Add one and let `omnissiah up` sync it, then try again."
)


def _now() -> datetime:
    """Read the current time.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class ChatTiming:
    """How often the chat polls and how long it waits.

    Attributes:
        poll: How often an open stream looks for new events.
        ping: How long a quiet stream waits before it sends a `ping` event.
        reply_timeout: How long a turn is watched before it is reported as unanswered.
    """

    poll: timedelta = timedelta(milliseconds=250)
    ping: timedelta = timedelta(seconds=15)
    reply_timeout: timedelta = timedelta(hours=2)


class ChatError(Exception):
    """A chat request that cannot be served, as an RFC 9457 problem.

    Attributes:
        problem: The problem body to answer with.
    """

    def __init__(self, code: HTTPStatus, title: str, detail: str) -> None:
        """Describe the problem.

        Args:
            code: The HTTP status to answer with.
            title: A short summary of the kind of problem.
            detail: What went wrong this time.
        """
        super().__init__(detail)
        self.problem = ChatProblem(title=title, status=code.value, detail=detail)


class NewThread(View):
    """A thread to start.

    Attributes:
        title: Its title; without one it is named after its first message.
    """

    title: str | None = None


class ThreadRename(View):
    """A thread's new title.

    Attributes:
        title: The title.
    """

    title: str


class NewMessage(View):
    """A message to send to the root SME.

    Attributes:
        text: What to say.
    """

    text: str


class TurnAccepted(View):
    """The turn a message started.

    Attributes:
        turn_id: The turn, named by every event it streams.
    """

    turn_id: str


class StopResult(View):
    """What a stop request reached.

    Attributes:
        turn_id: The turn asked to stop, or None when the thread had none running.
    """

    turn_id: str | None


def _called(before: ToolRecord | None, *, name: str, summary: str) -> ToolRecord:
    """Record a tool call's name and input.

    Args:
        before: The call's record so far, if any.
        name: The tool.
        summary: Its input, shortened.

    Returns:
        The new record.
    """
    if before is None:
        return ToolRecord(name=name, input_summary=summary)
    return before.model_copy(update={"name": name, "input_summary": summary})


def _decided(
    before: ToolRecord | None, *, name: str, decision: Decision, reason: str | None
) -> ToolRecord:
    """Record the policy's decision on a tool call.

    Args:
        before: The call's record so far, if any.
        name: The tool.
        decision: The policy's answer.
        reason: Why, for a denial or a pre-approval.

    Returns:
        The new record.
    """
    if before is None:
        return ToolRecord(name=name, input_summary="", decision=decision, reason=reason)
    return before.model_copy(update={"decision": decision, "reason": reason})


def _resulted(before: ToolRecord | None, *, summary: str, is_error: bool) -> ToolRecord:
    """Record a tool call's result.

    Args:
        before: The call's record so far, if any.
        summary: The result, shortened.
        is_error: Whether the tool reported an error.

    Returns:
        The new record.
    """
    base = before or ToolRecord(name="", input_summary="")
    return base.model_copy(update={"result_summary": summary, "is_error": is_error})


class _Relay:
    """Turns one chat turn's streamed events into chat events and history."""

    def __init__(self, store: SqliteChatStore, turn: ChatTurn) -> None:
        """Bind the relay to a turn.

        Args:
            store: The chat store.
            turn: The turn, whose `stream_seq` marks what was already relayed.
        """
        self._store = store
        self._turn = turn
        self._after = turn.stream_seq

    async def __call__(self, item: StreamedEvent) -> None:
        """Relay one streamed event, skipping any already relayed.

        Args:
            item: The streamed event.
        """
        if item.seq <= self._after:
            return
        event = await self._record(item.event)
        if event is not None:
            await self._store.append_event(self._turn.thread_id, event)
        await self._store.relayed(self._turn.turn_id, item.seq)
        self._after = item.seq

    async def _audit_decision(self, event: TurnEvent, reason: str | None) -> None:
        """Record a policy decision shown in the chat, attributed to the local operator.

        Args:
            event: The decision.
            reason: Why the policy decided, if it said.
        """
        detail = f"{event.tool}: {reason}" if reason else event.tool
        audit = SqliteAuditSink(self._store.path.parent)
        try:
            await audit.record(
                AuditEvent(
                    agent_id=AgentId(self._turn.agent_id),
                    tool=DECISION_TOOL,
                    outcome=AuditOutcome.DONE if event.allowed else AuditOutcome.DENIED,
                    at=_now(),
                    target=OPERATOR.name,
                    detail=detail,
                    cause=(self._turn.turn_id,),
                )
            )
        finally:
            audit.close()

    async def _record(self, event: TurnEvent) -> ChatEvent | None:
        """Update the history for one turn event and build its chat event.

        Args:
            event: The turn event.

        Returns:
            The chat event, or None for an empty text piece.
        """
        turn_id = self._turn.turn_id
        call_id = event.tool_use_id
        key = ToolKey(thread_id=self._turn.thread_id, turn_id=turn_id, call_id=call_id)
        match event.kind:
            case TurnEventKind.TEXT:
                return MessageDelta(turn_id=turn_id, text=event.text) if event.text else None
            case TurnEventKind.TOOL_CALL:
                summary = clip(event.text, INPUT_LENGTH)
                if call_id:
                    await self._store.record_tool(
                        key, lambda before: _called(before, name=event.tool, summary=summary)
                    )
                return ToolCall(
                    turn_id=turn_id, call_id=call_id, name=event.tool, input_summary=summary
                )
            case TurnEventKind.TOOL_DECISION:
                decision: Decision = "allowed" if event.allowed else "denied"
                reason = event.text or None
                if call_id:
                    await self._store.record_tool(
                        key,
                        lambda before: _decided(
                            before, name=event.tool, decision=decision, reason=reason
                        ),
                    )
                await self._audit_decision(event, reason)
                return ToolDecisionEvent(
                    turn_id=turn_id, call_id=call_id, decision=decision, reason=reason
                )
            case TurnEventKind.TOOL_RESULT:
                summary = clip(event.text, RESULT_LENGTH)
                if call_id:
                    await self._store.record_tool(
                        key,
                        lambda before: _resulted(before, summary=summary, is_error=event.is_error),
                    )
                return ToolResult(
                    turn_id=turn_id,
                    call_id=call_id,
                    result_summary=summary,
                    is_error=event.is_error,
                )
            case TurnEventKind.DELEGATION_STARTED | TurnEventKind.DELEGATION_COMPLETED:
                return None


class ChatService:
    """Chat threads with the root SME, the turns they start and the events those stream."""

    def __init__(
        self,
        service: LocalConfigService,
        *,
        channel: OperatorChannel | None = None,
        timing: ChatTiming | None = None,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        """Bind the chat to a local install.

        Args:
            service: The install's config service, read on each call for the data directory.
            channel: Sends asks and reads replies; one over `service` if omitted.
            timing: How often to poll and how long to wait; the defaults if omitted.
            clock: Returns the current time.
        """
        self._service = service
        self._channel = channel or OperatorChannel(service, clock=clock)
        self._timing = timing or ChatTiming()
        self._clock = clock
        self._lock = asyncio.Lock()
        self._store: SqliteChatStore | None = None
        self._watchers: dict[str, asyncio.Task[None]] = {}

    def _open(self) -> SqliteChatStore:
        """Open the chat store of the configured data directory, reusing an open one.

        Returns:
            The store.
        """
        data_dir = self._service.load().data_dir
        if self._store is None or self._store.path.parent != data_dir:
            self._store = SqliteChatStore(data_dir, clock=self._clock)
        return self._store

    async def aclose(self) -> None:
        """Stop watching turns and close the store; running turns are picked up on reopen."""
        watchers = list(self._watchers.values())
        for task in watchers:
            task.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)
        if self._store is not None:
            self._store.close()
            self._store = None

    async def drain(self) -> None:
        """Wait until every turn being watched has ended."""
        while self._watchers:
            await asyncio.gather(*self._watchers.values(), return_exceptions=True)

    @staticmethod
    async def _thread(store: SqliteChatStore, thread_id: str) -> ChatThread:
        """Read a thread or refuse.

        Args:
            store: The chat store.
            thread_id: The thread.

        Returns:
            The thread.

        Raises:
            ChatError: 404 if there is no such thread.
        """
        thread = await store.thread(thread_id)
        if thread is None:
            raise ChatError(HTTPStatus.NOT_FOUND, "Thread not found", f"no chat thread {thread_id}")
        return thread

    def _watch(self, store: SqliteChatStore, turn: ChatTurn) -> None:
        """Start watching a running turn unless it is already watched.

        Args:
            store: The chat store.
            turn: The turn.
        """
        task = self._watchers.get(turn.turn_id)
        if task is not None and not task.done():
            return
        task = asyncio.create_task(self._follow_turn(store, turn))
        self._watchers[turn.turn_id] = task
        task.add_done_callback(lambda _: self._watchers.pop(turn.turn_id, None))

    async def _rewatch(self, store: SqliteChatStore, thread_id: str) -> ChatTurn | None:
        """Watch a thread's running turn again after a restart.

        Args:
            store: The chat store.
            thread_id: The thread.

        Returns:
            The running turn, or None.
        """
        turn = await store.running_turn(thread_id)
        if turn is not None:
            self._watch(store, turn)
        return turn

    async def _follow_turn(self, store: SqliteChatStore, turn: ChatTurn) -> None:
        """Relay a turn's events until it replies, then record how it ended.

        Args:
            store: The chat store.
            turn: The turn.
        """
        sent = AskSent(
            agent_id=turn.agent_id,
            event_id=turn.turn_id,
            thread_id=turn.thread_id,
            operator=OPERATOR.name,
            message=turn.message,
            asked_at=turn.asked_at,
        )
        try:
            reply = await self._channel.reply(
                sent, on_event=_Relay(store, turn), wait=self._timing.reply_timeout
            )
        except AskRefusedError as error:
            problem = ChatProblem(title="Turn blocked", status=423, detail=str(error))
            await self._fail(store, turn, problem)
        except ReplyTimeoutError as error:
            problem = ChatProblem(title="No reply", status=504, detail=str(error))
            await self._fail(store, turn, problem)
        except Exception as error:
            LOG.exception("watching chat turn %s failed", turn.turn_id)
            detail = f"the chat stopped watching the turn: {error}"
            problem = ChatProblem(title="Turn lost", status=500, detail=detail)
            await self._fail(store, turn, problem)
        else:
            await self._finish(store, turn, reply)

    async def _finish(self, store: SqliteChatStore, turn: ChatTurn, reply: Reply) -> None:
        """Record a turn's reply.

        Args:
            store: The chat store.
            turn: The turn.
            reply: The root's reply, or the failure recorded in its place.
        """
        if not reply.ok:
            stopped = reply.text == STOPPED_REPLY
            problem = ChatProblem(
                title="Turn stopped" if stopped else "Turn failed",
                status=STOPPED_STATUS if stopped else 500,
                detail=reply.text or "the turn ended without a reply",
            )
            await self._fail(store, turn, problem)
            return
        message = ChatMessage(
            id=uuid.uuid4().hex,
            role="assistant",
            text=reply.text,
            created_at=reply.at,
            turn_id=turn.turn_id,
        )
        await store.add_message(turn.thread_id, message)
        await store.end_turn(turn.turn_id, TurnState.COMPLETED)
        await store.append_event(turn.thread_id, TurnCompleted(turn_id=turn.turn_id))

    async def _fail(self, store: SqliteChatStore, turn: ChatTurn, problem: ChatProblem) -> None:
        """Record a turn that ended without a reply.

        Args:
            store: The chat store.
            turn: The turn.
            problem: Why it ended.
        """
        message = ChatMessage(
            id=uuid.uuid4().hex,
            role="system",
            text=problem.detail,
            created_at=self._clock(),
            turn_id=turn.turn_id,
        )
        await store.add_message(turn.thread_id, message)
        await store.end_turn(turn.turn_id, TurnState.FAILED)
        await store.append_event(turn.thread_id, TurnFailed(turn_id=turn.turn_id, problem=problem))

    @staticmethod
    async def _root(data_dir: Path) -> AgentId:
        """Find the root SME every chat message goes to.

        Args:
            data_dir: The data directory.

        Returns:
            The workspace SME that is not retired, first by agent ID.

        Raises:
            ChatError: 503 when the registry has no workspace SME.
        """
        registry = SqliteRegistryStore(data_dir)
        try:
            smes = await registry.list_smes()
        finally:
            registry.close()
        roots = sorted(
            sme.agent_id
            for sme in smes
            if sme.tracker.kind is TrackerScopeKind.WORKSPACE
            and sme.status is not SmeStatus.RETIRED
        )
        if not roots:
            raise ChatError(HTTPStatus.SERVICE_UNAVAILABLE, "No root SME", NO_ROOT)
        return roots[0]

    async def _send(self, root: AgentId, thread_id: str, text: str) -> AskSent:
        """Send a message to the root as the local operator.

        Args:
            root: The root SME.
            thread_id: The thread.
            text: The message.

        Returns:
            The ask sent.

        Raises:
            ChatError: 422 for an empty or overlong message, 503 when `omnissiah up` is not
                running, and 423 when a pause, the kill switch or a budget blocks the turn.
        """
        try:
            return await self._channel.send(root, text, thread_id=thread_id, operator=OPERATOR)
        except ValueError as error:
            raise ChatError(
                HTTPStatus.UNPROCESSABLE_ENTITY, "Message refused", str(error)
            ) from None
        except AskRefusedError as error:
            if str(error) == NOT_RUNNING:
                raise ChatError(
                    HTTPStatus.SERVICE_UNAVAILABLE, "Runtime not running", str(error)
                ) from None
            raise ChatError(HTTPStatus.LOCKED, "Turn blocked", str(error)) from None

    async def threads(self) -> ThreadList:
        """List every thread.

        Returns:
            The threads, most recently updated first.
        """
        return ThreadList(threads=await self._open().threads())

    async def create_thread(self, title: str | None) -> ChatThread:
        """Start a thread.

        Args:
            title: Its title; without one it is named after its first message.

        Returns:
            The thread.
        """
        return await self._open().create_thread(title)

    async def rename(self, thread_id: str, title: str) -> ChatThread:
        """Retitle a thread.

        Args:
            thread_id: The thread.
            title: Its new title.

        Returns:
            The thread.

        Raises:
            ChatError: 404 if there is no such thread.
        """
        store = self._open()
        await self._thread(store, thread_id)
        renamed = await store.rename(thread_id, title)
        if renamed is None:
            raise ChatError(HTTPStatus.NOT_FOUND, "Thread not found", f"no chat thread {thread_id}")
        return renamed

    async def messages(self, thread_id: str) -> MessageList:
        """Read a thread's history, watching its running turn again after a restart.

        Args:
            thread_id: The thread.

        Returns:
            The messages, oldest first.
        """
        store = self._open()
        await self._thread(store, thread_id)
        await self._rewatch(store, thread_id)
        return MessageList(messages=await store.messages(thread_id))

    async def post(self, thread_id: str, text: str) -> TurnAccepted:
        """Send a message to the root SME and start watching the turn it starts.

        Args:
            thread_id: The thread.
            text: What to say.

        Returns:
            The turn.

        Raises:
            ChatError: 404 for an unknown thread, 409 while a turn runs on it, 422 for an
                invalid message, 423 when a pause or the kill switch blocks the turn, and
                503 when there is no root SME or `omnissiah up` is not running.
        """
        store = self._open()
        await self._thread(store, thread_id)
        async with self._lock:
            running = await self._rewatch(store, thread_id)
            if running is not None:
                detail = (
                    f"turn {running.turn_id} is still running on this thread. "
                    "Wait for its reply or stop it first."
                )
                raise ChatError(HTTPStatus.CONFLICT, "Turn already running", detail)
            root = await self._root(store.path.parent)
            sent = await self._send(root, thread_id, text)
            turn = ChatTurn(
                turn_id=sent.event_id,
                thread_id=thread_id,
                agent_id=sent.agent_id,
                message=sent.message,
                asked_at=sent.asked_at,
                state=TurnState.RUNNING,
                stream_seq=0,
            )
            await store.start_turn(turn)
            message = ChatMessage(
                id=uuid.uuid4().hex,
                role="user",
                text=sent.message,
                created_at=sent.asked_at,
                turn_id=turn.turn_id,
            )
            await store.add_message(thread_id, message)
            await store.append_event(thread_id, TurnStarted(turn_id=turn.turn_id))
            self._watch(store, turn)
        return TurnAccepted(turn_id=turn.turn_id)

    async def stop(self, thread_id: str) -> StopResult:
        """Interrupt the thread's running turn and record the stop in the audit trail.

        Args:
            thread_id: The thread.

        Returns:
            The turn asked to stop, if one was running.

        Raises:
            ChatError: 404 for an unknown thread, and 503 when `omnissiah up` is not running.
        """
        store = self._open()
        await self._thread(store, thread_id)
        turn = await self._rewatch(store, thread_id)
        if turn is None:
            return StopResult(turn_id=None)
        agent_id = AgentId(turn.agent_id)
        try:
            await self._channel.interrupt(agent_id)
        except AskRefusedError as error:
            raise ChatError(
                HTTPStatus.SERVICE_UNAVAILABLE, "Runtime not running", str(error)
            ) from None
        audit = SqliteAuditSink(store.path.parent)
        try:
            await audit.record(
                AuditEvent(
                    agent_id=agent_id,
                    tool=STOP_TOOL,
                    outcome=AuditOutcome.DONE,
                    at=self._clock(),
                    target=OPERATOR.name,
                    detail=f"stopped chat turn {turn.turn_id}",
                    cause=(turn.turn_id,),
                )
            )
        finally:
            audit.close()
        return StopResult(turn_id=turn.turn_id)

    async def resume_point(self, thread_id: str, last_event_id: str | None) -> int:
        """Find where a thread's event stream starts.

        Args:
            thread_id: The thread.
            last_event_id: The last event ID the client saw, if it is reconnecting.

        Returns:
            The sequence number to stream after: the client's last event, else the newest
            event, so a fresh stream carries only new events.

        Raises:
            ChatError: 404 for an unknown thread, 422 for an event ID that is not a number.
        """
        store = self._open()
        await self._thread(store, thread_id)
        await self._rewatch(store, thread_id)
        if last_event_id is not None and last_event_id.strip():
            try:
                return max(int(last_event_id), 0)
            except ValueError:
                detail = f"the last event ID {last_event_id!r} is not a number"
                raise ChatError(
                    HTTPStatus.UNPROCESSABLE_ENTITY, "Invalid event ID", detail
                ) from None
        return await store.last_seq()

    async def follow(
        self, thread_id: str, after: int, *, follow: bool
    ) -> AsyncGenerator[StoredEvent | None]:
        """Yield a thread's logged events past a point, then new ones as they arrive.

        Args:
            thread_id: The thread.
            after: The sequence number to start after.
            follow: Whether to keep waiting for new events once the log is read.

        Yields:
            Each event, oldest first, or None after `ping` of quiet.
        """
        store = self._open()
        loop = asyncio.get_running_loop()
        quiet_since = loop.time()
        while True:
            batch = await store.events(thread_id, after=after)
            for item in batch:
                yield item
                after = item.seq
            if batch:
                quiet_since = loop.time()
                continue
            if not follow:
                return
            if loop.time() - quiet_since >= self._timing.ping.total_seconds():
                yield None
                quiet_since = loop.time()
            await asyncio.sleep(self._timing.poll.total_seconds())
