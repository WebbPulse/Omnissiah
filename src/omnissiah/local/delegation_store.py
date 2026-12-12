"""Delegations kept in one SQLite database, so an open delegation outlives the process.

The database lives at `<data_dir>/delegations.sqlite3` in WAL mode. Each delegation an SME
sends is a row keyed by its ID, the event ID of the ask that carries it, holding who sent
it to whom, what it asks, the chain the target runs under, the delegations upstream of the
caller's turn, the events that woke that turn, and whether it is still open or answered,
with the reply once there is one.
Each reply event delivered to a caller is a row of its own pointing at its delegation, so
the caller's turn that handles the reply can find it again.
"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from omnissiah.core.delegation import DelegationAnswer, DelegationChain, DelegationKind
from omnissiah.core.models import AgentId
from omnissiah.local.sqlite_open import open_database, open_reader

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

DATABASE_NAME = "delegations.sqlite3"
UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND = timedelta(microseconds=1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS delegations (
    delegation_id TEXT PRIMARY KEY,
    caller TEXT NOT NULL,
    target TEXT NOT NULL,
    kind TEXT NOT NULL,
    request TEXT NOT NULL,
    chain TEXT NOT NULL,
    parents TEXT NOT NULL,
    cause TEXT NOT NULL,
    status TEXT NOT NULL,
    sent_at INTEGER NOT NULL,
    answered_at INTEGER,
    ok INTEGER,
    reply TEXT
) STRICT;
CREATE TABLE IF NOT EXISTS replies (
    event_id TEXT PRIMARY KEY,
    delegation_id TEXT NOT NULL
) STRICT;
"""
SELECT_ONE = """
SELECT delegation_id, caller, target, kind, request, chain, parents, cause, status,
    sent_at, answered_at, ok, reply
FROM delegations WHERE delegation_id = ?
"""
SELECT_REPLIED = """
SELECT delegation_id, caller, target, kind, request, chain, parents, cause, status,
    sent_at, answered_at, ok, reply
FROM delegations WHERE delegation_id IN (
    SELECT delegation_id FROM replies WHERE event_id IN (SELECT value FROM json_each(?))
)
"""

SELECT_INVOLVING = """
SELECT delegation_id, caller, target, kind, request, chain, parents, cause, status,
    sent_at, answered_at, ok, reply
FROM delegations
WHERE delegation_id IN (SELECT value FROM json_each(:ids))
    OR EXISTS (
        SELECT 1 FROM json_each(cause) WHERE value IN (SELECT value FROM json_each(:ids))
    )
    OR EXISTS (
        SELECT 1 FROM json_each(parents) WHERE value IN (SELECT value FROM json_each(:ids))
    )
ORDER BY sent_at
"""
SELECT_OF_AGENT = """
SELECT delegation_id, caller, target, kind, request, chain, parents, cause, status,
    sent_at, answered_at, ok, reply
FROM delegations
WHERE (caller = :agent OR target = :agent) AND (:since IS NULL OR sent_at >= :since)
ORDER BY sent_at
"""
SELECT_REPLY_EVENTS = """
SELECT event_id FROM replies WHERE delegation_id IN (SELECT value FROM json_each(?))
ORDER BY rowid
"""


class DelegationStatus(StrEnum):
    """Whether a delegation's reply has come back.

    Attributes:
        OPEN: Sent, with no reply yet.
        ANSWERED: The target's turn ended and its reply was given.
    """

    OPEN = "open"
    ANSWERED = "answered"


@dataclass(frozen=True, slots=True)
class DelegationEntry:
    """One delegation as the store keeps it.

    Attributes:
        delegation_id: The delegation's ID, the event ID of the ask that carries it.
        caller: The SME that sent it.
        target: The SME asked.
        kind: What it asks of the target.
        request: What was asked, already redacted.
        chain: The chain the target's turn runs under, the caller included.
        parents: The delegations the caller's turn was handling when it sent this one,
            whose callers hear what came of it.
        cause: The IDs of the events that woke the caller's turn.
        sent_at: When it was sent.
        status: Whether its reply has come back.
        answer: The reply once it has, or None while it is open.
        answered_at: When the reply came back, or None while it is open.
    """

    delegation_id: str
    caller: AgentId
    target: AgentId
    kind: DelegationKind
    request: str
    chain: DelegationChain
    sent_at: datetime
    parents: tuple[str, ...] = ()
    cause: tuple[str, ...] = ()
    status: DelegationStatus = DelegationStatus.OPEN
    answer: DelegationAnswer | None = None
    answered_at: datetime | None = None


