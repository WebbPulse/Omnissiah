"""Ask an SME something and read its reply, through the runtime path every wake takes.

`OperatorChannel.ask` is the one entry point `omnissiah ask`, the MCP `ask` tool and any
streaming API call: it takes the SME, a thread ID, the text and the operator. Sending
refuses up front when the SME could not take the turn: it is unknown, retired or paused,
the kill switch is engaged, a daily budget it charges has no room for a turn, or
`omnissiah up` is not running. Otherwise the ask is recorded in the audit trail and the turn
stream and queued as a wake, which the running supervisor claims, funds and runs in the
SME's own session with its own tool profile. While the turn runs, its text, tool calls,
policy decisions and tool results reach the caller's `on_event` from the turn stream, and
`interrupt` stops it. `OperatorReplyRuntime` records the reply in the audit trail, where
`reply` and `conversation` read it back.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Literal, cast

from omnissiah.core.ask import (
    ASK_TOOL,
    CONVERSATION_TOOLS,
    OPERATOR,
    REPLY_TOOL,
    ask_event,
    asked_record,
)
from omnissiah.core.models import DEFAULT_MAX_BUDGET_USD, AuditOutcome, Wake
from omnissiah.core.registry import SmeStatus
from omnissiah.local import control
from omnissiah.local.audit_store import AuditEntry, AuditReader, SqliteAuditSink
from omnissiah.local.config_service import View
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.reload import read_reload_state
from omnissiah.local.turn_stream import SqliteTurnStream

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from omnissiah.core.models import Actor, AgentId
    from omnissiah.core.registry import Sme
    from omnissiah.local.config_service import BudgetsView, LocalConfigService
    from omnissiah.local.turn_stream import AskThread, StreamedEvent

DEFAULT_REPLY_TIMEOUT: Final = timedelta(minutes=15)
POLL_INTERVAL: Final = timedelta(seconds=1)
DEFAULT_CONVERSATION_LENGTH: Final = 100
MAX_MESSAGE_LENGTH: Final = 20_000
NOT_RUNNING: Final = (
    "`omnissiah up` is not running, so no SME can take the turn. Start it, then ask again."
)
MAX_THREAD_ID_LENGTH: Final = 200

type EventHandler = Callable[[StreamedEvent], Awaitable[None]]


class AskRefusedError(RuntimeError):
    """The SME cannot take a turn now, so the ask was not sent or will not be answered."""


class ReplyTimeoutError(TimeoutError):
    """No reply arrived in time; the ask stays queued or its turn is still running."""

    def __init__(self, agent_id: str, timeout: timedelta) -> None:
        """Say how long was waited and where the reply will appear.

        Args:
            agent_id: The SME asked.
            timeout: How long was waited.
        """
        seconds = int(timeout.total_seconds())
        super().__init__(
            f"{agent_id} has not replied within {seconds}s. The turn is still queued or "
            f"running; its reply will appear in the local UI's chat for {agent_id} and "
            f"in `omnissiah logs --audit`."
        )
        self.agent_id = agent_id


class AskSent(View):
    """An ask queued for an SME.

    Attributes:
        agent_id: The SME asked.
        event_id: The ask's event ID, which its reply names in its cause.
        thread_id: The conversation thread it belongs to.
        operator: The name of who asked.
        message: What the operator wrote.
        asked_at: When it was asked.
    """

    agent_id: str
    event_id: str
    thread_id: str
    operator: str
    message: str
    asked_at: datetime


class Reply(View):
    """An SME's reply to an ask.

    Attributes:
        agent_id: The SME that replied.
        event_id: The ask it answers.
        ok: Whether the turn completed, so `text` is the model's final message rather
            than why the turn ended without one.
        text: The reply, redacted.
        at: When the turn ended.
    """

    agent_id: str
    event_id: str
    ok: bool
    text: str
    at: datetime


class ConversationMessage(View):
    """One message between the operator and an SME.

    Attributes:
        seq: Its place in the audit trail.
        role: `operator` for an ask, `sme` for a reply.
        text: The message, redacted.
        ok: False for a reply whose turn ended without completing.
        at: When it was asked or answered.
        event_ids: The ask's event ID, or every event the replying turn handled.
        thread_id: The thread of the ask, or of the first ask a reply answers, if known.
        operator: Who asked, or who the reply answers.
    """

    seq: int
    role: Literal["operator", "sme"]
    text: str
    ok: bool
    at: datetime
    event_ids: tuple[str, ...]
    thread_id: str | None = None
    operator: str = ""


class Conversation(View):
    """The operator's recent messages with one SME, oldest first.

    Attributes:
        agent_id: The SME.
        messages: The asks and replies, oldest first.
        waiting: The event IDs of asks with no reply yet.
    """

    agent_id: str
    messages: tuple[ConversationMessage, ...]
    waiting: tuple[str, ...]


def _now() -> datetime:
    """Read the current time.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


