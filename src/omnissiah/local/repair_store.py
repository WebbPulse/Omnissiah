"""A `RepairLedger` kept in one SQLite database, so repair attempts outlive the process.

The database lives at `<data_dir>/repairs.sqlite3` in WAL mode, with one row per SME,
pull request and repair kind, holding how many attempts the SME has made.
"""

from __future__ import annotations

import asyncio
import threading
from typing import TYPE_CHECKING

from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

    from omnissiah.core.models import AgentId
    from omnissiah.core.repair import Repair, RepairKind

DATABASE_NAME = "repairs.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS repair_attempts (
    agent_id TEXT NOT NULL,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    kind TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    PRIMARY KEY (agent_id, repo, number, kind)
) STRICT;
"""
UPSERT = """
INSERT INTO repair_attempts (agent_id, repo, number, kind, attempts) VALUES (?, ?, ?, ?, 1)
ON CONFLICT (agent_id, repo, number, kind) DO UPDATE SET attempts = attempts + 1
RETURNING attempts
"""
ATTEMPTS = """
SELECT repo, number, MAX(attempts) FROM repair_attempts WHERE agent_id = ? GROUP BY repo, number
"""
DELETE = "DELETE FROM repair_attempts WHERE agent_id = ? AND repo = ? AND number = ? AND kind = ?"


class SqliteRepairLedger:
    """A `RepairLedger` backed by a SQLite database in the local data directory."""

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

    async def record(self, agent_id: AgentId, repair: Repair) -> int:
        """Count one more attempt at a repair.

        Args:
            agent_id: The SME.
            repair: The repair.

        Returns:
            The attempts at this kind of repair on the pull request, this one included.
        """
        values = (agent_id, repair.repo.casefold(), repair.number, repair.kind.value)

        def operation(connection: sqlite3.Connection) -> int:
            """Increment the row.

            Args:
                connection: The connection.

            Returns:
                The new count.
            """
            row = connection.execute(UPSERT, values).fetchone()
            return int(row[0])

        return await asyncio.to_thread(self._call, operation)

    async def clear(
        self, agent_id: AgentId, repo: str, number: int, kinds: Iterable[RepairKind]
    ) -> None:
        """Forget the attempts at some kinds of repair on a pull request.

        Args:
            agent_id: The SME.
            repo: The repository, as `owner/name`.
            number: The pull request number.
            kinds: The repair kinds to forget.
        """
        rows = [(agent_id, repo.casefold(), number, kind.value) for kind in kinds]

        def operation(connection: sqlite3.Connection) -> None:
            """Delete the rows.

            Args:
                connection: The connection.
            """
            connection.executemany(DELETE, rows)

        await asyncio.to_thread(self._call, operation)

    async def attempts(self, agent_id: AgentId) -> Mapping[tuple[str, int], int]:
        """Read the attempts an SME has made on each pull request.

        Args:
            agent_id: The SME.

        Returns:
            The highest count among the repair kinds on each pull request, by repository
            (case-folded) and number.
        """

        def operation(connection: sqlite3.Connection) -> dict[tuple[str, int], int]:
            """Read the rows.

            Args:
                connection: The connection.

            Returns:
                The counts.
            """
            rows = connection.execute(ATTEMPTS, (agent_id,)).fetchall()
            return {(str(repo), int(number)): int(count) for repo, number, count in rows}

        return await asyncio.to_thread(self._call, operation)
