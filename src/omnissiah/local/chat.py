"""The chat the local UI holds with the root SME: threads, turns, stops and the event log.

A person talks only to the root SME, the workspace hub, which delegates to the others.
`ChatService` sends each message through `OperatorChannel`, the path every ask takes, and
watches the turn in the background: each streamed text piece, tool call, policy decision
and tool result becomes a chat event in the thread's log, and tool calls also enter the
thread's history. A delegation becomes a `delegation.started` and a `delegation.completed`
event and a history entry, and while it runs the delegated SME's own turn is tailed from
the turn stream, so its text and tool activity reach the thread under the delegation's ID.
`follow` replays that log from any point, so a client that reconnects with `Last-Event-ID`
misses nothing. A turn is relayed by one process at a time, the one holding its watch lease
in the chat store, so the UI server and `omnissiah chat` can serve the same threads.

A message posted while a turn runs on its thread is queued, not refused: it waits in the
chat store, in the order posted, and when the running turn ends the watcher sends the oldest
one as the thread's next turn, so each gets a turn and a reply of its own. A queued message
can be cancelled until it is sent.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Final, Literal, cast

from omnissiah.core.ask import OPERATOR, STOPPED_REPLY, TurnEvent, TurnEventKind
from omnissiah.core.delegation import DelegationOutcome
from omnissiah.core.manifest import TrackerScopeKind
from omnissiah.core.models import AgentId, AuditEvent, AuditOutcome
from omnissiah.core.registry import SmeStatus
from omnissiah.local.ask import (
    MAX_MESSAGE_LENGTH,
    NOT_RUNNING,
    AskRefusedError,
    AskSent,
    OperatorChannel,
    Reply,
    ReplyTimeoutError,
)
from omnissiah.local.audit_store import SqliteAuditSink
from omnissiah.local.chat_chain import ChainState, chain_state
from omnissiah.local.chat_store import (
    ChatEvent,
    ChatMessage,
    ChatProblem,
    ChatThread,
    ChatTurn,
    Decision,
    DelegationCompleted,
    DelegationRecord,
    DelegationStarted,
    MessageDelta,
    MessageList,
    QueuedMessage,
    SmeKind,
    SmeRef,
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
from omnissiah.local.delegation_store import SqliteDelegationStore
from omnissiah.local.journal_store import JournalReader
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.turn_stream import SqliteTurnStream, StreamedEvent

LOG: Final = logging.getLogger(__name__)
STOP_TOOL: Final = "operator.stop"
DECISION_TOOL: Final = "operator.tool_decision"
INPUT_LENGTH: Final = 500
RESULT_LENGTH: Final = 2_000
TASK_LENGTH: Final = 2_000
SME_KINDS: Final[dict[str, SmeKind]] = {
    "root": "root",
    "team": "team",
    "initiative": "initiative",
    "project": "project",
}
STOPPED_STATUS: Final = 499
NO_ROOT: Final = (
    "The manifest configures no workspace scope, so there is no root SME to talk to. "
    "Add one and let `omnissiah up` sync it, then try again."
)
RECORDED_REFUSALS: Final = frozenset(
    {HTTPStatus.LOCKED.value, HTTPStatus.SERVICE_UNAVAILABLE.value}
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
        lease: How long a watch lease lasts unless renewed; it is renewed three times as
            often, and a process that stops watching without releasing it holds it this long.
    """

    poll: timedelta = timedelta(milliseconds=250)
    ping: timedelta = timedelta(seconds=15)
    reply_timeout: timedelta = timedelta(hours=2)
    lease: timedelta = timedelta(seconds=30)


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
    """What a posted message became: a turn started at once, or a message queued behind one.

    Attributes:
        state: `delivered` when the message started its turn at once, `queued` when it
            waits behind the thread's running turn.
        turn_id: The turn it started, named by every event it streams; None while queued.
        queued_id: The queued message, which `message.delivered` and a cancel name; None
            when it was delivered at once.
    """

    state: Literal["delivered", "queued"]
    turn_id: str | None
    queued_id: str | None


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