def _message(entry: AuditEntry, threads: dict[str, AskThread]) -> ConversationMessage:
    """Turn a stored ask or reply into a conversation message.

    Args:
        entry: An audit entry under `ASK_TOOL` or `REPLY_TOOL`.
        threads: Each ask's thread, by its event ID.

    Returns:
        The message.
    """
    thread = next((threads[cause] for cause in entry.cause if cause in threads), None)
    return ConversationMessage(
        seq=entry.seq,
        role="operator" if entry.tool == ASK_TOOL else "sme",
        text=entry.detail,
        ok=entry.outcome is AuditOutcome.DONE,
        at=entry.at,
        event_ids=entry.cause,
        thread_id=None if thread is None else thread.thread_id,
        operator=entry.target,
    )


def _thread_id(thread_id: str | None) -> str:
    """Check a thread ID, or start a new thread.

    Args:
        thread_id: The caller's thread ID, if any.

    Returns:
        The thread ID, stripped, or a new one.

    Raises:
        ValueError: If the thread ID is blank or too long.
    """
    if thread_id is None:
        return uuid.uuid4().hex
    value = thread_id.strip()
    if not value or len(value) > MAX_THREAD_ID_LENGTH:
        msg = f"the thread ID must be 1 to {MAX_THREAD_ID_LENGTH} characters"
        raise ValueError(msg)
    return value


def budget_refusal(sme: Sme, budgets: BudgetsView) -> str | None:
    """Say why the daily budgets have no room for an SME's next turn, if they have none.

    Args:
        sme: The SME.
        budgets: Every daily budget and today's use of it.

    Returns:
        Why a turn would be refused, or None if the global ceiling and every opted-in
        scope budget the SME charges can hold one more turn's reservation.
    """
    if budgets.at_cap or (
        budgets.remaining_usd is not None and budgets.remaining_usd < DEFAULT_MAX_BUDGET_USD
    ):
        return (
            f"the global daily budget has no room for another turn until "
            f"{budgets.resets_at.isoformat()}"
        )
    for scope in budgets.scopes:
        if not scope.enabled or scope.scope_id not in sme.scope_ids:
            continue
        if scope.at_cap or (
            scope.remaining_usd is not None and scope.remaining_usd < DEFAULT_MAX_BUDGET_USD
        ):
            return (
                f"scope {scope.scope_id}'s daily budget has no room for another turn until "
                f"{budgets.resets_at.isoformat()}"
            )
    return None


@dataclass(frozen=True, slots=True)
class AskOptions:
    """How to send an ask and wait for its reply.

    Attributes:
        thread_id: The conversation thread it belongs to; a new one if None.
        operator: Who is asking, named in the audit trail.
        on_event: Receives the turn's streamed events, oldest first, if set.
        wait: How long to wait for the reply.
    """

    thread_id: str | None = None
    operator: Actor = OPERATOR
    on_event: EventHandler | None = None
    wait: timedelta = DEFAULT_REPLY_TIMEOUT


@dataclass(frozen=True, slots=True)
class _Ready:
    """What sending needs once the checks pass.

    Attributes:
        data_dir: The data directory.
        sme: The SME asked.
    """

    data_dir: Path
    sme: Sme


