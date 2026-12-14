"""The live record of operator asks: each running turn's stream, and requests to stop it.

`omnissiah up` runs the turns, while `omnissiah ask`, the MCP server and the local UI run in
other processes, so they meet in `<data_dir>/turn_stream.sqlite3`. While a turn that
carries an ask runs, its `TurnEvent`s are appended there, tagged with the asks it answers,
and readers tail them by sequence number. An operator's request to stop an SME's running
turn is written there too, and `InterruptPoller` inside `omnissiah up` hands it to the
`StopBoard` that cancels the turn. Each ask's thread and operator are kept alongside.
Streamed events older than the retention window are dropped when the store opens.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, cast

from omnissiah.core.ask import ReplyRouter, TurnEvent, TurnEventKind, ask_ids, served_asks
from omnissiah.core.models import Actor, AgentId
from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from omnissiah.core.ask import TurnObserver
    from omnissiah.core.models import Wake
    from omnissiah.core.stop import StopBoard

DATABASE_NAME: Final = "turn_stream.sqlite3"
DEFAULT_RETENTION: Final = timedelta(days=1)
INTERRUPT_POLL_INTERVAL: Final = timedelta(seconds=1)
MAX_READ: Final = 1_000
UNIX_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND: Final = timedelta(microseconds=1)

SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS stream_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at INTEGER NOT NULL,
    agent_id TEXT NOT NULL,
    asks TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    tool TEXT NOT NULL,
    tool_use_id TEXT NOT NULL,
    allowed INTEGER,
    is_error INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS stream_events_agent ON stream_events (agent_id, seq);
CREATE INDEX IF NOT EXISTS stream_events_at ON stream_events (at);
CREATE TABLE IF NOT EXISTS interrupts (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    requested_at INTEGER NOT NULL,
    handled INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE TABLE IF NOT EXISTS asks (
    ask_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    operator_id TEXT NOT NULL,
    operator_name TEXT NOT NULL,
    at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS asks_thread ON asks (agent_id, thread_id);
"""
APPEND: Final = """
INSERT INTO stream_events
    (at, agent_id, asks, kind, text, tool, tool_use_id, allowed, is_error)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
FOR_ASK: Final = """
SELECT seq, at, kind, text, tool, tool_use_id, allowed, is_error
FROM stream_events
WHERE agent_id = :agent
    AND seq > :after
    AND EXISTS (SELECT 1 FROM json_each(asks) WHERE value = :ask)
ORDER BY seq ASC LIMIT :limit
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


@dataclass(frozen=True, slots=True)
class StreamedEvent:
    """A turn event as stored, with its place in the stream.

    Attributes:
        seq: Its place in the stream; later events have larger numbers.
        at: When the turn emitted it.
        event: The event.
    """

    seq: int
    at: datetime
    event: TurnEvent


@dataclass(frozen=True, slots=True)
class AskThread:
    """Which thread an ask belongs to and who asked it.

    Attributes:
        ask_id: The ask's event ID.
        thread_id: The conversation thread it belongs to.
        operator: Who asked.
    """

    ask_id: str
    thread_id: str
    operator: Actor