def _shorten(text: str, length: int) -> str:
    """Cut text to a length, keeping its line breaks.

    Args:
        text: The text.
        length: The most characters to keep.

    Returns:
        The text, ending in an ellipsis if it was cut.
    """
    stripped = text.strip()
    return stripped if len(stripped) <= length else stripped[: length - 1] + "…"


def _body(text: str) -> dict[str, object]:
    """Read a delegation event's JSON body.

    Args:
        text: The event's text.

    Returns:
        The body, or an empty one if the text is not a JSON object.
    """
    try:
        loaded: object = json.loads(text)
    except ValueError:
        return {}
    return cast("dict[str, object]", loaded) if isinstance(loaded, dict) else {}


def _text(body: dict[str, object], name: str) -> str:
    """Read one text field of a delegation event's body.

    Args:
        body: The body.
        name: The field.

    Returns:
        The field, or an empty string if it is missing or not text.
    """
    value = body.get(name)
    return value if isinstance(value, str) else ""


def _sme(body: dict[str, object]) -> SmeRef:
    """Name the SME a delegation event went to.

    Args:
        body: The event's body.

    Returns:
        The SME, an unknown kind read as an area.
    """
    target = _text(body, "target")
    kind = SME_KINDS.get(_text(body, "kind"), "area")
    return SmeRef(id=target, name=_text(body, "name") or target, kind=kind)


def _answered(
    before: DelegationRecord | None, started: DelegationRecord, *, summary: str, is_error: bool
) -> DelegationRecord:
    """Record how a delegation ended.

    Args:
        before: The delegation's record so far, if any.
        started: The record to start from when there is none.
        summary: The answer, shortened.
        is_error: Whether it ended without an answer.

    Returns:
        The new record.
    """
    base = before or started
    status = None if base.status is None else "answered"
    return base.model_copy(
        update={"result_summary": summary, "is_error": is_error, "status": status}
    )


@dataclass(frozen=True, slots=True)
class _Delegated:
    """The delegated SME's turn a relay carries.

    Attributes:
        agent_id: The delegated SME.
        delegation_id: The delegation, which its events are tagged with.
    """

    agent_id: str
    delegation_id: str


@dataclass(slots=True)
class _Source:
    """A delegated SME's turn being tailed into the thread.

    Attributes:
        agent_id: The delegated SME.
        ask_id: The delegated ask, whose turn's events are tailed.
        relay: Relays its events under the delegation's ID.
        lock: Held while its events are read and relayed.
        closed: Whether the delegation completed, so nothing more is relayed.
    """

    agent_id: str
    ask_id: str
    relay: "_Relay"
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False


class _Followers:
    """Tails the turns of the SMEs a chat turn delegated to, while each delegation runs."""

    def __init__(self, store: SqliteChatStore, turn: ChatTurn, stream: SqliteTurnStream) -> None:
        """Bind the followers to a chat turn.

        Args:
            store: The chat store.
            turn: The chat turn.
            stream: The turn stream the delegated turns are read from.
        """
        self._store = store
        self._turn = turn
        self._stream = stream
        self._sources: dict[str, _Source] = {}

    def start(self, agent_id: str, ask_id: str, delegation_id: str) -> None:
        """Begin tailing a delegated turn.

        Args:
            agent_id: The delegated SME.
            ask_id: The delegated ask.
            delegation_id: The delegation, which its events are relayed under.
        """
        if delegation_id in self._sources:
            return
        relay = _Relay(self._store, self._turn, self, _Delegated(agent_id, delegation_id))
        self._sources[delegation_id] = _Source(agent_id=agent_id, ask_id=ask_id, relay=relay)

    async def _drain(self, source: _Source, *, close: bool = False) -> None:
        """Relay every event a delegated turn streamed that is not relayed yet.

        Args:
            source: The delegated turn.
            close: Whether to stop tailing it afterwards.
        """
        async with source.lock:
            if source.closed:
                return
            while True:
                batch = await self._stream.events_for(
                    AgentId(source.agent_id), source.ask_id, after=source.relay.after
                )
                for item in batch:
                    await source.relay(item)
                if not batch:
                    break
            source.closed = close

    async def finish(self, delegation_id: str) -> None:
        """Relay the rest of a delegated turn and stop tailing it.

        Args:
            delegation_id: The delegation that completed.
        """
        source = self._sources.pop(delegation_id, None)
        if source is not None:
            await self._drain(source, close=True)

    async def pump(self) -> None:
        """Relay what every running delegated turn streamed since the last pump."""
        for source in list(self._sources.values()):
            await self._drain(source)

    async def run(self, poll: timedelta) -> None:
        """Pump until cancelled.

        Args:
            poll: How long to wait between pumps.
        """
        while True:
            try:
                await self.pump()
            except Exception:
                LOG.exception("tailing delegated turns of chat turn %s failed", self._turn.turn_id)
            await asyncio.sleep(poll.total_seconds())