class OperatorChannel:
    """Sends an operator's asks to SMEs and reads their replies."""

    def __init__(
        self,
        service: LocalConfigService,
        *,
        clock: Callable[[], datetime] = _now,
        poll_interval: timedelta = POLL_INTERVAL,
    ) -> None:
        """Bind the channel to a local install.

        Args:
            service: The install's config service.
            clock: Returns the current time.
            poll_interval: How often `reply` looks for the reply.
        """
        self._service = service
        self._clock = clock
        self._poll = poll_interval.total_seconds()

    async def _check(self, agent_id: AgentId, *, sending: bool) -> _Ready:
        """Refuse if the SME could not take a turn now.

        Args:
            agent_id: The SME.
            sending: Whether a new ask is about to be sent, which also checks budgets.

        Returns:
            The data directory and the SME.

        Raises:
            UnknownSmeError: If the registry has no such SME.
            AskRefusedError: If the SME is retired or paused, the kill switch is engaged,
                a budget is full, or `omnissiah up` is not running.
        """
        config = self._service.load()
        store = SqliteRegistryStore(config.data_dir)
        try:
            try:
                sme = await store.get(agent_id)
            except KeyError:
                raise control.UnknownSmeError(agent_id) from None
            killed = await store.kill_switch()
        finally:
            store.close()
        waiting = "" if sending else " The ask stays queued and runs once it can."
        if sme.status is SmeStatus.RETIRED:
            msg = f"{agent_id} is retired and takes no turns."
            raise AskRefusedError(msg)
        if sme.status is SmeStatus.PAUSED:
            msg = f"{agent_id} is paused. Run `omnissiah resume {agent_id}` first.{waiting}"
            raise AskRefusedError(msg)
        if killed is not None:
            msg = f"{control.kill_switch_line(killed, self._clock())}{waiting}"
            raise AskRefusedError(msg)
        if read_reload_state(config.data_dir) is None:
            raise AskRefusedError(NOT_RUNNING + waiting)
        if sending:
            refusal = budget_refusal(sme, await self._service.budgets())
            if refusal is not None:
                msg = f"{agent_id} cannot take a turn: {refusal}."
                raise AskRefusedError(msg)
        return _Ready(config.data_dir, sme)

    async def send(
        self,
        agent_id: AgentId,
        message: str,
        *,
        thread_id: str | None = None,
        operator: Actor = OPERATOR,
    ) -> AskSent:
        """Record an ask and queue it as a wake for the SME, claimable at once.

        Args:
            agent_id: The SME to ask.
            message: What to ask.
            thread_id: The conversation thread it belongs to; a new one if omitted.
            operator: Who is asking, named in the audit trail.

        Returns:
            The ask queued.

        Raises:
            ValueError: If the message is empty or too long, or the thread ID is invalid.
            UnknownSmeError: If the registry has no such SME.
            AskRefusedError: If the SME cannot take a turn now.
        """
        text = message.strip()
        if not text:
            msg = "the message is empty"
            raise ValueError(msg)
        if len(text) > MAX_MESSAGE_LENGTH:
            msg = f"the message is longer than {MAX_MESSAGE_LENGTH} characters"
            raise ValueError(msg)
        thread = _thread_id(thread_id)
        ready = await self._check(agent_id, sending=True)
        now = self._clock()
        event = ask_event(agent_id, now, text, operator)
        stream = SqliteTurnStream(ready.data_dir, clock=self._clock)
        try:
            await stream.record_ask(agent_id, event.event_id, thread, operator, now)
        finally:
            stream.close()
        audit = SqliteAuditSink(ready.data_dir)
        try:
            await audit.record(asked_record(event))
        finally:
            audit.close()
        queue = SqliteLockQueue(ready.data_dir)
        try:
            await queue.enqueue(Wake(agent_id=agent_id, events=(event,)), not_before=now)
        finally:
            queue.close()
        return AskSent(
            agent_id=agent_id,
            event_id=event.event_id,
            thread_id=thread,
            operator=operator.name,
            message=text,
            asked_at=event.occurred_at,
        )

    async def find_reply(self, agent_id: AgentId, event_id: str) -> Reply | None:
        """Look up the reply to one ask.

        Args:
            agent_id: The SME asked.
            event_id: The ask's event ID.

        Returns:
            The reply, or None if there is none yet.
        """
        reader = AuditReader(self._service.load().data_dir)
        entries = await reader.by_tool(agent_id, (REPLY_TOOL,))
        for entry in reversed(entries):
            if event_id in entry.cause:
                return Reply(
                    agent_id=agent_id,
                    event_id=event_id,
                    ok=entry.outcome is AuditOutcome.DONE,
                    text=entry.detail,
                    at=entry.at,
                )
        return None

    async def _relay(
        self, stream: SqliteTurnStream, sent: AskSent, after: int, on_event: EventHandler
    ) -> int:
        """Hand the caller every streamed event of an ask's turn past a point.

        Args:
            stream: The turn stream.
            sent: The ask.
            after: The last sequence number already handed over.
            on_event: Receives each event, oldest first.

        Returns:
            The last sequence number handed over.
        """
        agent_id = cast("AgentId", sent.agent_id)
        while True:
            batch = await stream.events_for(agent_id, sent.event_id, after=after)
            for item in batch:
                await on_event(item)
                after = item.seq
            if not batch:
                return after

    async def reply(
        self,
        sent: AskSent,
        *,
        on_event: EventHandler | None = None,
        wait: timedelta = DEFAULT_REPLY_TIMEOUT,
    ) -> Reply:
        """Wait for the reply to an ask, streaming its turn's events meanwhile.

        Args:
            sent: The ask.
            on_event: Receives each text delta, tool call, policy decision and tool result
                of the turn, oldest first, as they are streamed.
            wait: How long to wait.

        Returns:
            The reply.

        Raises:
            AskRefusedError: If the SME is paused or retired, the kill switch is engaged,
                or `omnissiah up` stops while waiting.
            ReplyTimeoutError: If no reply arrives in time.
        """
        agent_id = cast("AgentId", sent.agent_id)
        deadline = asyncio.get_running_loop().time() + wait.total_seconds()
        stream = (
            None
            if on_event is None
            else SqliteTurnStream(self._service.load().data_dir, clock=self._clock)
        )
        after = 0
        try:
            while True:
                if stream is not None and on_event is not None:
                    after = await self._relay(stream, sent, after, on_event)
                found = await self.find_reply(agent_id, sent.event_id)
                if found is not None:
                    if stream is not None and on_event is not None:
                        await self._relay(stream, sent, after, on_event)
                    return found
                await self._check(agent_id, sending=False)
                if asyncio.get_running_loop().time() >= deadline:
                    raise ReplyTimeoutError(agent_id, wait)
                await asyncio.sleep(self._poll)
        finally:
            if stream is not None:
                stream.close()

    async def ask(
        self, agent_id: AgentId, message: str, options: AskOptions | None = None
    ) -> Reply:
        """Ask an SME something through the normal runtime and wait for its reply.

        Args:
            agent_id: The SME to ask.
            message: What to ask.
            options: The thread, the operator, the event handler and how long to wait.

        Returns:
            The reply.

        Raises:
            ValueError: If the message is empty or too long, or the thread ID is invalid.
            UnknownSmeError: If the registry has no such SME.
            AskRefusedError: If the SME cannot take the turn.
            ReplyTimeoutError: If no reply arrives in time.
        """
        chosen = options or AskOptions()
        sent = await self.send(
            agent_id, message, thread_id=chosen.thread_id, operator=chosen.operator
        )
        return await self.reply(sent, on_event=chosen.on_event, wait=chosen.wait)

    async def interrupt(self, agent_id: AgentId) -> None:
        """Ask `omnissiah up` to stop the SME's running turn; its ask is answered as stopped.

        Args:
            agent_id: The SME.

        Raises:
            UnknownSmeError: If the registry has no such SME.
            AskRefusedError: If `omnissiah up` is not running.
        """
        config = self._service.load()
        await self._known(config.data_dir, agent_id)
        if read_reload_state(config.data_dir) is None:
            raise AskRefusedError(NOT_RUNNING)
        stream = SqliteTurnStream(config.data_dir, clock=self._clock)
        try:
            await stream.request_interrupt(agent_id)
        finally:
            stream.close()

    @staticmethod
    async def _known(data_dir: Path, agent_id: AgentId) -> None:
        """Refuse an SME the registry does not know.

        Args:
            data_dir: The data directory.
            agent_id: The SME.

        Raises:
            UnknownSmeError: If the registry has no such SME.
        """
        store = SqliteRegistryStore(data_dir)
        try:
            try:
                await store.get(agent_id)
            except KeyError:
                raise control.UnknownSmeError(agent_id) from None
        finally:
            store.close()

    async def conversation(
        self,
        agent_id: AgentId,
        *,
        thread_id: str | None = None,
        limit: int = DEFAULT_CONVERSATION_LENGTH,
    ) -> Conversation:
        """Read the operator's recent asks to an SME and its replies.

        Args:
            agent_id: The SME.
            thread_id: Keep only this thread's messages, if given.
            limit: The most messages to read, the newest ones.

        Returns:
            The messages, oldest first, and the asks still waiting for a reply.

        Raises:
            UnknownSmeError: If the registry has no such SME.
        """
        config = self._service.load()
        await self._known(config.data_dir, agent_id)
        stream = SqliteTurnStream(config.data_dir, clock=self._clock)
        try:
            threads = await stream.threads(agent_id)
        finally:
            stream.close()
        entries = await AuditReader(config.data_dir).by_tool(
            agent_id, CONVERSATION_TOOLS, limit=limit
        )
        messages = tuple(_message(entry, threads) for entry in entries)
        if thread_id is not None:
            messages = tuple(item for item in messages if item.thread_id == thread_id)
        answered = {
            event_id for item in messages if item.role == "sme" for event_id in item.event_ids
        }
        waiting = tuple(
            item.event_ids[0]
            for item in messages
            if item.role == "operator" and item.event_ids and item.event_ids[0] not in answered
        )
        return Conversation(agent_id=agent_id, messages=messages, waiting=waiting)
