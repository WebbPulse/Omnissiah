"""A `FootprintStore` kept in one SQLite database, so learned footprints outlive the process.

The database lives at `<data_dir>/footprints.sqlite3` in WAL mode. `footprints` holds one
row per scope, repository and normalized path. Repositories are matched
case-insensitively, as GitHub matches them.
"""

from __future__ import annotations

import asyncio
import threading
from typing import TYPE_CHECKING

from omnissiah.core.manifest import normalize_path
from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

DATABASE_NAME = "footprints.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS footprints (
    scope_id TEXT NOT NULL,
    repo_key TEXT NOT NULL,
    repo TEXT NOT NULL,
    path TEXT NOT NULL,
    PRIMARY KEY (scope_id, repo_key, path)
) STRICT;
"""
INSERT_PATH = """
INSERT OR IGNORE INTO footprints (scope_id, repo_key, repo, path) VALUES (?, ?, ?, ?)
"""
SELECT_REPO = "SELECT scope_id, path FROM footprints WHERE repo_key = ? ORDER BY scope_id, path"


class SqliteFootprintStore:
    """A `FootprintStore` backed by a SQLite database in the local data directory."""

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

    async def record(self, scope_id: str, repo: str, paths: Iterable[str]) -> None:
        """Add paths to a scope's footprint in one repository, keeping what it held.

        Args:
            scope_id: The project scope the paths were changed for.
            repo: The repository as `owner/name`, matched case-insensitively.
            paths: Repository-relative paths, normalized before they are kept.
        """
        rows = [
            (scope_id, repo.casefold(), repo, normalized)
            for normalized in sorted({normalize_path(path) for path in paths})
        ]

        def operation(connection: sqlite3.Connection) -> None:
            """Write the rows.

            Args:
                connection: The connection.
            """
            connection.executemany(INSERT_PATH, rows)

        await asyncio.to_thread(self._call, operation)

    async def footprints(self, repo: str) -> Mapping[str, frozenset[str]]:
        """Read every scope's footprint in one repository.

        Args:
            repo: The repository as `owner/name`, matched case-insensitively.

        Returns:
            Each scope id with a footprint there, mapped to its normalized paths.
        """

        def operation(connection: sqlite3.Connection) -> list[tuple[str, str]]:
            """Read the rows.

            Args:
                connection: The connection.

            Returns:
                Each scope id and path.
            """
            return connection.execute(SELECT_REPO, (repo.casefold(),)).fetchall()

        found: dict[str, set[str]] = {}
        for scope_id, path in await asyncio.to_thread(self._call, operation):
            found.setdefault(scope_id, set()).add(path)
        return {scope_id: frozenset(paths) for scope_id, paths in found.items()}
