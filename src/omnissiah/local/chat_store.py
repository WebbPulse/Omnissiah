"""The local UI's chat threads with the root SME, kept in `<data_dir>/chat.sqlite3`.

A thread is one conversation a person has with the workspace hub. Its history is the
messages shown in the UI: what the person wrote, the hub's replies, each tool call with
the policy's decision and its result, and delegations to other SMEs. Every event a turn
streams is also appended to the thread's event log, whose sequence numbers are the
Server-Sent Events IDs a reconnecting client resumes after. A turn row records each ask
the chat sent, so a restarted UI server can pick up watching a turn still running. A
follow-up row ties a re-wake an SME asked for to the chat asks its turn answered, so what
the re-woken turn finds is posted back into their threads. A watch row is the lease one
process holds while it relays a running turn, so the UI server and `omnissiah chat` never
relay the same turn twice. A queued row is a message posted while a turn ran on its thread;
it waits, in the order posted, until the running turn ends and it is sent as the next turn.
"""

import asyncio
import json
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import Field, TypeAdapter

from omnissiah.local.config_service import View
from omnissiah.local.sqlite_open import open_database, open_reader

DATABASE_NAME: Final = "chat.sqlite3"
EVENT_RETENTION: Final = timedelta(days=7)
DEFAULT_TITLE: Final = "New chat"
MAX_TITLE_LENGTH: Final = 200
PREVIEW_LENGTH: Final = 160
MAX_READ: Final = 1_000
UNIX_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND: Final = timedelta(microseconds=1)

SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS threads (
    thread_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    auto_title INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    preview TEXT
) STRICT;
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    thread_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    call_id TEXT,
    body TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS messages_thread ON messages (thread_id, seq);