def _micros(at: datetime) -> int:
    """Encode a time as microseconds since the Unix epoch.

    Args:
        at: A timezone-aware time.

    Returns:
        The microseconds.

    Raises:
        ValueError: If the time is naive.
    """
    if at.tzinfo is None:
        msg = "a delegation time must be timezone-aware"
        raise ValueError(msg)
    return (at - UNIX_EPOCH) // MICROSECOND


def _time(micros: int) -> datetime:
    """Decode microseconds since the Unix epoch.

    Args:
        micros: The microseconds.

    Returns:
        The time in UTC.
    """
    return UNIX_EPOCH + micros * MICROSECOND


def _entry(row: tuple[object, ...]) -> DelegationEntry:
    """Read a delegation row selected with `SELECT_ONE` or `SELECT_REPLIED`.

    Args:
        row: The row.

    Returns:
        The entry.
    """
    (
        delegation_id,
        caller,
        target,
        kind,
        request,
        chain,
        parents,
        cause,
        status,
        sent_at,
        answered_at,
        ok,
        reply,
    ) = row
    waiting: list[str] = json.loads(str(chain))
    upstream: list[str] = json.loads(str(parents))
    woken: list[str] = json.loads(str(cause))
    answer = None
    if ok is not None:
        answer = DelegationAnswer(ok=bool(ok), text=str(reply or ""))
    return DelegationEntry(
        delegation_id=str(delegation_id),
        caller=AgentId(str(caller)),
        target=AgentId(str(target)),
        kind=DelegationKind(str(kind)),
        request=str(request),
        chain=DelegationChain(tuple(AgentId(item) for item in waiting)),
        sent_at=_time(int(str(sent_at))),
        parents=tuple(upstream),
        cause=tuple(woken),
        status=DelegationStatus(str(status)),
        answer=answer,
        answered_at=None if answered_at is None else _time(int(str(answered_at))),
    )


