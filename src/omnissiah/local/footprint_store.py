"""A `FootprintStore` kept in one SQLite database, so learned footprints outlive the process.

The database lives at `<data_dir>/footprints.sqlite3` in WAL mode. `footprints` holds one
row per scope, repository and normalized path, with when a linked pull request last
touched it. Footprints age: a path no linked pull request of the scope touched within
`max_age` is no longer read and is pruned at the next write, so paths a project stopped
touching drop off. Repositories are matched case-insensitively, as GitHub matches them.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from omnissiah.core.manifest import normalize_path
from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

DATABASE_NAME: Final = "footprints.sqlite3"
FOOTPRINT_MAX_AGE: Final = timedelta(days=90)
UNIX_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND: Final = timedelta(microseconds=1)

SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS footprints (
    scope_id TEXT NOT NULL,
    repo_key TEXT NOT NULL,
    repo TEXT NOT NULL,
    path TEXT NOT NULL,
    seen_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (scope_id, repo_key, path)
) STRICT;
"""
COLUMNS: Final = "SELECT name FROM pragma_table_info('footprints')"
ADD_SEEN_AT: Final = "ALTER TABLE footprints ADD COLUMN seen_at INTEGER NOT NULL DEFAULT 0"
STAMP_UNSEEN: Final = "UPDATE footprints SET seen_at = ? WHERE seen_at = 0"
UPSERT_PATH: Final = """
INSERT INTO footprints (scope_id, repo_key, repo, path, seen_at) VALUES (?, ?, ?, ?, ?)
ON CONFLICT (scope_id, repo_key, path)
DO UPDATE SET repo = excluded.repo, seen_at = excluded.seen_at
"""
PRUNE: Final = "DELETE FROM footprints WHERE seen_at < ?"
SELECT_REPO: Final = """
SELECT scope_id, path FROM footprints WHERE repo_key = ? AND seen_at >= ? ORDER BY scope_id, path
"""


def _micros(moment: datetime) -> int:
    """Convert a timezone-aware moment to microseconds since the Unix epoch.

    Args:
        moment: The moment.

    Returns:
        The microseconds.
    """
    return (moment - UNIX_EPOCH) // MICROSECOND


class SqliteFootprintStore:
    """A `FootprintStore` backed by a SQLite database in the local data directory."""

    def __init__(
        self,
        data_dir: Path,
        clock: Callable[[], datetime] | None = None,
        max_age: timedelta = FOOTPRINT_MAX_AGE,
    ) -> None:
        """Open or create the store's database under a data directory.

        Paths stored before footprints aged are stamped as touched now, so they get a full
        `max_age` before they drop off.

        Args:
            data_dir: The local-mode data directory. It is created if it does not exist.
            clock: Returns the current time; the system clock when None.
            max_age: How long a path stays in a footprint after a linked pull request
                last touched it.
        """
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / DATABASE_NAME
        self._clock = clock or (lambda: datetime.now(UTC))
        self._max_age = max_age
        self._lock = threading.Lock()
        self._connection = open_database(self.path)
        self._connection.executescript(SCHEMA)
        columns = {str(row[0]) for row in self._connection.execute(COLUMNS).fetchall()}
        if "seen_at" not in columns:
            self._connection.execute(ADD_SEEN_AT)
        self._connection.execute(STAMP_UNSEEN, (_micros(self._clock()),))

    def _cutoff(self) -> int:
        """Find the oldest touch a path may have and still be read.

        Returns:
            The cutoff, in microseconds since the Unix epoch.
        """
        return _micros(self._clock() - self._max_age)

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
        """Add paths to a scope's footprint in one repository, marking them touched now.

        Paths of any footprint that aged past `max_age` are pruned in the same write.

        Args:
            scope_id: The project scope the paths were changed for.
            repo: The repository as `owner/name`, matched case-insensitively.
            paths: Repository-relative paths, normalized before they are kept.
        """
        seen = _micros(self._clock())
        cutoff = self._cutoff()
        rows = [
            (scope_id, repo.casefold(), repo, normalized, seen)
            for normalized in sorted({normalize_path(path) for path in paths})
        ]

        def operation(connection: sqlite3.Connection) -> None:
            """Write the rows and prune aged ones.

            Args:
                connection: The connection.
            """
            connection.executemany(UPSERT_PATH, rows)
            connection.execute(PRUNE, (cutoff,))

        await asyncio.to_thread(self._call, operation)

    async def footprints(self, repo: str) -> Mapping[str, frozenset[str]]:
        """Read every scope's footprint in one repository.

        Args:
            repo: The repository as `owner/name`, matched case-insensitively.

        Returns:
            Each scope id with a footprint there, mapped to its normalized paths touched
            within `max_age`.
        """
        cutoff = self._cutoff()

        def operation(connection: sqlite3.Connection) -> list[tuple[str, str]]:
            """Read the rows.

            Args:
                connection: The connection.

            Returns:
                Each scope id and path.
            """
            return connection.execute(SELECT_REPO, (repo.casefold(), cutoff)).fetchall()

        found: dict[str, set[str]] = {}
        for scope_id, path in await asyncio.to_thread(self._call, operation):
            found.setdefault(scope_id, set()).add(path)
        return {scope_id: frozenset(paths) for scope_id, paths in found.items()}
