"""A `WatchStore` kept in one SQLite database, so SMEs' interest watches outlive the process.

The database lives at `<data_dir>/watches.sqlite3` in WAL mode, next to the footprints.
`watches` holds one row per SME, kind, pattern and repository, so adding a watch an SME
already keeps returns the one it has. Repositories are matched case-insensitively.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from omnissiah.core.models import AgentId
from omnissiah.core.watches import Watch, WatchKind
from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from omnissiah.core.watches import WatchDraft

DATABASE_NAME = "watches.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS watches (
    watch_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    pattern TEXT NOT NULL,
    repo_key TEXT NOT NULL,
    repo TEXT,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (agent_id, kind, pattern, repo_key)
) STRICT;
"""
COLUMNS = "watch_id, agent_id, kind, pattern, repo, reason, created_at"
INSERT_WATCH = """
INSERT OR IGNORE INTO watches
    (watch_id, agent_id, kind, pattern, repo, reason, created_at, repo_key)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
"""
SELECT_SAME = """
SELECT watch_id, agent_id, kind, pattern, repo, reason, created_at FROM watches
WHERE agent_id = ? AND kind = ? AND pattern = ? AND repo_key = ?
"""
DELETE_WATCH = "DELETE FROM watches WHERE agent_id = ? AND watch_id = ?"
SELECT_ALL = """
SELECT watch_id, agent_id, kind, pattern, repo, reason, created_at FROM watches
ORDER BY created_at, watch_id
"""
SELECT_AGENT = """
SELECT watch_id, agent_id, kind, pattern, repo, reason, created_at FROM watches
WHERE agent_id = ? ORDER BY created_at, watch_id
"""

type _Row = tuple[str, str, str, str, str | None, str, str]


def _watch(row: _Row) -> Watch:
    """Turn a row into a watch.

    Args:
        row: The row's columns, in `COLUMNS` order.

    Returns:
        The watch.
    """
    watch_id, agent_id, kind, pattern, repo, reason, created_at = row
    return Watch(
        watch_id=watch_id,
        agent_id=AgentId(agent_id),
        kind=WatchKind(kind),
        pattern=pattern,
        repo=repo,
        reason=reason,
        created_at=datetime.fromisoformat(created_at),
    )


class SqliteWatchStore:
    """A `WatchStore` backed by a SQLite database in the local data directory."""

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

    async def add(self, agent_id: AgentId, draft: WatchDraft, at: datetime) -> Watch:
        """Add a watch for an SME, or return the same watch it already keeps.

        Args:
            agent_id: The SME that keeps the watch.
            draft: The watch, already normalized.
            at: When it is added.

        Returns:
            The stored watch.
        """
        repo_key = draft.repo.casefold() if draft.repo else ""
        row = (
            uuid.uuid4().hex[:12],
            agent_id,
            draft.kind.value,
            draft.pattern,
            draft.repo,
            draft.reason,
            at.isoformat(),
            repo_key,
        )
        same = (agent_id, draft.kind.value, draft.pattern, repo_key)

        def operation(connection: sqlite3.Connection) -> _Row:
            """Insert the row unless the SME keeps the same watch, then read it.

            Args:
                connection: The connection.

            Returns:
                The stored row.
            """
            connection.execute(INSERT_WATCH, row)
            return connection.execute(SELECT_SAME, same).fetchone()

        return _watch(await asyncio.to_thread(self._call, operation))

    async def remove(self, agent_id: AgentId, watch_id: str) -> bool:
        """Remove one of an SME's watches.

        Args:
            agent_id: The SME that keeps the watch.
            watch_id: The watch's identifier.

        Returns:
            True if the SME kept such a watch and it is gone.
        """

        def operation(connection: sqlite3.Connection) -> int:
            """Delete the row.

            Args:
                connection: The connection.

            Returns:
                How many rows were deleted.
            """
            return connection.execute(DELETE_WATCH, (agent_id, watch_id)).rowcount

        return await asyncio.to_thread(self._call, operation) > 0

    async def watches(self, agent_id: AgentId | None = None) -> Sequence[Watch]:
        """List watches, oldest first.

        Args:
            agent_id: Only this SME's watches, or None for every SME's.

        Returns:
            The watches.
        """

        def operation(connection: sqlite3.Connection) -> list[_Row]:
            """Read the rows.

            Args:
                connection: The connection.

            Returns:
                The rows.
            """
            if agent_id is None:
                return connection.execute(SELECT_ALL).fetchall()
            return connection.execute(SELECT_AGENT, (agent_id,)).fetchall()

        return [_watch(row) for row in await asyncio.to_thread(self._call, operation)]