class SqliteDelegationStore:
    """Delegations backed by a SQLite database in the local data directory."""

    def __init__(self, data_dir: Path, *, read_only: bool = False) -> None:
        """Open or create the store's database under a data directory.

        Args:
            data_dir: The local-mode data directory. It is created if it does not exist.
            read_only: Open the database read-only instead, creating and migrating
                nothing; every write then raises `sqlite3.OperationalError`, and a database
                that does not exist yet reads as empty.
        """
        self.path = data_dir / DATABASE_NAME
        self._lock = threading.Lock()
        if read_only:
            self._connection = open_reader(self.path, SCHEMA)
            return
        data_dir.mkdir(parents=True, exist_ok=True)
        self._connection = open_database(self.path)
        self._connection.executescript(SCHEMA)

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._connection.close()

    def _call[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Run an operation while holding this store's thread lock.

        Args:
            operation: Called with the connection.

        Returns:
            What the operation returned.
        """
        with self._lock:
            return operation(self._connection)

    async def open(self, entry: DelegationEntry) -> None:
        """Record a delegation that was just sent.

        Args:
            entry: The delegation, open.
        """
        values = (
            entry.delegation_id,
            entry.caller,
            entry.target,
            entry.kind.value,
            entry.request,
            json.dumps(list(entry.chain.waiting)),
            json.dumps(list(entry.parents)),
            json.dumps(list(entry.cause)),
            entry.status.value,
            _micros(entry.sent_at),
        )

        def operation(connection: sqlite3.Connection) -> None:
            """Write the row.

            Args:
                connection: The connection.
            """
            connection.execute(
                "INSERT OR IGNORE INTO delegations (delegation_id, caller, target, kind,"
                " request, chain, parents, cause, status, sent_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                values,
            )

        await asyncio.to_thread(self._call, operation)

    async def get(self, delegation_id: str) -> DelegationEntry | None:
        """Read one delegation.

        Args:
            delegation_id: The delegation's ID.

        Returns:
            The entry, or None if no delegation has that ID.
        """

        def operation(connection: sqlite3.Connection) -> tuple[object, ...] | None:
            """Read the row.

            Args:
                connection: The connection.

            Returns:
                The row, or None.
            """
            cursor = connection.execute(SELECT_ONE, (delegation_id,))
            row: tuple[object, ...] | None = cursor.fetchone()
            return row

        row = await asyncio.to_thread(self._call, operation)
        return None if row is None else _entry(row)

    async def answer(
        self, delegation_id: str, answer: DelegationAnswer, at: datetime
    ) -> DelegationEntry | None:
        """Record the reply to an open delegation, once.

        Args:
            delegation_id: The delegation's ID.
            answer: The reply, or why the target's turn ended without one.
            at: When the reply came back.

        Returns:
            The delegation, now answered, or None if it is unknown or was answered before.
        """
        values = (
            DelegationStatus.ANSWERED.value,
            _micros(at),
            int(answer.ok),
            answer.text,
            delegation_id,
            DelegationStatus.OPEN.value,
        )

        def operation(connection: sqlite3.Connection) -> int:
            """Mark the row answered if it is open.

            Args:
                connection: The connection.

            Returns:
                How many rows changed.
            """
            cursor = connection.execute(
                "UPDATE delegations SET status = ?, answered_at = ?, ok = ?, reply = ?"
                " WHERE delegation_id = ? AND status = ?",
                values,
            )
            return cursor.rowcount

        if await asyncio.to_thread(self._call, operation) == 0:
            return None
        entry = await self.get(delegation_id)
        if entry is None:
            return None
        return replace(entry, status=DelegationStatus.ANSWERED, answer=answer, answered_at=at)

    async def link_reply(self, event_id: str, delegation_id: str) -> None:
        """Remember which delegation a reply event delivered to its caller belongs to.

        Args:
            event_id: The reply event's ID.
            delegation_id: The delegation's ID.
        """

        def operation(connection: sqlite3.Connection) -> None:
            """Write the row.

            Args:
                connection: The connection.
            """
            connection.execute(
                "INSERT OR REPLACE INTO replies (event_id, delegation_id) VALUES (?, ?)",
                (event_id, delegation_id),
            )

        await asyncio.to_thread(self._call, operation)

    async def replied(self, event_ids: Iterable[str]) -> tuple[DelegationEntry, ...]:
        """Find the delegations whose replies a wake's events deliver.

        Args:
            event_ids: The wake's event IDs.

        Returns:
            The delegations, each once.
        """
        wanted = json.dumps(list(event_ids))

        def operation(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
            """Read the rows.

            Args:
                connection: The connection.

            Returns:
                The delegation rows.
            """
            cursor = connection.execute(SELECT_REPLIED, (wanted,))
            rows: list[tuple[object, ...]] = cursor.fetchall()
            return rows

        rows = await asyncio.to_thread(self._call, operation)
        return tuple(_entry(row) for row in rows)

    def _rows(
        self, query: str, parameters: tuple[object, ...] | Mapping[str, object]
    ) -> list[tuple[object, ...]]:
        """Run one read under the thread lock.

        Args:
            query: The `SELECT` to run.
            parameters: Its bound parameters, positional or named.

        Returns:
            The rows.
        """

        def operation(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
            """Read the rows.

            Args:
                connection: The connection.

            Returns:
                The rows.
            """
            rows: list[tuple[object, ...]] = connection.execute(query, parameters).fetchall()
            return rows

        return self._call(operation)

    async def involving(self, ids: Iterable[str]) -> tuple[DelegationEntry, ...]:
        """Find the delegations an event set touches.

        A delegation is touched when its ID is in the set, or when the turn that sent it
        was woken by, or was handling, one of the set's events or delegations.

        Args:
            ids: Event and delegation IDs.

        Returns:
            The delegations, oldest first.
        """
        parameters = {"ids": json.dumps(list(ids))}
        rows = await asyncio.to_thread(self._rows, SELECT_INVOLVING, parameters)
        return tuple(_entry(row) for row in rows)

    async def of_agent(
        self, agent_id: str, *, since: datetime | None = None
    ) -> tuple[DelegationEntry, ...]:
        """Find the delegations an SME sent or was asked.

        Args:
            agent_id: The SME.
            since: Keep only delegations sent at or after this time.

        Returns:
            The delegations, oldest first.
        """
        parameters = {"agent": agent_id, "since": None if since is None else _micros(since)}
        rows = await asyncio.to_thread(self._rows, SELECT_OF_AGENT, parameters)
        return tuple(_entry(row) for row in rows)

    async def reply_events(self, delegation_ids: Iterable[str]) -> tuple[str, ...]:
        """Find the reply events delivered to callers for some delegations.

        Args:
            delegation_ids: The delegations.

        Returns:
            The reply events' IDs, in the order they were linked.
        """
        parameters = (json.dumps(list(delegation_ids)),)
        rows = await asyncio.to_thread(self._rows, SELECT_REPLY_EVENTS, parameters)
        return tuple(str(row[0]) for row in rows)
