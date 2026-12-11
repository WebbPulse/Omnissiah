"""A `SummonsLedger` kept in one SQLite database, so a summons outlives the process.

The database lives at `<data_dir>/summons.sqlite3` in WAL mode, with one row per SME and
issue it was summoned to, holding when it was first summoned as microseconds since the
Unix epoch.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from omnissiah.core.models import IssueKey
from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable
    from pathlib import Path

    from omnissiah.core.models import AgentId

DATABASE_NAME = "summons.sqlite3"
UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND = timedelta(microseconds=1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS summons (
    agent_id TEXT NOT NULL,
    issue TEXT NOT NULL,
    summoned_at INTEGER NOT NULL,
    PRIMARY KEY (agent_id, issue)
) STRICT;
"""
INSERT = """
INSERT INTO summons (agent_id, issue, summoned_at) VALUES (?, ?, ?)
ON CONFLICT (agent_id, issue) DO UPDATE SET
    summoned_at = min(summoned_at, excluded.summoned_at)
"""


class SqliteSummonsLedger:
    """A `SummonsLedger` backed by a SQLite database in the local data directory."""

    def __init__(self, data_dir: Path) -> None:
        """Open or create the ledger's database under a data directory.

        Args:
            data_dir: The local-mode data directory. It is created if it does not exist.
        """
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / DATABASE_NAME
        self._lock = threading.Lock()
        self._connection = open_database(self.path)
        self._connection.executescript(SCHEMA)

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._connection.close()

    def _call[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Run an operation while holding this ledger's thread lock.

        Args:
            operation: Called with the connection.

        Returns:
            What the operation returned.
        """
        with self._lock:
            return operation(self._connection)

    async def record(self, agent_id: AgentId, issue: IssueKey, at: datetime) -> None:
        """Remember that an SME was summoned to an issue, keeping the earliest time.

        Args:
            agent_id: The SME.
            issue: The issue.
            at: When the summons happened.

        Raises:
            ValueError: If `at` is naive.
        """
        if at.tzinfo is None:
            msg = "a summons time must be timezone-aware"
            raise ValueError(msg)
        values = (agent_id, issue, (at - UNIX_EPOCH) // MICROSECOND)

        def operation(connection: sqlite3.Connection) -> None:
            """Write the row.

            Args:
                connection: The connection.
            """
            connection.execute(INSERT, values)

        await asyncio.to_thread(self._call, operation)

    async def summoned(self, agent_id: AgentId) -> frozenset[IssueKey]:
        """Read every issue an SME was summoned to.

        Args:
            agent_id: The SME.

        Returns:
            The issues' keys.
        """

        def operation(connection: sqlite3.Connection) -> list[str]:
            """Read the SME's rows.

            Args:
                connection: The connection.

            Returns:
                The issue keys.
            """
            rows = connection.execute(
                "SELECT issue FROM summons WHERE agent_id = ?", (agent_id,)
            ).fetchall()
            return [str(row[0]) for row in rows]

        return frozenset(IssueKey(key) for key in await asyncio.to_thread(self._call, operation))
