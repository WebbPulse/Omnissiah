"""A `LockQueue` kept in one SQLite database, so wakes and leases outlive the process.

The database lives at `<data_dir>/lock_queue.sqlite3` and runs in WAL mode. It has three
tables:

- `agents`: one row per agent that has ever been enqueued, holding the pending wake's
  `not_before` and, while the agent is leased, the lease's fence, holder and expiry.
- `events`: one row per queued event, keyed by agent, by whether it belongs to the live
  lease, and by its idempotency key. The payload is core's versioned event envelope, so
  the schema never tracks the shape of the event model. A duplicate key keeps the stored
  event unless the newcomer's reason is more specific, as `prefer` decides, and the
  `preference` column holds that rank so SQLite can decide it in one upsert. A pending
  event that `defer` backed off after a failed turn carries its own `retry_at`; it is
  claimable from then on, apart from the agent's `not_before`, and it neither delays nor
  is delayed by the agent's other pending events.
- `fences`: an `AUTOINCREMENT` sequence that issues fencing tokens. SQLite never reuses
  an `AUTOINCREMENT` value, so every lease gets a larger token than any before it, even
  across restarts.
- `holds`: why each agent's wake was last pushed back, with the time it was pushed to.
  It describes the pending wake only while that time is still the wake's `not_before`.

A database from before `retry_at` existed gains the column on open, and an agent-wide
`not_before` a failure backoff left there is moved onto the events it was holding, so a
stale backoff never keeps a new request waiting.

`absorb` hands a live lease the events enqueued for its agent since the claim, so a running
turn can answer them: they move under the lease, where `complete` drops them and `release`
or expiry returns them to the queue with the rest of the lease's wake.

Every operation runs in one `BEGIN IMMEDIATE` transaction, which takes SQLite's write lock
up front, so several queues on the same file, in one process or many, never lease the same
agent twice. Nothing is held in memory between calls: if the process dies, its leases
simply expire, and the next claim after expiry returns their wakes to the queue together
with every event enqueued meanwhile.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

from omnissiah.core import (
    AgentId,
    Lease,
    LeaseLostError,
    coalesce,
    decode_event,
    encode_event,
    is_rewake_only,
    merged_not_before,
    split_due,
)
from omnissiah.core.events import PREFERENCE
from omnissiah.local.holds import HeldWake, Hold, HoldKind
from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable
    from pathlib import Path

    from omnissiah.core import Wake

DATABASE_NAME = "lock_queue.sqlite3"
PENDING = 0
LEASED = 1
UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND = timedelta(microseconds=1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    agent_id TEXT PRIMARY KEY,
    not_before INTEGER NOT NULL,
    fence INTEGER,
    holder TEXT,
    expires_at INTEGER
) STRICT;
CREATE TABLE IF NOT EXISTS events (
    agent_id TEXT NOT NULL,
    leased INTEGER NOT NULL CHECK (leased IN (0, 1)),
    dedup_key TEXT NOT NULL,
    occurred_at INTEGER NOT NULL,
    preference INTEGER NOT NULL,
    payload BLOB NOT NULL,
    retry_at INTEGER,
    PRIMARY KEY (agent_id, leased, dedup_key)
) STRICT;
CREATE INDEX IF NOT EXISTS agents_expiry ON agents (expires_at) WHERE fence IS NOT NULL;
CREATE TABLE IF NOT EXISTS fences (fence INTEGER PRIMARY KEY AUTOINCREMENT);
CREATE TABLE IF NOT EXISTS holds (
    agent_id TEXT PRIMARY KEY,
    not_before INTEGER NOT NULL,
    kind TEXT NOT NULL,
    attempt INTEGER,
    detail TEXT NOT NULL,
    set_at INTEGER NOT NULL
) STRICT;
"""
ADD_RETRY_AT = "ALTER TABLE events ADD COLUMN retry_at INTEGER"
INSERT_EVENT = """
INSERT INTO events (agent_id, leased, dedup_key, occurred_at, preference, payload, retry_at)
VALUES (?, ?, ?, ?, ?, ?, NULL)
ON CONFLICT (agent_id, leased, dedup_key) DO UPDATE SET
    occurred_at = excluded.occurred_at,
    preference = excluded.preference,
    payload = excluded.payload
WHERE excluded.preference > events.preference
"""
MOVE_EVENTS = """
INSERT INTO events (agent_id, leased, dedup_key, occurred_at, preference, payload, retry_at)
SELECT agent_id, ?, dedup_key, occurred_at, preference, payload, ? FROM events
WHERE agent_id = ? AND leased = ? AND ((retry_at IS NULL AND ?) OR retry_at <= ?)
ON CONFLICT (agent_id, leased, dedup_key) DO UPDATE SET
    occurred_at = excluded.occurred_at,
    preference = excluded.preference,
    payload = excluded.payload
WHERE excluded.preference > events.preference
"""
RETURN_EVENT = """
INSERT INTO events (agent_id, leased, dedup_key, occurred_at, preference, payload, retry_at)
SELECT agent_id, ?, dedup_key, occurred_at, preference, payload, NULL FROM events
WHERE agent_id = ? AND leased = ? AND dedup_key = ?
ON CONFLICT (agent_id, leased, dedup_key) DO UPDATE SET
    occurred_at = excluded.occurred_at,
    preference = excluded.preference,
    payload = excluded.payload
WHERE excluded.preference > events.preference
"""
DELETE_DUE_EVENTS = """
DELETE FROM events
WHERE agent_id = ? AND leased = ? AND ((retry_at IS NULL AND ?) OR retry_at <= ?)
"""
BACK_OFF_PENDING_DUPLICATES = """
UPDATE events SET retry_at = max(coalesce(retry_at, 0), ?)
WHERE agent_id = ? AND leased = ? AND dedup_key IN (
    SELECT dedup_key FROM events WHERE agent_id = ? AND leased = ?
)
"""
CLAIMABLE_AGENT = """
SELECT a.agent_id FROM agents AS a JOIN events AS e
ON e.agent_id = a.agent_id AND e.leased = ?
WHERE a.fence IS NULL
    AND ((e.retry_at IS NULL AND a.not_before <= ?) OR e.retry_at <= ?)
GROUP BY a.agent_id ORDER BY min(e.occurred_at), a.agent_id LIMIT 1
"""
NEW_PENDING_EVENTS = """
SELECT p.payload FROM events AS p
WHERE p.agent_id = ? AND p.leased = ? AND ((p.retry_at IS NULL AND ?) OR p.retry_at <= ?)
AND NOT EXISTS (
    SELECT 1 FROM events AS l
    WHERE l.agent_id = p.agent_id AND l.leased = ? AND l.dedup_key = p.dedup_key
        AND l.preference >= p.preference
)
ORDER BY p.occurred_at, p.dedup_key
"""
STALE_BACKOFFS = """
SELECT agent_id, not_before FROM agents WHERE not_before > ? AND EXISTS (
    SELECT 1 FROM events e WHERE e.agent_id = agents.agent_id AND e.leased = ?
)
"""
EVERYTHING = 1 << 62


