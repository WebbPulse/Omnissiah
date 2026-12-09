"""A `TrafficStore` kept in one SQLite database, so traffic shaping outlives the process.

The database lives at `<data_dir>/traffic.sqlite3` in WAL mode, with one row per agent:
when its current burst started, when its wakes within the rolling hour started, and when
a turn of it last stopped at its per-turn limit, each as microseconds since the Unix
epoch. A database from before the last column existed gains it on open.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

from omnissiah.core.traffic import TrafficState
from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable
    from pathlib import Path

    from omnissiah.core.models import AgentId

DATABASE_NAME = "traffic.sqlite3"
UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND = timedelta(microseconds=1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS traffic (
    agent_id TEXT PRIMARY KEY,
    burst_started_at INTEGER,
    recent_wakes TEXT NOT NULL,
    last_capped_at INTEGER
) STRICT;
"""
ADD_LAST_CAPPED = "ALTER TABLE traffic ADD COLUMN last_capped_at INTEGER"
UPSERT = """
INSERT INTO traffic (agent_id, burst_started_at, recent_wakes, last_capped_at)
VALUES (?, ?, ?, ?)
ON CONFLICT (agent_id) DO UPDATE SET
    burst_started_at = excluded.burst_started_at,
    recent_wakes = excluded.recent_wakes,
    last_capped_at = excluded.last_capped_at
"""


def _micros(moment: datetime) -> int:
    """Turn an aware datetime into whole microseconds since the Unix epoch.

    Args:
        moment: The time, which must carry a time zone.

    Returns:
        The time as an integer.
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


class SqliteTrafficStore:
    """A `TrafficStore` backed by a SQLite database in the local data directory."""

    def __init__(self, data_dir: Path) -> None:
        """Open or create the store's database under a data directory.

        Args:
            data_dir: The local-mode data directory. It is created if it does not exist.
        """
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / DATABASE_NAME
        self._lock = threading.Lock()
        self._connection = open_database(self.path)
        self._connection.executescript(SCHEMA)
        columns = {row[1] for row in self._connection.execute("PRAGMA table_info(traffic)")}
        if "last_capped_at" not in columns:
            self._connection.execute(ADD_LAST_CAPPED)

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

    async def load(self, agent_id: AgentId) -> TrafficState:
        """Read an agent's state.

        Args:
            agent_id: The agent.

        Returns:
            The stored state, or a fresh `TrafficState` if none was saved.
        """

        def operation(connection: sqlite3.Connection) -> tuple[int | None, str, int | None] | None:
            """Read the agent's row.

            Args:
                connection: The connection.

            Returns:
                The burst start, the encoded wake starts and the last capped turn, or None
                if there is no row.
            """
            row = connection.execute(
                "SELECT burst_started_at, recent_wakes, last_capped_at FROM traffic"
                " WHERE agent_id = ?",
                (agent_id,),
            ).fetchone()
            return cast("tuple[int | None, str, int | None] | None", row)

        row = await asyncio.to_thread(self._call, operation)
        if row is None:
            return TrafficState()
        burst, wakes, capped = row
        return TrafficState(
            burst_started_at=None if burst is None else _from_micros(burst),
            recent_wakes=tuple(_from_micros(int(t)) for t in cast("list[int]", json.loads(wakes))),
            last_capped_at=None if capped is None else _from_micros(capped),
        )

    async def save(self, agent_id: AgentId, state: TrafficState) -> None:
        """Store an agent's state, replacing the old one.

        Args:
            agent_id: The agent.
            state: The state.
        """
        burst = state.burst_started_at
        capped = state.last_capped_at
        values = (
            agent_id,
            None if burst is None else _micros(burst),
            json.dumps([_micros(t) for t in state.recent_wakes]),
            None if capped is None else _micros(capped),
        )

        def operation(connection: sqlite3.Connection) -> None:
            """Write the agent's row.

            Args:
                connection: The connection.
            """
            connection.execute(UPSERT, values)

        await asyncio.to_thread(self._call, operation)
