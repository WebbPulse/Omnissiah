"""A journal of each wake's path through the queue and each turn's start and end.

The lock queue keeps only what is pending and leased, and the audit trail only tool
calls, so neither says when a wake was queued or claimed, or how a turn ended and what it
cost. `JournaledLockQueue` and `JournaledRuntime` wrap the queue and the runtime of
`omnissiah up` and append one row per step to `<data_dir>/journal.sqlite3`, which
`omnissiah trace` reads back. Each row names the agent, the IDs of the events it is
about and the issues those events concern, so a trace can join it to delegations, chat
asks and audited actions by event ID. Rows older than the retention window are dropped.

Journaling never stands in the way of the work: a row that cannot be written is logged
and skipped.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Final, cast

from omnissiah.local.sqlite_open import open_database
from omnissiah.local.status_service import open_read_only

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

    from omnissiah.core import Lease, LockQueue, Runtime, Wake
    from omnissiah.core.models import RuntimeStatus, SessionRef, TurnResult

logger = logging.getLogger(__name__)

DATABASE_NAME: Final = "journal.sqlite3"
DEFAULT_RETENTION: Final = timedelta(days=7)
PRUNE_INTERVAL: Final = timedelta(hours=1)
UNIX_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND: Final = timedelta(microseconds=1)

SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS journal (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at INTEGER NOT NULL,
    kind TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    event_ids TEXT NOT NULL,
    issues TEXT NOT NULL,
    detail TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS journal_at ON journal (at);
CREATE INDEX IF NOT EXISTS journal_agent ON journal (agent_id, at);
"""
SELECT: Final = """
SELECT seq, at, kind, agent_id, event_ids, issues, detail FROM journal
WHERE (:since IS NULL OR at >= :since)
    AND (:agent IS NULL OR agent_id = :agent)
    AND (:issue IS NULL OR EXISTS (SELECT 1 FROM json_each(issues) WHERE value = :issue))
    AND (:events IS NULL OR EXISTS (
        SELECT 1 FROM json_each(event_ids)
        WHERE value IN (SELECT value FROM json_each(:events))
    ))
ORDER BY at, seq
"""


class JournalKind(StrEnum):
    """What a journal row records.

    Attributes:
        WAKE_QUEUED: A wake was enqueued.
        WAKE_CLAIMED: A wake was leased to run a turn.
        WAKE_COMPLETED: A leased wake was handled and dropped.
        WAKE_RELEASED: A leased wake went back to the queue.
        WAKE_DEFERRED: A failed wake's own events were held back until a retry time.
        TURN_STARTED: A turn began.
        TURN_SETTLED: A turn ended, with its outcome and cost.
    """

    WAKE_QUEUED = "wake.queued"
    WAKE_CLAIMED = "wake.claimed"
    WAKE_COMPLETED = "wake.completed"
    WAKE_RELEASED = "wake.released"
    WAKE_DEFERRED = "wake.deferred"
    TURN_STARTED = "turn.started"
    TURN_SETTLED = "turn.settled"


@dataclass(frozen=True, slots=True)
class JournalEntry:
    """One journal row.

    Attributes:
        seq: Its place in the journal.
        at: When it was written.
        kind: What it records.
        agent_id: The agent it is about.
        event_ids: The IDs of the events it is about.
        issues: The tracker issues those events concern.
        detail: The kind's own fields, such as a turn's outcome and cost.
    """

    seq: int
    at: datetime
    kind: JournalKind
    agent_id: str
    event_ids: tuple[str, ...]
    issues: tuple[str, ...] = ()
    detail: Mapping[str, object] = field(default_factory=dict[str, object])


def _micros(moment: datetime) -> int:
    """Turn an aware datetime into whole microseconds since the Unix epoch.

    Args:
        moment: The instant.

    Returns:
        The microseconds.
    """
    return (moment - UNIX_EPOCH) // MICROSECOND