def _system_clock() -> datetime:
    """Read the system clock.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


def _micros(moment: datetime) -> int:
    """Turn an aware datetime into whole microseconds since the Unix epoch.

    Args:
        moment: The time, which must carry a time zone.

    Returns:
        The time as an integer that orders the same way as the datetime.
    """
    return (moment - UNIX_EPOCH) // MICROSECOND


def _from_micros(micros: int) -> datetime:
    """Turn microseconds since the Unix epoch back into an aware datetime.

    Args:
        micros: The time, as `_micros` produced it.

    Returns:
        The time in UTC.
    """
    return UNIX_EPOCH + micros * MICROSECOND


@dataclass(frozen=True, slots=True)
class _Claimed:
    """What a claim transaction took from the database.

    Attributes:
        agent_id: The agent now leased.
        fence: The lease's fencing token.
        expires_at: When the lease lapses, in microseconds since the Unix epoch.
        payloads: The encoded events of the leased wake.
    """

    agent_id: AgentId
    fence: int
    expires_at: int
    payloads: list[bytes]


@dataclass(frozen=True, slots=True)
class QueueEntry:
    """One agent's place in the queue, for `omnissiah status`.

    Attributes:
        agent_id: The agent.
        pending_events: Events waiting in the agent's pending wake.
        leased_events: Events in the wake a live lease is handling.
        not_before: When the pending wake may be claimed, or None if nothing is pending.
        holder: Who holds the agent's live lease, or None if it is not leased.
        expires_at: When the live lease lapses unless renewed, or None if not leased.
    """

    agent_id: AgentId
    pending_events: int
    leased_events: int
    not_before: datetime | None
    holder: str | None
    expires_at: datetime | None


HELD = """
SELECT a.agent_id, a.not_before, h.not_before, h.kind, h.attempt, h.detail,
    (SELECT COUNT(*) FROM events e WHERE e.agent_id = a.agent_id AND e.leased = 0)