CREATE UNIQUE INDEX IF NOT EXISTS messages_call ON messages (turn_id, call_id);
CREATE TABLE IF NOT EXISTS turns (
    turn_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    message TEXT NOT NULL,
    asked_at INTEGER NOT NULL,
    state TEXT NOT NULL,
    stream_seq INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX IF NOT EXISTS turns_thread ON turns (thread_id, state);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    name TEXT NOT NULL,
    data TEXT NOT NULL,
    at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS events_thread ON events (thread_id, seq);
CREATE TABLE IF NOT EXISTS follow_ups (
    event_id TEXT PRIMARY KEY,
    origins TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS watches (
    turn_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    expires_at INTEGER NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS queued (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    queued_id TEXT NOT NULL UNIQUE,
    thread_id TEXT NOT NULL,
    message TEXT NOT NULL,
    queued_at INTEGER NOT NULL,
    state TEXT NOT NULL,
    turn_id TEXT
) STRICT;
CREATE INDEX IF NOT EXISTS queued_thread ON queued (thread_id, state, seq);
"""


def _micros(moment: datetime) -> int:
    """Turn an aware datetime into whole microseconds since the Unix epoch.

    Args:
        moment: The instant.

    Returns:
        The microseconds.
    """
    return (moment - UNIX_EPOCH) // MICROSECOND


def _moment(micros: int) -> datetime:
    """Turn microseconds since the Unix epoch back into an aware datetime.

    Args:
        micros: The microseconds.

    Returns:
        The instant, in UTC.
    """
    return UNIX_EPOCH + micros * MICROSECOND


def _now() -> datetime:
    """Read the current time.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


def clip(text: str, length: int) -> str:
    """Shorten text to a length on one line, marking the cut.

    Args:
        text: The text.
        length: The most characters to keep.

    Returns:
        The text, or its first characters and an ellipsis.
    """
    flat = " ".join(text.split())
    return flat if len(flat) <= length else flat[: length - 1] + "…"


type SmeKind = Literal["root", "team", "initiative", "project", "area"]
type Decision = Literal["allowed", "denied"]
type ChatRole = Literal["user", "assistant", "tool", "system", "delegation"]
type DelegationStatus = Literal["open", "answered"]
type QueueState = Literal["queued", "sending", "delivered", "cancelled"]
PENDING: Final = ("queued", "sending")


class TurnState(StrEnum):
    """Where a chat turn stands.

    Attributes:
        RUNNING: Sent and not yet answered.
        COMPLETED: The root replied.
        FAILED: The turn ended without a reply, was stopped or could not be watched.
    """

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class SmeRef(View):
    """The SME a delegation went to.

    Attributes:
        id: Its agent ID.
        name: Its display name.
        kind: Where it sits in the SME tree.
    """

    id: str
    name: str
    kind: SmeKind


class TurnUsage(View):
    """Token counts for one turn, where known.

    Attributes:
        input_tokens: Input tokens.
        output_tokens: Output tokens.
        cache_read_input_tokens: Input tokens read from the prompt cache.
        cache_creation_input_tokens: Input tokens written to the prompt cache.
    """

    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None


class ChatProblem(View):
    """An RFC 9457 problem detail, as chat routes and failed turns report it.

    Attributes:
        type: A URI naming the kind of problem.
        title: A short summary of the kind of problem.
        status: The HTTP status it maps to.
        detail: What went wrong this time, for a person to read.
        problems: Every specific problem found, one line each; may be empty.
    """

    type: str = "about:blank"
    title: str
    status: int
    detail: str
    problems: tuple[str, ...] = ()


class ChatThread(View):
    """One conversation with the root SME.

    Attributes:
        id: The thread ID, also the ask path's thread ID.
        title: Its title.
        created_at: When it was started.
        updated_at: When its last message was added or it was renamed.
        last_message_preview: The start of its newest message, or None while empty.
    """

    id: str
    title: str
    created_at: datetime
    updated_at: datetime
    last_message_preview: str | None


class ThreadList(View):
    """Every chat thread, newest first.

    Attributes:
        threads: The threads.
    """

    threads: tuple[ChatThread, ...]


class ToolRecord(View):
    """A tool call as the history records it.

    Attributes:
        name: The tool.
        input_summary: Its input, shortened.
        decision: The policy's answer, or None while it has not decided.
        reason: Why it decided, for a denial or a pre-approval.
        result_summary: The result, shortened, or None before it arrives.
        is_error: Whether the tool reported an error.
    """

    name: str
    input_summary: str
    decision: Decision | None = None
    reason: str | None = None
    result_summary: str | None = None
    is_error: bool = False


class DelegationRecord(View):
    """A delegation to another SME as the history records it.

    Attributes:
        delegation_id: The delegation.
        parent_delegation_id: The delegation it was made from, or None for the root's own.
        sme: Who it went to.
        task: What was asked of it.
        result_summary: What it answered, shortened, or None while it runs.
        is_error: Whether it ended in an error.
        status: `open` while its reply is still to come, `answered` once it arrived, or
            None for a delegation that was refused before it was sent.
    """

    delegation_id: str
    parent_delegation_id: str | None = None
    sme: SmeRef
    task: str
    result_summary: str | None = None
    is_error: bool = False
    status: DelegationStatus | None = None


class ChatMessage(View):
    """One item of a thread's history.

    Attributes:
        id: The message ID.
        role: Who wrote it.
        text: What it says; empty for a tool call or delegation.
        tool: The tool call, for a `tool` message.
        delegation: The delegation, for a `delegation` message.
        delegation_id: The delegation it happened inside, or None for the root's own.
        created_at: When it was added.
        turn_id: The turn it belongs to.
        agent_id: The SME whose turn wrote it, on a reply or a turn's failure; None for
            the person's own messages and for messages recorded before it was kept.
        usage: The turn's token counts, on a final assistant message, where known.
        cost_usd: The turn's cost, on a final assistant message, where known.
    """

    id: str
    role: ChatRole
    text: str = ""
    tool: ToolRecord | None = None
    delegation: DelegationRecord | None = None
    delegation_id: str | None = None
    created_at: datetime
    turn_id: str
    agent_id: str | None = None
    usage: TurnUsage | None = None
    cost_usd: float | None = None


class QueuedMessage(View):
    """A message posted while a turn ran on its thread, sent as a later turn of its own.

    Attributes:
        id: The queued message's ID, which a cancel and `message.delivered` name.
        text: What it says.
        queued_at: When it was posted.
        state: `queued` while it waits, `sending` while it is being sent, `delivered` once
            it started its turn, and `cancelled` once cancelled before that.
        turn_id: The turn it started, once delivered.
    """

    id: str
    text: str
    queued_at: datetime
    state: QueueState
    turn_id: str | None = None


class MessageList(View):
    """A thread's history, oldest first.

    Attributes:
        messages: The messages.
        queued: The messages waiting behind the running turn, in the order they will run.
    """

    messages: tuple[ChatMessage, ...]
    queued: tuple[QueuedMessage, ...] = ()


class TurnStarted(View):
    """A turn was sent to the root.

    Attributes:
        type: The event name.
        turn_id: The turn.
    """

    type: Literal["turn.started"] = "turn.started"
    turn_id: str


class MessageDelta(View):
    """A piece of a reply's text, in the order written.

    Attributes:
        type: The event name.
        turn_id: The turn.
        delegation_id: The delegation that wrote it, or None for the root.
        text: The piece.
    """

    type: Literal["message.delta"] = "message.delta"
    turn_id: str
    delegation_id: str | None = None
    text: str


class ToolCall(View):
    """The model called a tool.

    Attributes:
        type: The event name.
        turn_id: The turn.
        delegation_id: The delegation that called it, or None for the root.
        call_id: The call.
        name: The tool.
        input_summary: Its input, shortened.
    """

    type: Literal["tool.call"] = "tool.call"
    turn_id: str
    delegation_id: str | None = None
    call_id: str
    name: str
    input_summary: str


class ToolDecisionEvent(View):
    """The policy allowed or denied a tool call.

    Attributes:
        type: The event name.
        turn_id: The turn.
        delegation_id: The delegation whose call it was, or None for the root.
        call_id: The call.
        decision: The policy's answer.
        reason: Why, for a denial or a pre-approval.
    """

    type: Literal["tool.decision"] = "tool.decision"
    turn_id: str
    delegation_id: str | None = None
    call_id: str
    decision: Decision
    reason: str | None = None


class ToolResult(View):
    """A tool call's result reached the model.

    Attributes:
        type: The event name.
        turn_id: The turn.
        delegation_id: The delegation whose call it was, or None for the root.
        call_id: The call.
        result_summary: The result, shortened.
        is_error: Whether the tool reported an error.
    """

    type: Literal["tool.result"] = "tool.result"
    turn_id: str
    delegation_id: str | None = None
    call_id: str
    result_summary: str
    is_error: bool = False


class DelegationStarted(View):
    """An SME handed part of the turn to another SME.

    Attributes:
        type: The event name.
        turn_id: The turn.
        delegation_id: The delegation.
        parent_delegation_id: The delegation it was made from, or None for the root's own.
        sme: Who it went to.
        task: What was asked of it.
    """

    type: Literal["delegation.started"] = "delegation.started"
    turn_id: str
    delegation_id: str
    parent_delegation_id: str | None = None
    sme: SmeRef
    task: str


class DelegationCompleted(View):
    """A delegated SME answered.

    Attributes:
        type: The event name.
        turn_id: The turn.
        delegation_id: The delegation.
        result_summary: What it answered, shortened.
        is_error: Whether it ended in an error.
    """

    type: Literal["delegation.completed"] = "delegation.completed"
    turn_id: str
    delegation_id: str
    result_summary: str
    is_error: bool = False


class TurnCompleted(View):
    """The root replied.

    Attributes:
        type: The event name.
        turn_id: The turn.
        usage: Its token counts, where known.
        cost_usd: Its cost, where known.
    """

    type: Literal["turn.completed"] = "turn.completed"
    turn_id: str
    usage: TurnUsage | None = None
    cost_usd: float | None = None


class TurnFailed(View):
    """The turn ended without a reply.

    Attributes:
        type: The event name.
        turn_id: The turn.
        problem: Why.
    """

    type: Literal["turn.failed"] = "turn.failed"
    turn_id: str
    problem: ChatProblem


class MessageQueued(View):
    """A message was posted while a turn ran, and waits to run as a turn of its own.

    Attributes:
        type: The event name.
        turn_id: Always None: the message starts no turn until it is delivered.
        queued_id: The queued message.
        text: What it says.
    """

    type: Literal["message.queued"] = "message.queued"
    turn_id: None = None
    queued_id: str
    text: str


class MessageDelivered(View):
    """A queued message was sent to the root as the next turn.

    A `turn.started` event for the same turn follows, or a `turn.failed` one when the turn
    was refused.

    Attributes:
        type: The event name.
        turn_id: The turn it started.
        queued_id: The queued message.
    """

    type: Literal["message.delivered"] = "message.delivered"
    turn_id: str
    queued_id: str


class MessageCancelled(View):
    """A queued message was cancelled before it was delivered.

    Attributes:
        type: The event name.
        turn_id: Always None: the message never started a turn.
        queued_id: The queued message.
    """

    type: Literal["message.cancelled"] = "message.cancelled"
    turn_id: None = None
    queued_id: str


type ChatEvent = Annotated[
    MessageQueued
    | MessageDelivered
    | MessageCancelled
    | TurnStarted
    | MessageDelta
    | ToolCall
    | ToolDecisionEvent
    | ToolResult
    | DelegationStarted
    | DelegationCompleted
    | TurnCompleted
    | TurnFailed,
    Field(discriminator="type"),
]
CHAT_EVENT: Final[TypeAdapter[ChatEvent]] = TypeAdapter(ChatEvent)


@dataclass(frozen=True, slots=True)
class StoredEvent:
    """A chat event as stored, with its place in the log.

    Attributes:
        seq: Its Server-Sent Events ID; later events have larger numbers.
        event: The event.
    """

    seq: int
    event: ChatEvent


@dataclass(frozen=True, slots=True)
class ChatTurn:
    """An ask the chat sent to the root.

    Attributes:
        turn_id: The ask's event ID, which is also the turn's ID.
        thread_id: The thread it was sent on.
        agent_id: The root SME asked.
        message: What was asked.
        asked_at: When.
        state: Where it stands.
        stream_seq: The last turn-stream sequence number already relayed.
    """

    turn_id: str
    thread_id: str
    agent_id: str
    message: str
    asked_at: datetime
    state: TurnState
    stream_seq: int


@dataclass(frozen=True, slots=True)
class ToolKey:
    """Names one tool call within a thread.

    Attributes:
        thread_id: The thread.
        turn_id: The turn that made the call.
        call_id: The call.
        delegation_id: The delegation the call happened inside, or None for the root's own.
    """

    thread_id: str
    turn_id: str
    call_id: str
    delegation_id: str | None = None


def _thread(row: sqlite3.Row) -> ChatThread:
    """Read a thread row.

    Args:
        row: The row.

    Returns:
        The thread.
    """
    return ChatThread(
        id=row["thread_id"],
        title=row["title"],
        created_at=_moment(row["created_at"]),
        updated_at=_moment(row["updated_at"]),
        last_message_preview=row["preview"],
    )


def _queued(row: sqlite3.Row) -> QueuedMessage:
    """Read a queued row.

    Args:
        row: The row.

    Returns:
        The queued message.
    """
    return QueuedMessage(
        id=row["queued_id"],
        text=row["message"],
        queued_at=_moment(row["queued_at"]),
        state=row["state"],
        turn_id=row["turn_id"],
    )


def _event_row(thread_id: str, event: ChatEvent, at: datetime) -> tuple[str, str, str, str, int]:
    """Build the row that logs an event.

    Args:
        thread_id: The thread.
        event: The event.
        at: When it was logged.

    Returns:
        The values of an `events` row past its sequence number. An event of a queued
        message that started no turn is filed under the queued message's ID.
    """
    if isinstance(event, MessageQueued | MessageCancelled):
        owner = event.queued_id
    else:
        owner = event.turn_id
    return (thread_id, owner, event.type, event.model_dump_json(), _micros(at))


def _log_event(connection: sqlite3.Connection, values: tuple[str, str, str, str, int]) -> int:
    """Insert one event into the log.

    Args:
        connection: The connection, inside a transaction.
        values: The row, as `_event_row` builds it.

    Returns:
        The event's sequence number.
    """
    cursor = connection.execute(
        "INSERT INTO events (thread_id, turn_id, name, data, at) VALUES (?, ?, ?, ?, ?)", values
    )
    return cursor.lastrowid or 0


def _turn(row: sqlite3.Row) -> ChatTurn:
    """Read a turn row.

    Args:
        row: The row.

    Returns:
        The turn.
    """
    return ChatTurn(
        turn_id=row["turn_id"],
        thread_id=row["thread_id"],
        agent_id=row["agent_id"],
        message=row["message"],
        asked_at=_moment(row["asked_at"]),
        state=TurnState(row["state"]),
        stream_seq=row["stream_seq"],
    )


class SqliteChatStore:
    """Chat threads, their history, their event log and their turns, in SQLite."""

    def __init__(
        self,
        data_dir: Path,
        *,
        retention: timedelta = EVENT_RETENTION,
        clock: Callable[[], datetime] = _now,
        read_only: bool = False,
    ) -> None:
        """Open or create the database and drop logged events past the retention window.

        Args:
            data_dir: The local-mode data directory. It is created if it does not exist.
            retention: How long a logged event is kept for resuming streams.
            clock: Returns the current time.
            read_only: Open the database read-only instead, creating, migrating and pruning
                nothing; every write then raises `sqlite3.OperationalError`, and a database
                that does not exist yet reads as empty.
        """
        self.path = data_dir / DATABASE_NAME
        self._clock = clock
        self._lock = threading.Lock()
        if read_only:
            self._connection = open_reader(self.path, SCHEMA)
            self._connection.row_factory = sqlite3.Row
            return
        data_dir.mkdir(parents=True, exist_ok=True)
        self._connection = open_database(self.path)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(SCHEMA)
        with self._lock:
            self._connection.execute(
                "DELETE FROM events WHERE at < ?", (_micros(clock() - retention),)
            )

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._connection.close()

    def _rows(self, sql: str, values: tuple[object, ...]) -> list[sqlite3.Row]:
        """Run one read.

        Args:
            sql: The query.
            values: Its parameters.

        Returns:
            The rows.
        """
        with self._lock:
            return self._connection.execute(sql, values).fetchall()

    def _transact[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Run statements in one write transaction.

        Args:
            operation: Runs the statements on the connection.

        Returns:
            What the operation returns.
        """
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                result = operation(self._connection)
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise
            self._connection.execute("COMMIT")
            return result

    async def create_thread(self, title: str | None) -> ChatThread:
        """Start a thread.

        Args:
            title: Its title; without one it is named after its first message.

        Returns:
            The thread.
        """
        clean = None if title is None else clip(title, MAX_TITLE_LENGTH)
        now = _micros(self._clock())
        thread_id = uuid.uuid4().hex
        values = (thread_id, clean or DEFAULT_TITLE, int(not clean), now, now)
        await asyncio.to_thread(
            self._transact,
            lambda connection: connection.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, NULL)", values
            ),
        )
        return ChatThread(
            id=thread_id,
            title=clean or DEFAULT_TITLE,
            created_at=_moment(now),
            updated_at=_moment(now),
            last_message_preview=None,
        )

    async def threads(self) -> tuple[ChatThread, ...]:
        """List every thread.

        Returns:
            The threads, most recently updated first.
        """
        rows = await asyncio.to_thread(
            self._rows, "SELECT * FROM threads ORDER BY updated_at DESC, created_at DESC", ()
        )
        return tuple(_thread(row) for row in rows)

    async def thread(self, thread_id: str) -> ChatThread | None:
        """Read one thread.

        Args:
            thread_id: The thread.

        Returns:
            The thread, or None if there is no such thread.
        """
        rows = await asyncio.to_thread(
            self._rows, "SELECT * FROM threads WHERE thread_id = ?", (thread_id,)
        )
        return _thread(rows[0]) if rows else None

    async def rename(self, thread_id: str, title: str) -> ChatThread | None:
        """Retitle a thread.

        Args:
            thread_id: The thread.
            title: Its new title.

        Returns:
            The thread, or None if there is no such thread.
        """
        clean = clip(title, MAX_TITLE_LENGTH) or DEFAULT_TITLE
        values = (clean, _micros(self._clock()), thread_id)
        await asyncio.to_thread(
            self._transact,
            lambda connection: connection.execute(
                "UPDATE threads SET title = ?, auto_title = 0, updated_at = ? WHERE thread_id = ?",
                values,
            ),
        )
        return await self.thread(thread_id)

    async def messages(self, thread_id: str) -> tuple[ChatMessage, ...]:
        """Read a thread's history.

        Args:
            thread_id: The thread.

        Returns:
            The messages, oldest first.
        """
        rows = await asyncio.to_thread(
            self._rows, "SELECT body FROM messages WHERE thread_id = ? ORDER BY seq", (thread_id,)
        )
        return tuple(ChatMessage.model_validate_json(row["body"]) for row in rows)

    def _add_message(
        self,
        connection: sqlite3.Connection,
        thread_id: str,
        message: ChatMessage,
        call_id: str | None,
    ) -> None:
        """Insert a message and bump its thread.

        Args:
            connection: The connection, inside a transaction.
            thread_id: The thread.
            message: The message.
            call_id: The tool call it records, for a tool message.
        """
        connection.execute(
            "INSERT INTO messages (message_id, thread_id, turn_id, call_id, body)"
            " VALUES (?, ?, ?, ?, ?)",
            (message.id, thread_id, message.turn_id, call_id, message.model_dump_json()),
        )
        if message.role in {"user", "assistant"} and message.text:
            preview = clip(message.text, PREVIEW_LENGTH)
            connection.execute(
                "UPDATE threads SET preview = ?, updated_at = ? WHERE thread_id = ?",
                (preview, _micros(message.created_at), thread_id),
            )
            if message.role == "user":
                connection.execute(
                    "UPDATE threads SET title = ?, auto_title = 0"
                    " WHERE thread_id = ? AND auto_title = 1",
                    (clip(message.text, MAX_TITLE_LENGTH // 2), thread_id),
                )

    async def add_message(self, thread_id: str, message: ChatMessage) -> None:
        """Add a message to a thread's history.

        Args:
            thread_id: The thread.
            message: The message.
        """
        await asyncio.to_thread(
            self._transact,
            lambda connection: self._add_message(connection, thread_id, message, None),
        )

    def _upsert_tool(
        self,
        connection: sqlite3.Connection,
        key: ToolKey,
        change: Callable[[ToolRecord | None], ToolRecord],
    ) -> None:
        """Create or update the tool message of one call.

        Args:
            connection: The connection, inside a transaction.
            key: The call.
            change: Turns the call's record so far, if any, into its new record.
        """
        row = connection.execute(
            "SELECT message_id, body FROM messages WHERE turn_id = ? AND call_id = ?",
            (key.turn_id, key.call_id),
        ).fetchone()
        if row is None:
            message = ChatMessage(
                id=uuid.uuid4().hex,
                role="tool",
                tool=change(None),
                delegation_id=key.delegation_id,
                created_at=self._clock(),
                turn_id=key.turn_id,
            )
            self._add_message(connection, key.thread_id, message, key.call_id)
            return
        before = ChatMessage.model_validate_json(row["body"])
        after = before.model_copy(update={"tool": change(before.tool)})
        connection.execute(
            "UPDATE messages SET body = ? WHERE message_id = ?",
            (after.model_dump_json(), row["message_id"]),
        )

    async def record_tool(
        self, key: ToolKey, change: Callable[[ToolRecord | None], ToolRecord]
    ) -> None:
        """Create or update the tool message of one call.

        Args:
            key: The call.
            change: Turns the call's record so far, if any, into its new record.
        """
        await asyncio.to_thread(
            self._transact, lambda connection: self._upsert_tool(connection, key, change)
        )

    def _upsert_delegation(
        self,
        connection: sqlite3.Connection,
        key: ToolKey,
        change: Callable[[DelegationRecord | None], DelegationRecord],
    ) -> None:
        """Create or update the delegation message of one delegation.

        Args:
            connection: The connection, inside a transaction.
            key: The delegation, its `call_id` the delegation's ID.
            change: Turns the delegation's record so far, if any, into its new record.
        """
        call_id = f"delegation:{key.call_id}"
        row = connection.execute(
            "SELECT message_id, body FROM messages WHERE turn_id = ? AND call_id = ?",
            (key.turn_id, call_id),
        ).fetchone()
        if row is None:
            message = ChatMessage(
                id=uuid.uuid4().hex,
                role="delegation",
                delegation=change(None),
                delegation_id=key.delegation_id,
                created_at=self._clock(),
                turn_id=key.turn_id,
            )
            self._add_message(connection, key.thread_id, message, call_id)
            return
        before = ChatMessage.model_validate_json(row["body"])
        after = before.model_copy(update={"delegation": change(before.delegation)})
        connection.execute(
            "UPDATE messages SET body = ? WHERE message_id = ?",
            (after.model_dump_json(), row["message_id"]),
        )

    async def record_delegation(
        self, key: ToolKey, change: Callable[[DelegationRecord | None], DelegationRecord]
    ) -> None:
        """Create or update the delegation message of one delegation.

        Args:
            key: The delegation, its `call_id` the delegation's ID and its `delegation_id`
                the delegation it was made from.
            change: Turns the delegation's record so far, if any, into its new record.
        """
        await asyncio.to_thread(
            self._transact, lambda connection: self._upsert_delegation(connection, key, change)
        )

    async def answer_delegation(
        self, delegation_id: str, summary: str, *, is_error: bool
    ) -> tuple[str, ...]:
        """Record the reply that came back to an open delegation after its turn ended.

        Each thread's delegation message is marked answered and a `delegation.completed`
        event is logged to the thread.

        Args:
            delegation_id: The delegation.
            summary: Its reply, shortened.
            is_error: Whether its turn ended without a reply.

        Returns:
            The threads the delegation was recorded in, each once.
        """

        def operation(connection: sqlite3.Connection) -> tuple[str, ...]:
            """Mark the delegation answered in every thread that recorded it.

            Args:
                connection: The connection, inside a transaction.

            Returns:
                The threads' IDs.
            """
            rows = connection.execute(
                "SELECT message_id, thread_id, turn_id, body FROM messages WHERE call_id = ?",
                (f"delegation:{delegation_id}",),
            ).fetchall()
            threads: list[str] = []
            for row in rows:
                before = ChatMessage.model_validate_json(row["body"])
                record = before.delegation
                if record is None or record.status == "answered":
                    continue
                answered = record.model_copy(
                    update={"result_summary": summary, "is_error": is_error, "status": "answered"}
                )
                after = before.model_copy(update={"delegation": answered})
                connection.execute(
                    "UPDATE messages SET body = ? WHERE message_id = ?",
                    (after.model_dump_json(), row["message_id"]),
                )
                event = DelegationCompleted(
                    turn_id=row["turn_id"],
                    delegation_id=delegation_id,
                    result_summary=summary,
                    is_error=is_error,
                )
                connection.execute(
                    "INSERT INTO events (thread_id, turn_id, name, data, at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        row["thread_id"],
                        row["turn_id"],
                        event.type,
                        event.model_dump_json(),
                        _micros(self._clock()),
                    ),
                )
                threads.append(row["thread_id"])
            return tuple(dict.fromkeys(threads))

        return await asyncio.to_thread(self._transact, operation)

    async def link_follow_ups(self, event_ids: Iterable[str], origins: Iterable[str]) -> None:
        """Tie re-wake events to the chat asks they follow up on.

        Args:
            event_ids: The re-wake events' IDs.
            origins: The asks' event IDs.
        """
        linked = json.dumps(list(origins))
        rows = [(event_id, linked) for event_id in event_ids]
        await asyncio.to_thread(
            self._transact,
            lambda connection: connection.executemany(
                "INSERT OR REPLACE INTO follow_ups (event_id, origins) VALUES (?, ?)", rows
            ),
        )

    async def follow_up_origins(self, event_ids: Iterable[str]) -> tuple[str, ...]:
        """Read the chat asks a wake's re-wake events follow up on.

        Args:
            event_ids: The wake's event IDs.

        Returns:
            The asks' event IDs, each once, in the order they were linked.
        """
        rows = await asyncio.to_thread(
            self._rows,
            "SELECT origins FROM follow_ups"
            " WHERE event_id IN (SELECT value FROM json_each(?)) ORDER BY rowid",
            (json.dumps(list(event_ids)),),
        )
        linked: list[str] = []
        for row in rows:
            stored: list[str] = json.loads(row["origins"])
            linked.extend(stored)
        return tuple(dict.fromkeys(linked))

    async def threads_of(self, ask_ids: Iterable[str]) -> tuple[str, ...]:
        """Find the threads chat asks were sent from, directly or as delegations.

        Args:
            ask_ids: The asks' event IDs.

        Returns:
            The threads' IDs, each once.
        """
        asks = json.dumps(list(ask_ids))
        rows = await asyncio.to_thread(
            self._rows,
            "SELECT thread_id FROM turns WHERE turn_id IN (SELECT value FROM json_each(?))"
            " UNION SELECT thread_id FROM messages"
            " WHERE call_id IN (SELECT 'delegation:' || value FROM json_each(?))"
            " ORDER BY thread_id",
            (asks, asks),
        )
        return tuple(row["thread_id"] for row in rows)

    async def turns_of(self, thread_id: str) -> tuple[ChatTurn, ...]:
        """Read every ask sent on a thread, running or ended.

        Args:
            thread_id: The thread.

        Returns:
            The turns, oldest first.
        """
        rows = await asyncio.to_thread(
            self._rows, "SELECT * FROM turns WHERE thread_id = ? ORDER BY asked_at", (thread_id,)
        )
        return tuple(_turn(row) for row in rows)

    async def follow_ups_of(self, origins: Iterable[str]) -> tuple[str, ...]:
        """Find the re-wake events tied to some chat asks, the reverse of `follow_up_origins`.

        Args:
            origins: The asks' event IDs.

        Returns:
            The re-wake events' IDs, in the order they were linked.
        """
        rows = await asyncio.to_thread(
            self._rows,
            "SELECT event_id FROM follow_ups WHERE EXISTS (SELECT 1 FROM json_each(origins)"
            " WHERE value IN (SELECT value FROM json_each(?))) ORDER BY rowid",
            (json.dumps(list(origins)),),
        )
        return tuple(row["event_id"] for row in rows)

    async def append_event(self, thread_id: str, event: ChatEvent) -> int:
        """Append an event to a thread's log.

        Args:
            thread_id: The thread.
            event: The event.

        Returns:
            Its sequence number.
        """
        values = _event_row(thread_id, event, self._clock())
        return await asyncio.to_thread(
            self._transact, lambda connection: _log_event(connection, values)
        )

    async def events(self, thread_id: str, *, after: int) -> tuple[StoredEvent, ...]:
        """Read a thread's logged events past a point.

        Args:
            thread_id: The thread.
            after: Keep only events with a larger sequence number.

        Returns:
            Up to `MAX_READ` events, oldest first.
        """
        rows = await asyncio.to_thread(
            self._rows,
            "SELECT seq, data FROM events WHERE thread_id = ? AND seq > ? ORDER BY seq LIMIT ?",
            (thread_id, after, MAX_READ),
        )
        return tuple(
            StoredEvent(seq=row["seq"], event=CHAT_EVENT.validate_json(row["data"])) for row in rows
        )

    async def last_seq(self) -> int:
        """Read the newest logged event's sequence number.

        Returns:
            The number, or 0 when the log is empty.
        """
        rows = await asyncio.to_thread(self._rows, "SELECT MAX(seq) AS seq FROM events", ())
        return rows[0]["seq"] or 0

    async def first_seq_of(self, turn_id: str) -> int | None:
        """Read the sequence number of a turn's first logged event.

        Args:
            turn_id: The turn.

        Returns:
            The number, or None if it logged nothing.
        """
        rows = await asyncio.to_thread(
            self._rows, "SELECT MIN(seq) AS seq FROM events WHERE turn_id = ?", (turn_id,)
        )
        return rows[0]["seq"]

    async def start_turn(self, turn: ChatTurn) -> None:
        """Record a turn the chat sent.

        Args:
            turn: The turn.
        """
        values = (
            turn.turn_id,
            turn.thread_id,
            turn.agent_id,
            turn.message,
            _micros(turn.asked_at),
            turn.state.value,
            turn.stream_seq,
        )
        await asyncio.to_thread(
            self._transact,
            lambda connection: connection.execute(
                "INSERT INTO turns VALUES (?, ?, ?, ?, ?, ?, ?)", values
            ),
        )

    async def running_turn(self, thread_id: str) -> ChatTurn | None:
        """Read a thread's running turn.

        Args:
            thread_id: The thread.

        Returns:
            The turn, or None if none is running.
        """
        rows = await asyncio.to_thread(
            self._rows,
            "SELECT * FROM turns WHERE thread_id = ? AND state = ? ORDER BY asked_at DESC",
            (thread_id, TurnState.RUNNING.value),
        )
        return _turn(rows[0]) if rows else None

    async def running_turns(self) -> tuple[ChatTurn, ...]:
        """Read every running turn.

        Returns:
            The turns, oldest first.
        """
        rows = await asyncio.to_thread(
            self._rows,
            "SELECT * FROM turns WHERE state = ? ORDER BY asked_at",
            (TurnState.RUNNING.value,),
        )
        return tuple(_turn(row) for row in rows)

    async def relayed(self, turn_id: str, stream_seq: int) -> None:
        """Note the last turn-stream event relayed for a turn.

        Args:
            turn_id: The turn.
            stream_seq: The turn-stream sequence number.
        """
        await asyncio.to_thread(
            self._transact,
            lambda connection: connection.execute(
                "UPDATE turns SET stream_seq = MAX(stream_seq, ?) WHERE turn_id = ?",
                (stream_seq, turn_id),
            ),
        )

    async def claim_watch(
        self, turn_id: str, owner: str, *, now: datetime, until: datetime
    ) -> bool:
        """Take or renew the lease to relay a running turn.

        Args:
            turn_id: The turn.
            owner: Who is relaying it.
            now: The current time; a lease that ended by then is free to take.
            until: When the lease ends unless renewed.

        Returns:
            Whether `owner` holds the lease now.
        """

        def operation(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                "INSERT INTO watches VALUES (?, ?, ?) ON CONFLICT (turn_id) DO UPDATE "
                "SET owner = excluded.owner, expires_at = excluded.expires_at "
                "WHERE watches.owner = excluded.owner OR watches.expires_at <= ?",
                (turn_id, owner, _micros(until), _micros(now)),
            )
            return cursor.rowcount > 0

        return await asyncio.to_thread(self._transact, operation)

    async def release_watch(self, turn_id: str, owner: str) -> None:
        """Give up the lease to relay a turn, if `owner` holds it.

        Args:
            turn_id: The turn.
            owner: Who was relaying it.
        """
        await asyncio.to_thread(
            self._transact,
            lambda connection: connection.execute(
                "DELETE FROM watches WHERE turn_id = ? AND owner = ?", (turn_id, owner)
            ),
        )

    async def end_turn(self, turn_id: str, state: TurnState) -> None:
        """Mark a turn answered or failed.

        Args:
            turn_id: The turn.
            state: Where it ended.
        """
        await asyncio.to_thread(
            self._transact,
            lambda connection: connection.execute(
                "UPDATE turns SET state = ? WHERE turn_id = ?", (state.value, turn_id)
            ),
        )

    async def queue_message(self, thread_id: str, text: str) -> QueuedMessage:
        """Queue a message behind a thread's running turn and log a `message.queued` event.

        Args:
            thread_id: The thread.
            text: The message.

        Returns:
            The queued message.
        """
        now = self._clock()
        queued = QueuedMessage(id=uuid.uuid4().hex, text=text, queued_at=now, state="queued")
        values = (queued.id, thread_id, text, _micros(now), queued.state)
        logged = _event_row(thread_id, MessageQueued(queued_id=queued.id, text=text), now)

        def operation(connection: sqlite3.Connection) -> None:
            """Insert the queued row and its event.

            Args:
                connection: The connection, inside a transaction.
            """
            connection.execute(
                "INSERT INTO queued (queued_id, thread_id, message, queued_at, state)"
                " VALUES (?, ?, ?, ?, ?)",
                values,
            )
            _log_event(connection, logged)

        await asyncio.to_thread(self._transact, operation)
        return queued

    async def queued(self, thread_id: str) -> tuple[QueuedMessage, ...]:
        """Read the messages still waiting on a thread.

        Args:
            thread_id: The thread.

        Returns:
            The queued messages and any being sent, in the order they were posted.
        """
        rows = await asyncio.to_thread(
            self._rows,
            "SELECT * FROM queued WHERE thread_id = ? AND state IN (?, ?) ORDER BY seq",
            (thread_id, *PENDING),
        )
        return tuple(_queued(row) for row in rows)

    async def take_queued(self, thread_id: str) -> QueuedMessage | None:
        """Claim a thread's oldest queued message for sending, if the thread is idle.

        The claim and the check that no turn runs and no other message is being sent on
        the thread happen in one transaction, so only one process sends each message, and
        each only once the turn before it ended.

        Args:
            thread_id: The thread.

        Returns:
            The message, now `sending`, or None when the thread is busy or has none waiting.
        """

        def operation(connection: sqlite3.Connection) -> QueuedMessage | None:
            """Mark the oldest queued message as being sent.

            Args:
                connection: The connection, inside a transaction.

            Returns:
                The message, or None.
            """
            busy = connection.execute(
                "SELECT 1 FROM turns WHERE thread_id = ? AND state = ?"
                " UNION ALL SELECT 1 FROM queued WHERE thread_id = ? AND state = 'sending'",
                (thread_id, TurnState.RUNNING.value, thread_id),
            ).fetchone()
            if busy is not None:
                return None
            row = connection.execute(
                "SELECT * FROM queued WHERE thread_id = ? AND state = 'queued'"
                " ORDER BY seq LIMIT 1",
                (thread_id,),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE queued SET state = 'sending' WHERE queued_id = ?", (row["queued_id"],)
            )
            return _queued(row).model_copy(update={"state": "sending"})

        return await asyncio.to_thread(self._transact, operation)

    async def requeue(self, queued_id: str) -> None:
        """Put a message whose sending failed before it was sent back at its place in line.

        Args:
            queued_id: The queued message.
        """
        await asyncio.to_thread(
            self._transact,
            lambda connection: connection.execute(
                "UPDATE queued SET state = 'queued' WHERE queued_id = ? AND state = 'sending'",
                (queued_id,),
            ),
        )

    async def deliver_queued(self, thread_id: str, queued_id: str, turn_id: str) -> None:
        """Record that a queued message started its turn and log a `message.delivered` event.

        Args:
            thread_id: The thread.
            queued_id: The queued message.
            turn_id: The turn it started.
        """
        event = MessageDelivered(turn_id=turn_id, queued_id=queued_id)
        logged = _event_row(thread_id, event, self._clock())

        def operation(connection: sqlite3.Connection) -> None:
            """Mark the message delivered and log the event.

            Args:
                connection: The connection, inside a transaction.
            """
            connection.execute(
                "UPDATE queued SET state = 'delivered', turn_id = ? WHERE queued_id = ?",
                (turn_id, queued_id),
            )
            _log_event(connection, logged)

        await asyncio.to_thread(self._transact, operation)

    async def cancel_queued(
        self, thread_id: str, queued_id: str
    ) -> tuple[QueuedMessage, bool] | None:
        """Cancel a message still waiting and log a `message.cancelled` event.

        Args:
            thread_id: The thread.
            queued_id: The queued message.

        Returns:
            The message and whether this cancelled it, which it does only while the message
            is still `queued`; None if the thread queued no such message.
        """
        now = self._clock()

        def operation(connection: sqlite3.Connection) -> tuple[QueuedMessage, bool] | None:
            """Mark the message cancelled if it still waits.

            Args:
                connection: The connection, inside a transaction.

            Returns:
                The message and whether it was cancelled now, or None.
            """
            row = connection.execute(
                "SELECT * FROM queued WHERE queued_id = ? AND thread_id = ?",
                (queued_id, thread_id),
            ).fetchone()
            if row is None:
                return None
            found = _queued(row)
            if found.state != "queued":
                return found, False
            connection.execute(
                "UPDATE queued SET state = 'cancelled' WHERE queued_id = ?", (queued_id,)
            )
            _log_event(
                connection, _event_row(thread_id, MessageCancelled(queued_id=queued_id), now)
            )
            return found.model_copy(update={"state": "cancelled"}), True

        return await asyncio.to_thread(self._transact, operation)