class SqliteTurnStream:
    """The turn stream, interrupt requests and ask threads, in the local data directory."""

    def __init__(
        self,
        data_dir: Path,
        *,
        retention: timedelta = DEFAULT_RETENTION,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        """Open or create the database and drop streamed events past the retention window.

        Args:
            data_dir: The local-mode data directory. It is created if it does not exist.
            retention: How long a streamed event is kept.
            clock: Returns the current time.
        """
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / DATABASE_NAME
        self._clock = clock
        self._lock = threading.Lock()
        self._connection = open_database(self.path)
        self._connection.executescript(SCHEMA)
        cutoff = _micros(clock() - retention)
        with self._lock:
            self._connection.execute("DELETE FROM stream_events WHERE at < ?", (cutoff,))
            self._connection.execute(
                "DELETE FROM interrupts WHERE requested_at < ? OR handled = 1", (cutoff,)
            )

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._connection.close()

    def _write(self, sql: str, values: tuple[object, ...]) -> None:
        """Run one write.

        Args:
            sql: The statement.
            values: Its parameters.
        """
        with self._lock:
            self._connection.execute(sql, values)

    def _read(self, sql: str, values: tuple[object, ...] | dict[str, object]) -> list[sqlite3.Row]:
        """Run one read.

        Args:
            sql: The query.
            values: Its parameters.

        Returns:
            The rows.
        """
        with self._lock:
            cursor = self._connection.execute(sql, values)
            cursor.row_factory = sqlite3.Row
            return cursor.fetchall()

    async def append(self, agent_id: AgentId, asks: Sequence[str], event: TurnEvent) -> None:
        """Store one event of a running turn.

        Args:
            agent_id: The SME whose turn emitted it.
            asks: The event IDs of the asks the turn answers.
            event: The event, already redacted.
        """
        values: tuple[object, ...] = (
            _micros(self._clock()),
            agent_id,
            json.dumps(list(asks)),
            event.kind.value,
            event.text,
            event.tool,
            event.tool_use_id,
            None if event.allowed is None else int(event.allowed),
            int(event.is_error),
        )
        await asyncio.to_thread(self._write, APPEND, values)

    async def events_for(
        self, agent_id: AgentId, ask_id: str, *, after: int = 0
    ) -> tuple[StreamedEvent, ...]:
        """Read the events of the turn answering an ask, after a point in the stream.

        Args:
            agent_id: The SME asked.
            ask_id: The ask's event ID.
            after: Keep only events with a larger sequence number.

        Returns:
            Up to `MAX_READ` events, oldest first.
        """
        rows = await asyncio.to_thread(
            self._read,
            FOR_ASK,
            {"agent": agent_id, "after": after, "ask": ask_id, "limit": MAX_READ},
        )
        return tuple(
            StreamedEvent(
                seq=row["seq"],
                at=_moment(row["at"]),
                event=TurnEvent(
                    kind=TurnEventKind(row["kind"]),
                    text=row["text"],
                    tool=row["tool"],
                    tool_use_id=row["tool_use_id"],
                    allowed=None if row["allowed"] is None else bool(row["allowed"]),
                    is_error=bool(row["is_error"]),
                ),
            )
            for row in rows
        )

    async def request_interrupt(self, agent_id: AgentId) -> None:
        """Ask the running `omnissiah up` to stop an SME's running turn.

        Args:
            agent_id: The SME.
        """
        await asyncio.to_thread(
            self._write,
            "INSERT INTO interrupts (agent_id, requested_at) VALUES (?, ?)",
            (agent_id, _micros(self._clock())),
        )

    def _take_interrupts(self) -> list[AgentId]:
        """Mark every pending interrupt handled and name the SMEs they are for.

        Returns:
            The SMEs, in request order, each once.
        """
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                rows = self._connection.execute(
                    "SELECT seq, agent_id FROM interrupts WHERE handled = 0 ORDER BY seq"
                ).fetchall()
                self._connection.execute("UPDATE interrupts SET handled = 1 WHERE handled = 0")
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise
            self._connection.execute("COMMIT")
        return list(dict.fromkeys(AgentId(agent_id) for _, agent_id in rows))

    async def take_interrupts(self) -> list[AgentId]:
        """Take every pending interrupt request.

        Returns:
            The SMEs whose running turn should stop, each once.
        """
        return await asyncio.to_thread(self._take_interrupts)

    async def record_ask(
        self, agent_id: AgentId, ask_id: str, thread_id: str, operator: Actor, at: datetime
    ) -> None:
        """Keep which thread an ask belongs to and who asked it.

        Args:
            agent_id: The SME asked.
            ask_id: The ask's event ID.
            thread_id: The conversation thread.
            operator: Who asked.
            at: When they asked.
        """
        await asyncio.to_thread(
            self._write,
            "INSERT OR REPLACE INTO asks VALUES (?, ?, ?, ?, ?, ?)",
            (ask_id, agent_id, thread_id, operator.actor_id, operator.name, _micros(at)),
        )

    async def threads(self, agent_id: AgentId) -> dict[str, AskThread]:
        """Read the thread and operator of every ask kept for an SME.

        Args:
            agent_id: The SME.

        Returns:
            Each ask's thread, by its event ID.
        """
        rows = await asyncio.to_thread(
            self._read,
            "SELECT ask_id, thread_id, operator_id, operator_name FROM asks WHERE agent_id = ?",
            (agent_id,),
        )
        return {
            row["ask_id"]: AskThread(
                ask_id=row["ask_id"],
                thread_id=row["thread_id"],
                operator=Actor(actor_id=row["operator_id"], name=row["operator_name"]),
            )
            for row in rows
        }


class StreamObserver:
    """A `TurnObserver` that appends a turn's events to the turn stream.

    A turn answering several asks streams each ask only what is for it: the text of a
    `<reply ask="...">` block to the ask it names, and a delegation sent for some of the
    asks to those alone. Everything else goes to every ask.
    """

    def __init__(self, stream: SqliteTurnStream, agent_id: AgentId, asks: Sequence[str]) -> None:
        """Bind the observer to one turn.

        Args:
            stream: The turn stream.
            agent_id: The SME whose turn it is.
            asks: The event IDs of the asks the turn answers.
        """
        self._stream = stream
        self._agent_id = agent_id
        self._asks = tuple(asks)
        self._router = ReplyRouter(self._asks)

    async def emit(self, event: TurnEvent) -> None:
        """Append one event, tagged with the asks it is for.

        Args:
            event: The event, already redacted.
        """
        if event.kind is TurnEventKind.TEXT:
            for asks, text in self._router.feed(event.text):
                await self._stream.append(self._agent_id, asks, replace(event, text=text))
            return
        await self._stream.append(self._agent_id, self._served(event), event)

    def _served(self, event: TurnEvent) -> tuple[str, ...]:
        """Find the asks an event is for.

        Args:
            event: The event.

        Returns:
            The asks a delegation event names as served, or every ask of the turn when it
            names none of them.
        """
        if event.kind not in {
            TurnEventKind.DELEGATION_STARTED,
            TurnEventKind.DELEGATION_COMPLETED,
        }:
            return self._asks
        try:
            body: object = json.loads(event.text)
        except ValueError:
            return self._asks
        if not isinstance(body, dict):
            return self._asks
        refs: object = cast("dict[str, object]", body).get("serves")
        if not isinstance(refs, list):
            return self._asks
        names = [ref for ref in cast("list[object]", refs) if isinstance(ref, str)]
        return served_asks(names, self._asks) or self._asks


class StreamObservers:
    """Opens a `StreamObserver` for each turn that answers an operator's ask."""

    def __init__(self, stream: SqliteTurnStream) -> None:
        """Bind the factory to the turn stream.

        Args:
            stream: The turn stream.
        """
        self._stream = stream

    async def __call__(self, wake: Wake) -> TurnObserver | None:
        """Open an observer for a turn.

        Args:
            wake: The turn's wake.

        Returns:
            An observer if the wake carries an ask, otherwise None, so other turns stream
            nothing.
        """
        asks = ask_ids(wake)
        if not asks:
            return None
        return StreamObserver(self._stream, wake.agent_id, asks)


class InterruptPoller:
    """Stops the running turn of every SME an operator asked to interrupt.

    It runs inside `omnissiah up` as a supervisor poller, handing each request to the
    `StopBoard` the turn runner waits on. A request for an SME with no turn running is
    dropped.
    """

    def __init__(
        self,
        stream: SqliteTurnStream,
        stop: StopBoard,
        interval: timedelta = INTERRUPT_POLL_INTERVAL,
    ) -> None:
        """Bind the poller.

        Args:
            stream: Where interrupt requests are written.
            stop: The board running turns wait on.
            interval: How often to look for requests.
        """
        self._stream = stream
        self._stop = stop
        self._interval = interval

    @property
    def interval(self) -> timedelta:
        """How often to look for requests."""
        return self._interval

    async def poll_once(self) -> None:
        """Hand every pending request to the stop board."""
        for agent_id in await self._stream.take_interrupts():
            self._stop.request(agent_id)
