"""A `TrafficStore` kept in one SQLite database, so traffic shaping outlives the process.

The database lives at `<data_dir>/traffic.sqlite3` in WAL mode, with one row per agent:
when its current burst started, and when its wakes within the rolling hour started, each
as microseconds since the Unix epoch.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

from omnissiah.core.traffic import TrafficState

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from omnissiah.core.models import AgentId

DATABASE_NAME = "traffic.sqlite3"
BUSY_TIMEOUT = timedelta(seconds=30)
UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND = timedelta(microseconds=1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS traffic (
    agent_id TEXT PRIMARY KEY,
    burst_started_at INTEGER,
    recent_wakes TEXT NOT NULL
) STRICT;
"""
UPSERT = """
INSERT INTO traffic VALUES (?, ?, ?)
ON CONFLICT (agent_id) DO UPDATE SET
    burst_started_at = excluded.burst_started_at,
    recent_wakes = excluded.recent_wakes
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
        self._connection = sqlite3.connect(
            self.path,
            timeout=BUSY_TIMEOUT.total_seconds(),
            isolation_level=None,
            check_same_thread=False,
        )
        self._connection.execute("PRAGMA journal_mode=WAL")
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

    async def load(self, agent_id: AgentId) -> TrafficState:
        """Read an agent's state.

        Args:
            agent_id: The agent.

        Returns:
            The stored state, or a fresh `TrafficState` if none was saved.
        """

        def operation(connection: sqlite3.Connection) -> tuple[int | None, str] | None:
            """Read the agent's row.

            Args:
                connection: The connection.

            Returns:
                The burst start and the encoded wake starts, or None if there is no row.
            """
            row = connection.execute(
                "SELECT burst_started_at, recent_wakes FROM traffic WHERE agent_id = ?",
                (agent_id,),
            ).fetchone()
            return cast("tuple[int | None, str] | None", row)

        row = await asyncio.to_thread(self._call, operation)
        if row is None:
            return TrafficState()
        burst, wakes = row
        return TrafficState(
            burst_started_at=None if burst is None else _from_micros(burst),
            recent_wakes=tuple(_from_micros(int(t)) for t in cast("list[int]", json.loads(wakes))),
        )

    async def save(self, agent_id: AgentId, state: TrafficState) -> None:
        """Store an agent's state, replacing the old one.

        Args:
            agent_id: The agent.
            state: The state.
        """
        burst = state.burst_started_at
        values = (
            agent_id,
            None if burst is None else _micros(burst),
            json.dumps([_micros(t) for t in state.recent_wakes]),
        )

        def operation(connection: sqlite3.Connection) -> None:
            """Write the agent's row.

            Args:
                connection: The connection.
            """
            connection.execute(UPSERT, values)

        await asyncio.to_thread(self._call, operation)