class _Relay:
    """Turns one turn's streamed events into chat events and history.

    The root's relay records how far it got on the chat turn, so a restarted chat resumes
    there; a delegated SME's relay tags each event with its delegation's ID instead.
    """

    def __init__(
        self,
        store: SqliteChatStore,
        turn: ChatTurn,
        followers: _Followers | None = None,
        delegated: _Delegated | None = None,
    ) -> None:
        """Bind the relay to a turn.

        Args:
            store: The chat store.
            turn: The chat turn, whose `stream_seq` marks what the root already relayed.
            followers: Tails the turns of the SMEs this turn delegates to, if any.
            delegated: The delegated SME's turn this relays, or None for the root's.
        """
        self._store = store
        self._turn = turn
        self._followers = followers
        self._agent_id = turn.agent_id if delegated is None else delegated.agent_id
        self._delegation_id = None if delegated is None else delegated.delegation_id
        self._after = turn.stream_seq if delegated is None else 0
        self._refused: dict[str, str] = {}

    @property
    def after(self) -> int:
        """The last turn-stream sequence number relayed."""
        return self._after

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
        if self._delegation_id is None:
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
                    agent_id=AgentId(self._agent_id),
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

    def _key(self, call_id: str) -> ToolKey:
        """Name a tool call or delegation made in this relay's turn.

        Args:
            call_id: The call's or delegation's ID.

        Returns:
            The key, inside this relay's delegation.
        """
        return ToolKey(
            thread_id=self._turn.thread_id,
            turn_id=self._turn.turn_id,
            call_id=call_id,
            delegation_id=self._delegation_id,
        )

    async def _started(self, event: TurnEvent) -> DelegationStarted:
        """Record a delegation that started and begin tailing the delegated turn.

        Args:
            event: The `delegation.started` event.

        Returns:
            The chat event.
        """
        body = _body(event.text)
        sme = _sme(body)
        ask_id = _text(body, "ask_id")
        delegation_id = ask_id or uuid.uuid4().hex
        if not ask_id:
            self._refused[sme.id] = delegation_id
        record = DelegationRecord(
            delegation_id=delegation_id,
            parent_delegation_id=self._delegation_id,
            sme=sme,
            task=_shorten(_text(body, "request"), TASK_LENGTH),
            status="open" if ask_id else None,
        )
        await self._store.record_delegation(self._key(delegation_id), lambda _: record)
        if ask_id and self._followers is not None:
            self._followers.start(sme.id, ask_id, delegation_id)
        return DelegationStarted(
            turn_id=self._turn.turn_id,
            delegation_id=delegation_id,
            parent_delegation_id=self._delegation_id,
            sme=sme,
            task=record.task,
        )

    async def _completed(self, event: TurnEvent) -> DelegationCompleted | None:
        """Relay the rest of a delegated turn, then record how the delegation ended.

        A delegation sent without waiting for its reply stays open, and its delegated
        turn is still tailed while this turn runs; its reply is recorded when it arrives.

        Args:
            event: The `delegation.completed` event.

        Returns:
            The chat event, or None for a delegation that is still open.
        """
        body = _body(event.text)
        sme = _sme(body)
        ask_id = _text(body, "ask_id")
        outcome = _text(body, "outcome")
        if ask_id and outcome == DelegationOutcome.SENT.value:
            return None
        delegation_id = ask_id or self._refused.pop(sme.id, "") or uuid.uuid4().hex
        if ask_id and self._followers is not None:
            await self._followers.finish(delegation_id)
        summary = _shorten(_text(body, "answer"), RESULT_LENGTH)
        is_error = outcome != DelegationOutcome.ANSWERED.value
        started = DelegationRecord(
            delegation_id=delegation_id,
            parent_delegation_id=self._delegation_id,
            sme=sme,
            task="",
        )
        await self._store.record_delegation(
            self._key(delegation_id),
            lambda before: _answered(before, started, summary=summary, is_error=is_error),
        )
        return DelegationCompleted(
            turn_id=self._turn.turn_id,
            delegation_id=delegation_id,
            result_summary=summary,
            is_error=is_error,
        )

    async def _record(self, event: TurnEvent) -> ChatEvent | None:
        """Update the history for one turn event and build its chat event.

        Args:
            event: The turn event.

        Returns:
            The chat event, or None for an empty text piece.
        """
        turn_id = self._turn.turn_id
        inside = self._delegation_id
        call_id = event.tool_use_id
        key = self._key(call_id)
        match event.kind:
            case TurnEventKind.TEXT:
                text = event.text
                delta = MessageDelta(turn_id=turn_id, delegation_id=inside, text=text)
                return delta if text else None
            case TurnEventKind.TOOL_CALL:
                summary = clip(event.text, INPUT_LENGTH)
                if call_id:
                    await self._store.record_tool(
                        key, lambda before: _called(before, name=event.tool, summary=summary)
                    )
                return ToolCall(
                    turn_id=turn_id,
                    delegation_id=inside,
                    call_id=call_id,
                    name=event.tool,
                    input_summary=summary,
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
                    turn_id=turn_id,
                    delegation_id=inside,
                    call_id=call_id,
                    decision=decision,
                    reason=reason,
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
                    delegation_id=inside,
                    call_id=call_id,
                    result_summary=summary,
                    is_error=event.is_error,
                )
            case TurnEventKind.DELEGATION_STARTED:
                return await self._started(event)
            case TurnEventKind.DELEGATION_COMPLETED:
                return await self._completed(event)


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
        self._delegations: SqliteDelegationStore | None = None
        self._watchers: dict[str, asyncio.Task[None]] = {}
        self._owner = uuid.uuid4().hex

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
        """Stop watching turns, release their leases and close the store.

        Running turns are picked up again by the next chat that watches them.
        """
        watched = list(self._watchers.items())
        for _, task in watched:
            task.cancel()
        await asyncio.gather(*(task for _, task in watched), return_exceptions=True)
        if self._store is not None:
            for turn_id, _ in watched:
                await self._store.release_watch(turn_id, self._owner)
            self._store.close()
            self._store = None
        if self._delegations is not None:
            self._delegations.close()
            self._delegations = None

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

    def _watching(self, turn_id: str) -> bool:
        """Say whether this chat is relaying a turn now.

        Args:
            turn_id: The turn.

        Returns:
            True while a watcher of the turn runs here.
        """
        task = self._watchers.get(turn_id)
        return task is not None and not task.done()

    async def _claim(self, store: SqliteChatStore, turn_id: str) -> bool:
        """Take or renew the lease to relay a turn.

        Args:
            store: The chat store.
            turn_id: The turn.

        Returns:
            Whether this chat holds the lease.
        """
        now = self._clock()
        return await store.claim_watch(
            turn_id, self._owner, now=now, until=now + self._timing.lease
        )

    async def _hold(self, store: SqliteChatStore, turn_id: str) -> None:
        """Renew the lease to relay a turn until cancelled.

        Args:
            store: The chat store.
            turn_id: The turn.
        """
        while True:
            await asyncio.sleep(self._timing.lease.total_seconds() / 3)
            try:
                await self._claim(store, turn_id)
            except Exception:
                LOG.exception("renewing the watch lease of chat turn %s failed", turn_id)

    async def _watch(self, store: SqliteChatStore, turn: ChatTurn) -> None:
        """Start watching a running turn unless it is watched here or by another process.

        Args:
            store: The chat store.
            turn: The turn.
        """
        if self._watching(turn.turn_id) or not await self._claim(store, turn.turn_id):
            return
        task = asyncio.create_task(self._follow_turn(store, turn))
        self._watchers[turn.turn_id] = task
        task.add_done_callback(lambda _: self._watchers.pop(turn.turn_id, None))

    async def _rewatch(
        self, store: SqliteChatStore, thread_id: str, *, dispatch: bool = True
    ) -> ChatTurn | None:
        """Watch a thread's running turn again after a restart, or start its next queued one.

        Args:
            store: The chat store.
            thread_id: The thread.
            dispatch: Whether to send the oldest queued message when no turn runs, which
                picks up a queue whose watcher stopped before it could.

        Returns:
            The running turn, or None.
        """
        turn = await store.running_turn(thread_id)
        if turn is None:
            return await self._dispatch(store, thread_id) if dispatch else None
        await self._watch(store, turn)
        return turn

    @staticmethod
    async def _begin(store: SqliteChatStore, thread_id: str, sent: AskSent) -> ChatTurn:
        """Record the turn a message sent to the root starts, and the message.

        Args:
            store: The chat store.
            thread_id: The thread.
            sent: The ask sent.

        Returns:
            The running turn.
        """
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
        return turn

    async def _dispatch(self, store: SqliteChatStore, thread_id: str) -> ChatTurn | None:
        """Send the thread's oldest queued message as its next turn, if no turn runs on it.

        A message the root refuses is recorded as a failed turn, with a `message.delivered`
        and a `turn.failed` event, and the next one is tried. A message whose sending fails
        any other way before it is sent goes back to its place in line.

        Args:
            store: The chat store.
            thread_id: The thread.

        Returns:
            The turn started, or None when a turn already runs or nothing is queued.
        """
        while (queued := await store.take_queued(thread_id)) is not None:
            root: AgentId | None = None
            try:
                root = await self._root(store.path.parent)
                sent = await self._send(root, thread_id, queued.text)
            except ChatError as error:
                refused = await self._refused(store, thread_id, root, queued.text, error.problem)
                await store.deliver_queued(thread_id, queued.id, refused)
                await store.append_event(
                    thread_id, TurnFailed(turn_id=refused, problem=error.problem)
                )
                continue
            except BaseException:
                await store.requeue(queued.id)
                raise
            turn = await self._begin(store, thread_id, sent)
            await store.deliver_queued(thread_id, queued.id, turn.turn_id)
            await store.append_event(thread_id, TurnStarted(turn_id=turn.turn_id))
            await self._watch(store, turn)
            return turn
        return None

    async def _dispatch_next(self, store: SqliteChatStore, thread_id: str) -> None:
        """Start a thread's next queued message after its turn ended, logging any failure.

        Args:
            store: The chat store.
            thread_id: The thread.
        """
        try:
            await self._dispatch(store, thread_id)
        except Exception:
            LOG.exception("sending the next queued message of chat thread %s failed", thread_id)

    async def _deliver_if_queue_idle(self, store: SqliteChatStore, thread_id: str) -> None:
        """Send a just-queued message at once if no turn is left to send it.

        The running turn may have ended, and found the queue empty, between being read and
        the message being queued; a turn that still runs leaves the message queued.

        Args:
            store: The chat store.
            thread_id: The thread.
        """
        await self._dispatch_next(store, thread_id)

    async def _await_reply(
        self, store: SqliteChatStore, turn: ChatTurn, followers: _Followers
    ) -> Reply | ChatProblem:
        """Relay a turn's events, and those of the turns it delegates to, until it replies.

        Args:
            store: The chat store.
            turn: The turn.
            followers: Tails the turns it delegates to.

        Returns:
            The reply, or the problem that ended the turn without one.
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
            return await self._channel.reply(
                sent, on_event=_Relay(store, turn, followers), wait=self._timing.reply_timeout
            )
        except AskRefusedError as error:
            return ChatProblem(title="Turn blocked", status=423, detail=str(error))
        except ReplyTimeoutError as error:
            return ChatProblem(title="No reply", status=504, detail=str(error))
        except Exception as error:
            LOG.exception("watching chat turn %s failed", turn.turn_id)
            detail = f"the chat stopped watching the turn: {error}"
            return ChatProblem(title="Turn lost", status=500, detail=detail)

    async def _follow_turn(self, store: SqliteChatStore, turn: ChatTurn) -> None:
        """Relay a turn's events until it replies, record how it ended, then release it.

        Once the turn has ended, the thread's oldest queued message is sent as its next
        turn, which this chat then watches in turn.

        Args:
            store: The chat store.
            turn: The turn, whose watch lease this chat holds.
        """
        hold = asyncio.create_task(self._hold(store, turn.turn_id))
        try:
            stream = SqliteTurnStream(store.path.parent, clock=self._clock)
            followers = _Followers(store, turn, stream)
            pump = asyncio.create_task(followers.run(self._timing.poll))
            try:
                ended = await self._await_reply(store, turn, followers)
            finally:
                pump.cancel()
                await asyncio.gather(pump, return_exceptions=True)
                stream.close()
            if isinstance(ended, ChatProblem):
                await self._fail(store, turn, ended)
            else:
                await self._finish(store, turn, ended)
        finally:
            hold.cancel()
            await asyncio.gather(hold, return_exceptions=True)
            await store.release_watch(turn.turn_id, self._owner)
        await self._dispatch_next(store, turn.thread_id)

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
            agent_id=turn.agent_id,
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
            agent_id=turn.agent_id,
        )
        await store.add_message(turn.thread_id, message)
        await store.end_turn(turn.turn_id, TurnState.FAILED)
        await store.append_event(turn.thread_id, TurnFailed(turn_id=turn.turn_id, problem=problem))

    async def _refused(
        self,
        store: SqliteChatStore,
        thread_id: str,
        root: AgentId | None,
        text: str,
        problem: ChatProblem,
    ) -> str:
        """Record a message refused before any turn ran, so the thread shows why.

        The message and a system message carrying the refusal join the thread's history
        under a turn recorded as failed, so reloading the thread shows the question and
        why it went unanswered.

        Args:
            store: The chat store.
            thread_id: The thread.
            root: The root SME the message was for, or None if there is none.
            text: The message.
            problem: Why it was refused.

        Returns:
            The failed turn's ID.
        """
        now = self._clock()
        turn = ChatTurn(
            turn_id=uuid.uuid4().hex,
            thread_id=thread_id,
            agent_id=root or "",
            message=text.strip(),
            asked_at=now,
            state=TurnState.FAILED,
            stream_seq=0,
        )
        await store.start_turn(turn)
        asked = ChatMessage(
            id=uuid.uuid4().hex,
            role="user",
            text=turn.message,
            created_at=now,
            turn_id=turn.turn_id,
        )
        await store.add_message(thread_id, asked)
        refusal = ChatMessage(
            id=uuid.uuid4().hex,
            role="system",
            text=f"{problem.title}: {problem.detail}",
            created_at=now,
            turn_id=turn.turn_id,
        )
        await store.add_message(thread_id, refusal)
        return turn.turn_id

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

    async def thread(self, thread_id: str) -> ChatThread:
        """Read one thread.

        Args:
            thread_id: The thread.

        Returns:
            The thread.

        Raises:
            ChatError: 404 if there is no such thread.
        """
        return await self._thread(self._open(), thread_id)

    async def running(self, thread_id: str) -> str | None:
        """Name a thread's running turn.

        Args:
            thread_id: The thread.

        Returns:
            The running turn's ID, or None when the thread has none.

        Raises:
            ChatError: 404 if there is no such thread.
        """
        store = self._open()
        await self._thread(store, thread_id)
        turn = await store.running_turn(thread_id)
        return None if turn is None else turn.turn_id

    async def chain(self, thread_id: str) -> ChainState:
        """Read what is still under way in the delegation chain a thread started.

        Args:
            thread_id: The thread.

        Returns:
            The delegations still open at any depth, and the replies still waiting on the
            turn of the SME they went back to.

        Raises:
            ChatError: 404 if there is no such thread.
        """
        store = self._open()
        await self._thread(store, thread_id)
        data_dir = store.path.parent
        if self._delegations is None or self._delegations.path.parent != data_dir:
            if self._delegations is not None:
                self._delegations.close()
            self._delegations = SqliteDelegationStore(data_dir)
        return await chain_state(store, self._delegations, JournalReader(data_dir), thread_id)

    async def catch_up(self, thread_id: str) -> None:
        """Relay what a thread's running turn streamed so far and record its reply if it has one.

        Unlike `messages`, this does not keep watching: it relays once and lets the lease
        go, so a short-lived caller leaves the turn for the next watcher. A turn another
        process is relaying is left to it.

        Args:
            thread_id: The thread.

        Raises:
            ChatError: 404 if there is no such thread.
        """
        store = self._open()
        await self._thread(store, thread_id)
        turn = await store.running_turn(thread_id)
        if turn is None or self._watching(turn.turn_id):
            return
        if not await self._claim(store, turn.turn_id):
            return
        try:
            agent_id = AgentId(turn.agent_id)
            reply = await self._channel.find_reply(agent_id, turn.turn_id)
            stream = SqliteTurnStream(store.path.parent, clock=self._clock)
            try:
                followers = _Followers(store, turn, stream)
                relay = _Relay(store, turn, followers)
                while batch := await stream.events_for(agent_id, turn.turn_id, after=relay.after):
                    for item in batch:
                        await relay(item)
                await followers.pump()
            finally:
                stream.close()
            if reply is not None:
                await self._finish(store, turn, reply)
        finally:
            await store.release_watch(turn.turn_id, self._owner)

    async def messages(self, thread_id: str) -> MessageList:
        """Read a thread's history and queue, watching its running turn again after a restart.

        Args:
            thread_id: The thread.

        Returns:
            The messages, oldest first, and the messages still queued.
        """
        store = self._open()
        await self._thread(store, thread_id)
        await self._rewatch(store, thread_id)
        return MessageList(
            messages=await store.messages(thread_id), queued=await store.queued(thread_id)
        )

    async def queued(self, thread_id: str) -> tuple[QueuedMessage, ...]:
        """Read the messages still waiting behind a thread's running turn.

        Args:
            thread_id: The thread.

        Returns:
            The queued messages, in the order they will run.

        Raises:
            ChatError: 404 if there is no such thread.
        """
        store = self._open()
        await self._thread(store, thread_id)
        return await store.queued(thread_id)

    @staticmethod
    def _check(text: str) -> str:
        """Check a message the way sending it would, before it is queued.

        Args:
            text: The message.

        Returns:
            The message, stripped.

        Raises:
            ChatError: 422 for an empty or overlong message.
        """
        stripped = text.strip()
        detail = ""
        if not stripped:
            detail = "the message is empty"
        elif len(stripped) > MAX_MESSAGE_LENGTH:
            detail = f"the message is longer than {MAX_MESSAGE_LENGTH} characters"
        if detail:
            raise ChatError(HTTPStatus.UNPROCESSABLE_ENTITY, "Message refused", detail)
        return stripped

    async def post(self, thread_id: str, text: str) -> TurnAccepted:
        """Send a message to the root SME, or queue it while a turn runs on the thread.

        A message posted to an idle thread starts its turn at once, which this chat then
        watches. One posted while a turn runs, or while earlier messages still wait, is
        queued behind them with a `message.queued` event, and is sent as a turn of its
        own once those ended.

        Args:
            thread_id: The thread.
            text: What to say.

        Returns:
            The turn it started, or the queued message.

        Raises:
            ChatError: 404 for an unknown thread, 422 for an invalid message, 423 when a
                pause or the kill switch blocks the turn, and 503 when there is no root SME
                or `omnissiah up` is not running. A 423 or 503 refusal is also recorded in
                the thread as a failed turn. A queued message is refused only for 404 or
                422; a later refusal is recorded in the thread when it is sent.
        """
        store = self._open()
        await self._thread(store, thread_id)
        async with self._lock:
            running = await self._rewatch(store, thread_id)
            if running is not None or await store.queued(thread_id):
                queued = await store.queue_message(thread_id, self._check(text))
                await self._deliver_if_queue_idle(store, thread_id)
                return TurnAccepted(state="queued", turn_id=None, queued_id=queued.id)
            root: AgentId | None = None
            try:
                root = await self._root(store.path.parent)
                sent = await self._send(root, thread_id, text)
            except ChatError as error:
                if error.problem.status in RECORDED_REFUSALS:
                    await self._refused(store, thread_id, root, text, error.problem)
                raise
            turn = await self._begin(store, thread_id, sent)
            await store.append_event(thread_id, TurnStarted(turn_id=turn.turn_id))
            await self._watch(store, turn)
        return TurnAccepted(state="delivered", turn_id=turn.turn_id, queued_id=None)

    async def cancel(self, thread_id: str, queued_id: str) -> QueuedMessage:
        """Cancel a queued message before it is sent, logging a `message.cancelled` event.

        Args:
            thread_id: The thread.
            queued_id: The queued message.

        Returns:
            The message, now cancelled.

        Raises:
            ChatError: 404 for an unknown thread or queued message, and 409 once the
                message is being sent, was delivered or was already cancelled.
        """
        store = self._open()
        await self._thread(store, thread_id)
        found = await store.cancel_queued(thread_id, queued_id)
        if found is None:
            detail = f"no queued message {queued_id} on chat thread {thread_id}"
            raise ChatError(HTTPStatus.NOT_FOUND, "Queued message not found", detail)
        message, cancelled = found
        if not cancelled:
            detail = f"queued message {queued_id} is already {message.state}"
            raise ChatError(HTTPStatus.CONFLICT, "Message no longer queued", detail)
        return message

    async def stop(self, thread_id: str) -> StopResult:
        """Interrupt the thread's running turn and record the stop in the audit trail.

        Messages queued behind the turn stay queued, and the oldest runs once it stopped.

        Args:
            thread_id: The thread.

        Returns:
            The turn asked to stop, if one was running.

        Raises:
            ChatError: 404 for an unknown thread, and 503 when `omnissiah up` is not running.
        """
        store = self._open()
        await self._thread(store, thread_id)
        turn = await self._rewatch(store, thread_id, dispatch=False)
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

        While it waits it takes over relaying the thread's running turn whenever no other
        process holds the turn's watch lease.

        Yields:
            Each event, oldest first, or None after `ping` of quiet.
        """
        store = self._open()
        loop = asyncio.get_running_loop()
        quiet_since = loop.time()
        checked = loop.time()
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
            if loop.time() - checked >= self._timing.lease.total_seconds() / 3:
                await self._rewatch(store, thread_id)
                checked = loop.time()
            if loop.time() - quiet_since >= self._timing.ping.total_seconds():
                yield None
                quiet_since = loop.time()
            await asyncio.sleep(self._timing.poll.total_seconds())
