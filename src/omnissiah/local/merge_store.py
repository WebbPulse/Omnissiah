"""A `MergeLedger` kept in one SQLite database, so deferrals and merge stops outlive the process.

The database lives at `<data_dir>/merges.sqlite3` in WAL mode. `waits` holds one row per
SME and deferred pull request, with the pull requests it waits on as a JSON array and
when it was deferred as microseconds since the Unix epoch. `halts` holds one row per
repository where merging stopped. Repositories are matched case-insensitively, as GitHub
matches them.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

from omnissiah.core.merging import MergeWait
from omnissiah.core.models import AgentId, IssueKey
from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Sequence
    from pathlib import Path

DATABASE_NAME = "merges.sqlite3"
UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND = timedelta(microseconds=1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS waits (
    agent_id TEXT NOT NULL,
    repo_key TEXT NOT NULL,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    waiting_for TEXT NOT NULL,
    reason TEXT NOT NULL,
    deferred_at INTEGER NOT NULL,
    issue TEXT,
    PRIMARY KEY (agent_id, repo_key, number)
) STRICT;
CREATE TABLE IF NOT EXISTS halts (
    repo_key TEXT PRIMARY KEY,
    reason TEXT NOT NULL
) STRICT;
"""
UPSERT_WAIT = """
INSERT INTO waits (agent_id, repo_key, repo, number, waiting_for, reason, deferred_at, issue)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (agent_id, repo_key, number) DO UPDATE SET
    repo = excluded.repo,
    waiting_for = excluded.waiting_for,
    reason = excluded.reason,
    deferred_at = excluded.deferred_at,
    issue = excluded.issue
"""
SELECT_WAITS = """
SELECT agent_id, repo, number, waiting_for, reason, deferred_at, issue
FROM waits WHERE repo_key = ? ORDER BY deferred_at, agent_id, number
"""

type _WaitRow = tuple[str, str, int, str, str, int, str | None]


def _wait(row: _WaitRow) -> MergeWait:
    """Read a stored deferral.

    Args:
        row: The `waits` row, as `SELECT_WAITS` orders its columns.

    Returns:
        The deferral.
    """
    agent_id, repo, number, waiting_for, reason, deferred_at, issue = row
    numbers = cast("list[int]", json.loads(waiting_for))
    return MergeWait(
        agent_id=AgentId(agent_id),
        repo=repo,
        number=number,
        waiting_for=tuple(numbers),
        reason=reason,
        deferred_at=UNIX_EPOCH + deferred_at * MICROSECOND,
        issue=None if issue is None else IssueKey(issue),
    )


class SqliteMergeLedger:
    """A `MergeLedger` backed by a SQLite database in the local data directory."""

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

    async def defer(self, wait: MergeWait) -> None:
        """Record a deferral, replacing any earlier one for the same pull request and SME.

        Args:
            wait: The deferral.

        Raises:
            ValueError: If the deferral's time is naive.
        """
        if wait.deferred_at.tzinfo is None:
            msg = "a deferral time must be timezone-aware"
            raise ValueError(msg)
        values = (
            wait.agent_id,
            wait.repo.casefold(),
            wait.repo,
            wait.number,
            json.dumps(list(wait.waiting_for)),
            wait.reason,
            (wait.deferred_at - UNIX_EPOCH) // MICROSECOND,
            wait.issue,
        )

        def operation(connection: sqlite3.Connection) -> None:
            """Write the row.

            Args:
                connection: The connection.
            """
            connection.execute(UPSERT_WAIT, values)

        await asyncio.to_thread(self._call, operation)

    async def release(self, repo: str, merged: int) -> Sequence[MergeWait]:
        """Remove and return every wait on a pull request that merged or closed.

        Args:
            repo: The repository as `owner/name`.
            merged: The pull request that merged or closed.

        Returns:
            The released waits, oldest first.
        """
        key = repo.casefold()

        def operation(connection: sqlite3.Connection) -> list[MergeWait]:
            """Find and delete the waits, under the ledger's lock.

            Args:
                connection: The connection.

            Returns:
                The released waits.
            """
            rows = cast("list[_WaitRow]", connection.execute(SELECT_WAITS, (key,)).fetchall())
            released = [wait for wait in map(_wait, rows) if merged in wait.waiting_for]
            connection.executemany(
                "DELETE FROM waits WHERE agent_id = ? AND repo_key = ? AND number = ?",
                [(wait.agent_id, key, wait.number) for wait in released],
            )
            return released

        return await asyncio.to_thread(self._call, operation)

    async def halt(self, repo: str, reason: str) -> None:
        """Stop every SME merging in a repository until `clear` is called.

        Args:
            repo: The repository as `owner/name`.
            reason: Why merging stopped.
        """

        def operation(connection: sqlite3.Connection) -> None:
            """Write the row.

            Args:
                connection: The connection.
            """
            connection.execute(
                "INSERT INTO halts (repo_key, reason) VALUES (?, ?) "
                "ON CONFLICT (repo_key) DO UPDATE SET reason = excluded.reason",
                (repo.casefold(), reason),
            )

        await asyncio.to_thread(self._call, operation)

    async def halted(self, repo: str) -> str | None:
        """Tell whether merging in a repository has stopped.

        Args:
            repo: The repository as `owner/name`.

        Returns:
            Why it stopped, or None when merging may go on.
        """

        def operation(connection: sqlite3.Connection) -> str | None:
            """Read the row.

            Args:
                connection: The connection.

            Returns:
                The reason, or None.
            """
            row = cast(
                "tuple[str] | None",
                connection.execute(
                    "SELECT reason FROM halts WHERE repo_key = ?", (repo.casefold(),)
                ).fetchone(),
            )
            return None if row is None else row[0]

        return await asyncio.to_thread(self._call, operation)

    async def clear(self, repo: str) -> bool:
        """Let SMEs merge in a repository again, once a person has dealt with the stop.

        Args:
            repo: The repository as `owner/name`.

        Returns:
            Whether merging there had stopped.
        """

        def operation(connection: sqlite3.Connection) -> bool:
            """Delete the row.

            Args:
                connection: The connection.

            Returns:
                Whether a row was deleted.
            """
            cursor = connection.execute("DELETE FROM halts WHERE repo_key = ?", (repo.casefold(),))
            return cursor.rowcount > 0

        return await asyncio.to_thread(self._call, operation)