FROM agents a LEFT JOIN holds h ON h.agent_id = a.agent_id
WHERE a.not_before > ?
    AND EXISTS (SELECT 1 FROM events e WHERE e.agent_id = a.agent_id AND e.leased = 0)
ORDER BY a.agent_id
"""

SNAPSHOT = """
SELECT a.agent_id, a.not_before, a.holder, a.expires_at,
    (SELECT COUNT(*) FROM events e WHERE e.agent_id = a.agent_id AND e.leased = 0),
    (SELECT COUNT(*) FROM events e WHERE e.agent_id = a.agent_id AND e.leased = 1)
FROM agents a ORDER BY a.agent_id
"""


def _fence_of(lease: Lease) -> int | None:
    """Read a lease's fencing token as an integer.

    Args:
        lease: The lease.

    Returns:
        The fence, or None if the token is not one this queue issued.
    """
    try:
        return int(lease.token)
    except ValueError:
        return None


class SqliteLockQueue:
    """A `LockQueue` backed by a SQLite database in the local data directory.

    Safe for concurrent use from many tasks and threads, and from several processes that
    share the data directory.
    """

    def __init__(
        self,
        data_dir: Path,
        *,
        clock: Callable[[], datetime] = _system_clock,
    ) -> None:
        """Open or create the queue's database under a data directory.

        Args:
            data_dir: The local-mode data directory, such as `LocalConfig.data_dir`. It is
                created if it does not exist.
            clock: Returns the current time, which decides claimability and lease expiry.
        """
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / DATABASE_NAME
        self._clock = clock
        self._lock = threading.Lock()
        self._connection = open_database(self.path)
        self._connection.executescript(SCHEMA)
        if not self._has_retry_at(self._connection):
            self._transact(self._add_retry_at)

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._connection.close()

    @staticmethod
    def _has_retry_at(connection: sqlite3.Connection) -> bool:
        """Report whether the events table has its `retry_at` column.

        Args:
            connection: The connection.

        Returns:
            True if the column exists.
        """
        return any(row[1] == "retry_at" for row in connection.execute("PRAGMA table_info(events)"))

    @staticmethod
    def _add_retry_at(connection: sqlite3.Connection, now: int) -> None:
        """Add `retry_at` to a database from before it, moving stale backoffs onto events.

        A failure backoff used to park the agent's whole pending wake, so a `not_before`
        still in the future may hold back any new request. It moves onto the pending
        events it was holding, which keep their wait while new events no longer share
        it. A pending wake of re-wakes alone keeps its `not_before`, which is its due time.

        Args:
            connection: The connection, inside a transaction.
            now: The current time, in microseconds.
        """
        if SqliteLockQueue._has_retry_at(connection):
            return
        connection.execute(ADD_RETRY_AT)
        parked = connection.execute(STALE_BACKOFFS, (now, PENDING)).fetchall()
        for agent_id, not_before in cast("list[tuple[str, int]]", parked):
            pending = SqliteLockQueue._stored_wake(connection, agent_id, PENDING)
            if pending is None or is_rewake_only(pending):
                continue
            connection.execute(
                "UPDATE events SET retry_at = ? WHERE agent_id = ? AND leased = ?",
                (not_before, agent_id, PENDING),
            )
            connection.execute(
                "UPDATE agents SET not_before = ? WHERE agent_id = ?", (now, agent_id)
            )

    def _transact[T](self, operation: Callable[[sqlite3.Connection, int], T]) -> T:
        """Run an operation in one write transaction, holding this queue's thread lock.

        Args:
            operation: Called with the connection and the current time in microseconds.

        Returns:
            What the operation returned.
        """
        with self._lock:
            connection = self._connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                result = operation(connection, _micros(self._clock()))
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")
            return result

    async def _run[T](self, operation: Callable[[sqlite3.Connection, int], T]) -> T:
        """Run an operation in a write transaction on a worker thread.

        Args:
            operation: Called with the connection and the current time in microseconds.

        Returns:
            What the operation returned.
        """
        return await asyncio.to_thread(self._transact, operation)

    @staticmethod
    def _requeue(connection: sqlite3.Connection, agent_id: str, not_before: int) -> None:
        """Return a leased agent's events to its pending wake and clear the lease.

        When a key is both pending and leased, the pending event stays unless the leased
        one has a more specific reason, as `merge_wakes` decides. The pending wake's
        `not_before` is chosen by `merged_not_before`.

        Args:
            connection: The connection, inside a transaction.
            agent_id: The leased agent.
            not_before: The earliest time the returned wake may be claimed, in
                microseconds.
        """
        returned = SqliteLockQueue._stored_wake(connection, agent_id, LEASED)
        if returned is not None:
            SqliteLockQueue._merge_not_before(connection, returned, not_before)
        connection.execute(MOVE_EVENTS, (PENDING, None, agent_id, LEASED, True, EVERYTHING))
        connection.execute(
            "DELETE FROM events WHERE agent_id = ? AND leased = ?", (agent_id, LEASED)
        )
        SqliteLockQueue._clear_lease(connection, agent_id)

    @staticmethod
    def _stored_wake(connection: sqlite3.Connection, agent_id: str, leased: int) -> Wake | None:
        """Read an agent's pending or leased events back as one wake.

        Events `defer` backed off are left out: they keep their own time.

        Args:
            connection: The connection, inside a transaction.
            agent_id: The agent.
            leased: `PENDING` or `LEASED`.

        Returns:
            The wake, or None if the agent has no such events.
        """
        payloads = connection.execute(
            "SELECT payload FROM events WHERE agent_id = ? AND leased = ? AND retry_at IS NULL",
            (agent_id, leased),
        ).fetchall()
        wakes = coalesce(decode_event(cast("bytes", payload)) for (payload,) in payloads)
        return wakes[0] if wakes else None

    @staticmethod
    def _merge_not_before(connection: sqlite3.Connection, incoming: Wake, not_before: int) -> None:
        """Set the pending wake's `not_before` for a wake about to merge into it.

        With nothing pending the incoming time is used as is; otherwise
        `merged_not_before` chooses between the pending and incoming times.

        Args:
            connection: The connection, inside a transaction, before the incoming
                wake's events are stored as pending.
            incoming: The wake being merged into the agent's pending wake.
            not_before: The incoming wake's earliest claim time, in microseconds.
        """
        agent_id = incoming.agent_id
        merged = not_before
        pending = SqliteLockQueue._stored_wake(connection, agent_id, PENDING)
        if pending is not None:
            row = connection.execute(
                "SELECT not_before FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            pending_at = _from_micros(cast("int", row[0]))
            merged = _micros(
                merged_not_before(pending, pending_at, incoming, _from_micros(not_before))
            )
        connection.execute(
            "INSERT INTO agents (agent_id, not_before) VALUES (?, ?) "
            "ON CONFLICT (agent_id) DO UPDATE SET not_before = excluded.not_before",
            (agent_id, merged),
        )

    @staticmethod
    def _hold_back(connection: sqlite3.Connection, agent_id: str, now: int) -> frozenset[str]:
        """Return the leased re-wakes not yet due to the pending wake.

        A re-wake merged into an upstream wake becomes claimable with it, but is not
        delivered before its due time, as `split_due` decides: it goes back to the pending
        wake, which `merged_not_before` makes claimable by its due time.

        Args:
            connection: The connection, inside a transaction, with the claimed events
                already moved under the lease.
            agent_id: The leased agent.
            now: The current time, in microseconds.

        Returns:
            The idempotency keys of the re-wakes held back.
        """
        leased = SqliteLockQueue._stored_wake(connection, agent_id, LEASED)
        early = None if leased is None else split_due(leased, _from_micros(now))[1]
        if early is None:
            return frozenset()
        SqliteLockQueue._merge_not_before(connection, early, _micros(early.earliest))
        for event in early.events:
            key = (agent_id, LEASED, event.event_id)
            connection.execute(RETURN_EVENT, (PENDING, *key))
            connection.execute(
                "DELETE FROM events WHERE agent_id = ? AND leased = ? AND dedup_key = ?", key
            )
        return frozenset(event.event_id for event in early.events)

    @staticmethod
    def _is_due(connection: sqlite3.Connection, agent_id: str, now: int) -> bool:
        """Report whether an agent's `not_before` has passed.

        Args:
            connection: The connection, inside a transaction.
            agent_id: The agent.
            now: The current time, in microseconds.

        Returns:
            True if the agent's pending events not backed off may be claimed now.
        """
        row = connection.execute(
            "SELECT not_before FROM agents WHERE agent_id = ?", (agent_id,)
        ).fetchone()
        return row is not None and cast("int", row[0]) <= now

    @staticmethod
    def _clear_lease(connection: sqlite3.Connection, agent_id: str) -> None:
        """Mark an agent as unleased.

        Args:
            connection: The connection, inside a transaction.
            agent_id: The agent.
        """
        connection.execute(
            "UPDATE agents SET fence = NULL, holder = NULL, expires_at = NULL WHERE agent_id = ?",
            (agent_id,),
        )

    @staticmethod
    def _reap_expired(connection: sqlite3.Connection, now: int) -> None:
        """Return the wakes of every expired lease to the queue.

        Args:
            connection: The connection, inside a transaction.
            now: The current time, in microseconds.
        """
        expired = connection.execute(
            "SELECT agent_id FROM agents WHERE fence IS NOT NULL AND expires_at <= ?", (now,)
        ).fetchall()
        for (agent_id,) in expired:
            SqliteLockQueue._requeue(connection, cast("str", agent_id), now)

    @staticmethod
    def _check_live(connection: sqlite3.Connection, now: int, lease: Lease) -> None:
        """Check that a lease is still the live one for its agent.

        Args:
            connection: The connection, inside a transaction.
            now: The current time, in microseconds.
            lease: The lease to check.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
        """
        SqliteLockQueue._reap_expired(connection, now)
        row = connection.execute(
            "SELECT fence FROM agents WHERE agent_id = ?", (lease.agent_id,)
        ).fetchone()
        fence = _fence_of(lease)
        if row is None or fence is None or row[0] != fence:
            msg = f"lease for {lease.agent_id} was lost"
            raise LeaseLostError(msg)

    async def enqueue(self, wake: Wake, *, not_before: datetime | None = None) -> None:
        """Add a wake, merging it into the agent's pending wake.

        Each event is stored under its `event_id` as idempotency key. An event whose key
        is already pending for the agent replaces the pending one only if its reason is
        more specific, as `prefer` decides.

        Args:
            wake: The wake to add.
            not_before: The earliest time it may be claimed, or None for now. When merging,
                `merged_not_before` chooses the merged wake's time.
        """
        rows = [
            (
                wake.agent_id,
                PENDING,
                event.event_id,
                _micros(event.occurred_at),
                PREFERENCE.get(event.reason, 0),
                encode_event(event).encode(),
            )
            for event in wake.events
        ]
        earliest = None if not_before is None else _micros(not_before)

        def operation(connection: sqlite3.Connection, now: int) -> None:
            """Merge the wake's events and time into the pending wake.

            Args:
                connection: The connection, inside a transaction.
                now: The current time, in microseconds.
            """
            self._merge_not_before(connection, wake, now if earliest is None else earliest)
            connection.executemany(INSERT_EVENT, rows)

        await self._run(operation)

    async def claim(self, holder: str, ttl: timedelta) -> Lease | None:
        """Lease the oldest claimable wake of an unleased agent.

        Wakes are ordered by their earliest event, then by agent ID. Expired leases are
        returned to the queue first, so their wakes can be claimed straight away. An
        agent's pending events are claimable once its `not_before` passes, and events
        `defer` backed off once their own `retry_at` passes; the lease takes only those
        claimable now, so backed-off events stay behind until their time. Re-wakes not yet
        due stay pending until their due time, as `split_due` decides.

        Args:
            holder: Who is claiming.
            ttl: How long the lease lasts.

        Returns:
            The lease, whose token is a fence larger than any issued before, or None if
            nothing is claimable.
        """
        lifetime = ttl // MICROSECOND

        def operation(connection: sqlite3.Connection, now: int) -> _Claimed | None:
            """Pick the next wake and move its events under a new lease.

            Args:
                connection: The connection, inside a transaction.
                now: The current time, in microseconds.

            Returns:
                What was claimed, or None.
            """
            self._reap_expired(connection, now)
            while True:
                row = connection.execute(CLAIMABLE_AGENT, (PENDING, now, now)).fetchone()
                if row is None:
                    return None
                agent_id = cast("str", row[0])
                due = self._is_due(connection, agent_id, now)
                connection.execute(MOVE_EVENTS, (LEASED, None, agent_id, PENDING, due, now))
                connection.execute(DELETE_DUE_EVENTS, (agent_id, PENDING, due, now))
                self._hold_back(connection, agent_id, now)
                payloads = connection.execute(
                    "SELECT payload FROM events WHERE agent_id = ? AND leased = ?",
                    (agent_id, LEASED),
                ).fetchall()
                if payloads:
                    break
            fence = cast("int", connection.execute("INSERT INTO fences DEFAULT VALUES").lastrowid)
            connection.execute("DELETE FROM fences WHERE fence < ?", (fence,))
            expires_at = now + lifetime
            connection.execute(
                "UPDATE agents SET fence = ?, holder = ?, expires_at = ? WHERE agent_id = ?",
                (fence, holder, expires_at, agent_id),
            )
            return _Claimed(
                agent_id=AgentId(agent_id),
                fence=fence,
                expires_at=expires_at,
                payloads=[cast("bytes", payload) for (payload,) in payloads],
            )

        claimed = await self._run(operation)
        if claimed is None:
            return None
        events = [decode_event(payload) for payload in claimed.payloads]
        return Lease(
            agent_id=claimed.agent_id,
            wake=coalesce(events)[0],
            token=str(claimed.fence),
            holder=holder,
            expires_at=_from_micros(claimed.expires_at),
        )

    async def renew(self, lease: Lease, ttl: timedelta) -> Lease:
        """Extend a live lease.

        Args:
            lease: The lease to extend.
            ttl: How long the lease lasts from now.

        Returns:
            The extended lease.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
        """
        lifetime = ttl // MICROSECOND

        def operation(connection: sqlite3.Connection, now: int) -> int:
            """Move the live lease's expiry.

            Args:
                connection: The connection, inside a transaction.
                now: The current time, in microseconds.

            Returns:
                The new expiry, in microseconds.
            """
            self._check_live(connection, now, lease)
            connection.execute(
                "UPDATE agents SET expires_at = ? WHERE agent_id = ?",
                (now + lifetime, lease.agent_id),
            )
            return now + lifetime

        expires_at = await self._run(operation)
        return replace(lease, expires_at=_from_micros(expires_at))

    async def complete(self, lease: Lease) -> None:
        """End a handled lease, dropping its events.

        Events enqueued during the lease stay pending.

        Args:
            lease: The lease to end.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
        """

        def operation(connection: sqlite3.Connection, now: int) -> None:
            """Drop the lease's events and clear it.

            Args:
                connection: The connection, inside a transaction.
                now: The current time, in microseconds.
            """
            self._check_live(connection, now, lease)
            connection.execute(
                "DELETE FROM events WHERE agent_id = ? AND leased = ?", (lease.agent_id, LEASED)
            )
            self._clear_lease(connection, lease.agent_id)

        await self._run(operation)

    async def absorb(self, lease: Lease) -> Wake | None:
        """Move the agent's claimable pending events under its live lease.

        Only a pending wake whose `not_before` has passed is taken, so a deferred re-wake
        or a shaped wake keeps its time, and only backed-off events whose `retry_at` has
        passed. An event whose key the lease already holds with
        the same or a more specific reason is merged without being handed out again. A
        re-wake not yet due stays pending until its due time, as `split_due` decides.

        Args:
            lease: The live lease of the running turn.

        Returns:
            The events not yet handed to the lease, as one wake, or None if there are none.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
        """

        def operation(connection: sqlite3.Connection, now: int) -> list[bytes]:
            """Move the pending events under the lease.

            Args:
                connection: The connection, inside a transaction.
                now: The current time, in microseconds.

            Returns:
                The encoded events the lease did not already hold.
            """
            self._check_live(connection, now, lease)
            agent_id = lease.agent_id
            due = self._is_due(connection, agent_id, now)
            payloads = connection.execute(
                NEW_PENDING_EVENTS, (agent_id, PENDING, due, now, LEASED)
            ).fetchall()
            connection.execute(MOVE_EVENTS, (LEASED, None, agent_id, PENDING, due, now))
            connection.execute(DELETE_DUE_EVENTS, (agent_id, PENDING, due, now))
            held = self._hold_back(connection, agent_id, now)
            encoded = [cast("bytes", payload) for (payload,) in payloads]
            return [payload for payload in encoded if decode_event(payload).event_id not in held]

        payloads = await self._run(operation)
        wakes = coalesce(decode_event(payload) for payload in payloads)
        return wakes[0] if wakes else None

    async def release(self, lease: Lease, *, retry_at: datetime | None = None) -> None:
        """End a lease without handling it, returning its wake to the queue.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the wake may be claimed again, or None for now.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
        """
        retry = None if retry_at is None else _micros(retry_at)

        def operation(connection: sqlite3.Connection, now: int) -> None:
            """Requeue the lease's events.

            Args:
                connection: The connection, inside a transaction.
                now: The current time, in microseconds.
            """
            self._check_live(connection, now, lease)
            self._requeue(connection, lease.agent_id, now if retry is None else retry)

        await self._run(operation)

    async def defer(self, lease: Lease, *, retry_at: datetime) -> None:
        """End a failed lease, backing off only its own events.

        The lease's events return to the queue each carrying `retry_at`, and an event
        already pending under the same key takes it too. The agent's `not_before` is left
        alone, so events enqueued before or after stay claimable on their own time.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the lease's events may be claimed again.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
        """
        retry = _micros(retry_at)

        def operation(connection: sqlite3.Connection, now: int) -> None:
            """Return the lease's events to the queue, each backed off.

            Args:
                connection: The connection, inside a transaction.
                now: The current time, in microseconds.
            """
            self._check_live(connection, now, lease)
            agent_id = lease.agent_id
            connection.execute(
                BACK_OFF_PENDING_DUPLICATES, (retry, agent_id, PENDING, agent_id, LEASED)
            )
            connection.execute(MOVE_EVENTS, (PENDING, retry, agent_id, LEASED, True, EVERYTHING))
            connection.execute(
                "DELETE FROM events WHERE agent_id = ? AND leased = ?", (agent_id, LEASED)
            )
            self._clear_lease(connection, agent_id)

        await self._run(operation)

    async def release_stale(self, is_stale: Callable[[str], bool]) -> list[AgentId]:
        """Return the wakes of live leases whose holder is gone, without waiting for expiry.

        Each lease `is_stale` accepts is requeued as an expired one is: its events merge
        back into the agent's pending wake, claimable now, and the next claim issues a
        larger fence, so the gone holder can no longer write.

        Args:
            is_stale: Told each live lease's holder; True releases that lease.

        Returns:
            The agents whose leases were released, sorted.
        """

        def operation(connection: sqlite3.Connection, now: int) -> list[AgentId]:
            """Requeue every live lease held by a stale holder.

            Args:
                connection: The connection, inside a transaction.
                now: The current time, in microseconds.

            Returns:
                The released agents.
            """
            self._reap_expired(connection, now)
            rows = connection.execute(
                "SELECT agent_id, holder FROM agents WHERE fence IS NOT NULL ORDER BY agent_id"
            ).fetchall()
            released: list[AgentId] = []
            for agent_id, holder in cast("list[tuple[str, str | None]]", rows):
                if holder is not None and is_stale(holder):
                    self._requeue(connection, agent_id, now)
                    released.append(AgentId(agent_id))
            return released

        return await self._run(operation)

    async def snapshot(self) -> list[QueueEntry]:
        """Read every agent's pending wake and live lease without changing anything.

        A lease past its expiry is reported as not held, as the next claim would find it.

        Returns:
            One entry per agent the queue has seen, sorted by agent ID.
        """

        def operation(connection: sqlite3.Connection, now: int) -> list[QueueEntry]:
            """Read the agents and count their events.

            Args:
                connection: The connection, inside a transaction.
                now: The current time, in microseconds.

            Returns:
                The entries.
            """
            entries: list[QueueEntry] = []
            for row in connection.execute(SNAPSHOT).fetchall():
                agent_id, not_before, holder, expires_at, pending, leased = cast(
                    "tuple[str, int, str | None, int | None, int, int]", tuple(row)
                )
                live = expires_at is not None and expires_at > now
                entries.append(
                    QueueEntry(
                        agent_id=AgentId(agent_id),
                        pending_events=pending,
                        leased_events=leased if live else 0,
                        not_before=_from_micros(not_before) if pending else None,
                        holder=holder if live else None,
                        expires_at=_from_micros(expires_at) if live and expires_at else None,
                    )
                )
            return entries

        return await self._run(operation)

    async def record_hold(self, agent_id: AgentId, until: datetime, hold: Hold) -> None:
        """Record why an agent's wake was pushed back, replacing the reason kept before.

        Args:
            agent_id: The agent whose wake was released.
            until: The `retry_at` it was released with.
            hold: Why.
        """
        values = (agent_id, _micros(until), hold.kind.value, hold.attempt, hold.detail)

        def operation(connection: sqlite3.Connection, now: int) -> None:
            """Store the reason.

            Args:
                connection: The connection, inside a transaction.
                now: The current time, in microseconds.
            """
            connection.execute(
                "INSERT OR REPLACE INTO holds VALUES (?, ?, ?, ?, ?, ?)", (*values, now)
            )

        await self._run(operation)

    async def held(self) -> list[HeldWake]:
        """Read every pending wake that may not be claimed yet, and why.

        A recorded reason is used while the time it was recorded with is still the wake's
        `not_before`. Otherwise a wake of nothing but timed re-wakes is a scheduled
        re-wake, and anything else is deferred.

        Returns:
            One entry per held agent, sorted by agent ID.
        """

        def operation(connection: sqlite3.Connection, now: int) -> list[HeldWake]:
            """Read the held agents and their reasons.

            Args:
                connection: The connection, inside a transaction.
                now: The current time, in microseconds.

            Returns:
                The held wakes.
            """
            held: list[HeldWake] = []
            for row in connection.execute(HELD, (now,)).fetchall():
                agent_id, not_before, recorded_at, kind, attempt, detail, pending = cast(
                    "tuple[str, int, int | None, str | None, int | None, str | None, int]",
                    tuple(row),
                )
                if recorded_at == not_before and kind is not None:
                    hold = Hold(HoldKind(kind), attempt, detail or "")
                else:
                    wake = self._stored_wake(connection, agent_id, PENDING)
                    rewake = wake is not None and is_rewake_only(wake)
                    hold = Hold(HoldKind.REWAKE if rewake else HoldKind.DEFERRED)
                held.append(HeldWake(AgentId(agent_id), _from_micros(not_before), pending, hold))
            return held

        return await self._run(operation)

    async def clear_hold(self, agent_id: AgentId) -> datetime | None:
        """Make an agent's held pending wake claimable now and forget why it was held.

        Args:
            agent_id: The agent.

        Returns:
            The `not_before` the wake was held until, or None if it was not held.
        """

        def operation(connection: sqlite3.Connection, now: int) -> int | None:
            """Move the pending wake's time to now.

            Args:
                connection: The connection, inside a transaction.
                now: The current time, in microseconds.

            Returns:
                The time it was held until, or None.
            """
            connection.execute("DELETE FROM holds WHERE agent_id = ?", (agent_id,))
            row = connection.execute(
                "SELECT not_before FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            if row is None or cast("int", row[0]) <= now:
                return None
            connection.execute(
                "UPDATE agents SET not_before = ? WHERE agent_id = ?", (now, agent_id)
            )
            return cast("int", row[0])

        until = await self._run(operation)
        return None if until is None else _from_micros(until)