def _system_clock() -> datetime:
    """Read the system clock.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


def _wake_ids(wake: Wake) -> list[str]:
    """List a wake's event IDs.

    Args:
        wake: The wake.

    Returns:
        The IDs, in the wake's order.
    """
    return [event.event_id for event in wake.events]


def _wake_issues(wake: Wake) -> list[str]:
    """List the issues a wake's events concern.

    Args:
        wake: The wake.

    Returns:
        The issue keys, each once.
    """
    return list(dict.fromkeys(str(event.issue) for event in wake.events if event.issue))


def _entry(row: tuple[object, ...]) -> JournalEntry:
    """Decode one stored row.

    Args:
        row: The columns, in `SELECT` order.

    Returns:
        The entry.
    """
    seq, at, kind, agent_id, event_ids, issues, detail = cast(
        "tuple[int, int, str, str, str, str, str]", row
    )
    return JournalEntry(
        seq=seq,
        at=UNIX_EPOCH + at * MICROSECOND,
        kind=JournalKind(kind),
        agent_id=agent_id,
        event_ids=tuple(cast("list[str]", json.loads(event_ids))),
        issues=tuple(cast("list[str]", json.loads(issues))),
        detail=cast("dict[str, object]", json.loads(detail)),
    )


class SqliteJournal:
    """Appends journal rows to the local data directory."""

    def __init__(
        self,
        data_dir: Path,
        *,
        retention: timedelta = DEFAULT_RETENTION,
        clock: Callable[[], datetime] = _system_clock,
    ) -> None:
        """Open or create the journal and drop rows past the retention window.

        Args:
            data_dir: The local-mode data directory. It is created if it does not exist.
            retention: How long a row is kept.
            clock: Returns the current time, which stamps every row.
        """
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / DATABASE_NAME
        self._retention = retention
        self._clock = clock
        self._lock = threading.Lock()
        self._connection = open_database(self.path)
        self._connection.executescript(SCHEMA)
        now = clock()
        self._prune(now)
        self._next_prune = now + PRUNE_INTERVAL

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._connection.close()

    def _prune(self, now: datetime) -> None:
        """Delete every row older than the retention window.

        Args:
            now: The current time.
        """
        with self._lock:
            self._connection.execute(
                "DELETE FROM journal WHERE at < ?", (_micros(now - self._retention),)
            )

    def _insert(self, values: tuple[object, ...]) -> None:
        """Write one row.

        Args:
            values: The row's columns after `seq`.
        """
        with self._lock:
            self._connection.execute(
                "INSERT INTO journal (at, kind, agent_id, event_ids, issues, detail)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                values,
            )

    async def record(
        self,
        kind: JournalKind,
        agent_id: str,
        event_ids: Iterable[str],
        *,
        issues: Iterable[str] = (),
        detail: Mapping[str, object] | None = None,
    ) -> None:
        """Append one row, logging rather than raising if it cannot be written.

        Args:
            kind: What it records.
            agent_id: The agent it is about.
            event_ids: The IDs of the events it is about.
            issues: The tracker issues those events concern.
            detail: The kind's own fields, which must serialise to JSON.
        """
        now = self._clock()
        values: tuple[object, ...] = (
            _micros(now),
            kind.value,
            agent_id,
            json.dumps(list(event_ids)),
            json.dumps(list(issues)),
            json.dumps(dict(detail or {}), default=str),
        )
        try:
            await asyncio.to_thread(self._insert, values)
            if now >= self._next_prune:
                self._next_prune = now + PRUNE_INTERVAL
                await asyncio.to_thread(self._prune, now)
        except sqlite3.Error:
            logger.exception("could not write a journal row", extra={"kind": kind.value})


class JournalReader:
    """Reads the journal without a write lock."""

    def __init__(self, data_dir: Path) -> None:
        """Bind the reader to a data directory.

        Args:
            data_dir: The local-mode data directory.
        """
        self.path = data_dir / DATABASE_NAME

    def _select(self, parameters: Mapping[str, object]) -> list[JournalEntry]:
        """Run the query.

        Args:
            parameters: Its named parameters.

        Returns:
            The entries, or none if the journal does not exist yet.
        """
        connection = open_read_only(self.path)
        if connection is None:
            return []
        try:
            return [_entry(tuple(row)) for row in connection.execute(SELECT, dict(parameters))]
        except sqlite3.OperationalError as error:
            if "no such table" in str(error):
                return []
            raise
        finally:
            connection.close()

    async def entries(
        self,
        *,
        since: datetime | None = None,
        agent: str | None = None,
        issue: str | None = None,
        events: Iterable[str] | None = None,
    ) -> tuple[JournalEntry, ...]:
        """Read the rows that match every filter given, oldest first.

        Args:
            since: Keep only rows written at or after this time.
            agent: Keep only this agent's rows.
            issue: Keep only rows about events that concern this issue.
            events: Keep only rows about at least one of these event IDs.

        Returns:
            The rows.
        """
        parameters: dict[str, object] = {
            "since": None if since is None else _micros(since),
            "agent": agent,
            "issue": issue,
            "events": None if events is None else json.dumps(list(events)),
        }
        return tuple(await asyncio.to_thread(self._select, parameters))


class JournaledLockQueue:
    """Wrap a `LockQueue` so every enqueue, claim, completion and release is journaled."""

    def __init__(self, inner: LockQueue, journal: SqliteJournal) -> None:
        """Wrap a queue.

        Args:
            inner: The queue that stores the wakes and leases.
            journal: Where each step is recorded.
        """
        self._inner = inner
        self._journal = journal

    async def enqueue(self, wake: Wake, *, not_before: datetime | None = None) -> None:
        """Enqueue a wake and journal it with its events' reasons and subjects.

        Args:
            wake: The wake to add.
            not_before: The earliest time it may be claimed, or None for now.
        """
        await self._inner.enqueue(wake, not_before=not_before)
        await self._journal.record(
            JournalKind.WAKE_QUEUED,
            wake.agent_id,
            _wake_ids(wake),
            issues=_wake_issues(wake),
            detail={
                "reasons": [event.reason.value for event in wake.events],
                "subjects": [event.subject for event in wake.events],
                "not_before": None if not_before is None else not_before.isoformat(),
            },
        )

    async def claim(self, holder: str, ttl: timedelta) -> Lease | None:
        """Lease the next wake and journal the claim.

        Args:
            holder: Who is claiming.
            ttl: How long the lease lasts unless it is renewed.

        Returns:
            The lease, or None if nothing is claimable.
        """
        lease = await self._inner.claim(holder, ttl)
        if lease is not None:
            await self._journal.record(
                JournalKind.WAKE_CLAIMED,
                lease.agent_id,
                _wake_ids(lease.wake),
                issues=_wake_issues(lease.wake),
                detail={"holder": holder},
            )
        return lease

    async def renew(self, lease: Lease, ttl: timedelta) -> Lease:
        """Extend a live lease.

        Args:
            lease: The lease to extend.
            ttl: How long the lease lasts from now.

        Returns:
            The extended lease.
        """
        return await self._inner.renew(lease, ttl)

    async def complete(self, lease: Lease) -> None:
        """End a handled lease and journal it.

        Args:
            lease: The lease to end.
        """
        await self._inner.complete(lease)
        await self._journal.record(
            JournalKind.WAKE_COMPLETED,
            lease.agent_id,
            _wake_ids(lease.wake),
            issues=_wake_issues(lease.wake),
        )

    async def release(self, lease: Lease, *, retry_at: datetime | None = None) -> None:
        """Return a lease's wake to the queue and journal when it may run again.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the wake may be claimed again, or None for now.
        """
        await self._inner.release(lease, retry_at=retry_at)
        await self._journal.record(
            JournalKind.WAKE_RELEASED,
            lease.agent_id,
            _wake_ids(lease.wake),
            issues=_wake_issues(lease.wake),
            detail={"retry_at": None if retry_at is None else retry_at.isoformat()},
        )

    async def defer(self, lease: Lease, *, retry_at: datetime) -> None:
        """Hold back a lease's own events until a time and journal when they may run again.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the wake's events may be claimed again.
        """
        await self._inner.defer(lease, retry_at=retry_at)
        await self._journal.record(
            JournalKind.WAKE_DEFERRED,
            lease.agent_id,
            _wake_ids(lease.wake),
            issues=_wake_issues(lease.wake),
            detail={"retry_at": retry_at.isoformat()},
        )


class JournaledRuntime:
    """Wrap a `Runtime` so each turn's start and end are journaled."""

    def __init__(self, inner: Runtime, journal: SqliteJournal) -> None:
        """Wrap a runtime.

        Args:
            inner: The runtime that runs the turns.
            journal: Where each turn's start and end are recorded.
        """
        self._inner = inner
        self._journal = journal

    async def preflight(self) -> RuntimeStatus:
        """Check the wrapped runtime.

        Returns:
            What the wrapped runtime reports.
        """
        return await self._inner.preflight()

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Run a turn, journaling its start, and its outcome and cost once it ends.

        A turn that raises is journaled as `raised` with the exception's type.

        Args:
            wake: The wake that triggered the turn.
            session: The session to resume, or None to start a new one.

        Returns:
            The wrapped runtime's result.
        """
        ids = _wake_ids(wake)
        issues = _wake_issues(wake)
        await self._journal.record(
            JournalKind.TURN_STARTED,
            wake.agent_id,
            ids,
            issues=issues,
            detail={"session": None if session is None else session.session_id},
        )
        try:
            result = await self._inner.run_turn(wake, session)
        except BaseException as error:
            await self._journal.record(
                JournalKind.TURN_SETTLED,
                wake.agent_id,
                ids,
                issues=issues,
                detail={"outcome": "raised", "error": type(error).__name__},
            )
            raise
        absorbed = [event.event_id for event in result.absorbed]
        await self._journal.record(
            JournalKind.TURN_SETTLED,
            wake.agent_id,
            [*ids, *absorbed],
            issues=issues,
            detail={
                "outcome": result.outcome.value,
                "cost_micro_usd": result.cost_micro_usd,
                "notes": list(result.notes),
            },
        )
        return result
