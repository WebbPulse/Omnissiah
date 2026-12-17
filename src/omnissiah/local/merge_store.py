"""A `MergeLedger` kept in one SQLite database, so deferrals and merge stops outlive the process.

The database lives at `<data_dir>/merges.sqlite3` in WAL mode. `waits` holds one row per
SME and deferred pull request, with the pull requests it waits on as comma-separated
numbers and when it was deferred as microseconds since the Unix epoch. `halts` holds one
row per repository where merging stopped. Repositories are matched case-insensitively, as
GitHub matches them.

The merge lock is an `asyncio.Lock` per repository, so it serializes merges within this
process, which in local mode is every SME.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from omnissiah.core.merging import HaltKind, MergeHalt, MergeWait
from omnissiah.core.models import AgentId, IssueKey
from omnissiah.local.sqlite_open import open_database, open_reader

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
    kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    base_ref TEXT NOT NULL,
    pull_request INTEGER NOT NULL,
    issue TEXT NOT NULL,
    merge_sha TEXT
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
DELETE_WAIT = """
DELETE FROM waits WHERE agent_id = ? AND repo_key = ? AND number = ? AND deferred_at = ?
"""
UPSERT_HALT = """
INSERT INTO halts (repo_key, kind, reason, base_ref, pull_request, issue, merge_sha)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (repo_key) DO UPDATE SET
    kind = excluded.kind,
    reason = excluded.reason,
    base_ref = excluded.base_ref,
    pull_request = excluded.pull_request,
    issue = excluded.issue,
    merge_sha = excluded.merge_sha
"""
SELECT_HALT = """
SELECT kind, reason, base_ref, pull_request, issue, merge_sha FROM halts WHERE repo_key = ?
"""
SELECT_HALTS = """
SELECT repo_key, kind, reason, base_ref, pull_request, issue, merge_sha FROM halts
ORDER BY repo_key
"""
DELETE_HALT_OF_KIND = "DELETE FROM halts WHERE repo_key = ? AND kind = ?"


class HaltNotClearableError(ValueError):
    """A merge stop of a kind that may not be cleared by hand."""


def read_halts(data_dir: Path) -> list[tuple[str, MergeHalt]]:
    """Read every stop on merging without writing, creating or migrating the database.

    Args:
        data_dir: The local-mode data directory.

    Returns:
        Each stopped repository, as its case-folded `owner/name`, with its stop, by name.
    """
    connection = open_reader(data_dir / DATABASE_NAME, SCHEMA)
    try:
        rows: list[tuple[object, ...]] = connection.execute(SELECT_HALTS).fetchall()
    finally:
        connection.close()
    return [(str(row[0]), _halt(row[1:])) for row in rows]


def _microseconds(at: datetime) -> int:
    """Count the microseconds from the Unix epoch to a time.

    Args:
        at: A timezone-aware time.

    Returns:
        The microseconds since the epoch.
    """
    return (at - UNIX_EPOCH) // MICROSECOND


def _wait(row: tuple[object, ...]) -> MergeWait:
    """Read a stored deferral.

    Args:
        row: The `waits` row, as `SELECT_WAITS` orders its columns.

    Returns:
        The deferral.

    Raises:
        ValueError: If the row does not hold a deferral.
    """
    match row:
        case (
            str(agent_id),
            str(repo),
            int(number),
            str(waiting_for),
            str(reason),
            int(deferred_at),
            str() | None as issue,
        ):
            return MergeWait(
                agent_id=AgentId(agent_id),
                repo=repo,
                number=number,
                waiting_for=tuple(int(blocker) for blocker in waiting_for.split(",") if blocker),
                reason=reason,
                deferred_at=UNIX_EPOCH + deferred_at * MICROSECOND,
                issue=None if issue is None else IssueKey(issue),
            )
        case _:
            msg = f"malformed merge wait row: {row!r}"
            raise ValueError(msg)


def _halt(row: tuple[object, ...]) -> MergeHalt:
    """Read a stored stop on merging.

    Args:
        row: The `halts` row, as `SELECT_HALT` orders its columns.

    Returns:
        The stop.

    Raises:
        ValueError: If the row does not hold a stop.
    """
    match row:
        case (
            str(kind),
            str(reason),
            str(base_ref),
            int(pull_request),
            str(issue),
            str() | None as sha,
        ):
            return MergeHalt(
                kind=HaltKind(kind),
                reason=reason,
                base_ref=base_ref,
                pull_request=pull_request,
                issue=IssueKey(issue),
                merge_sha=sha,
            )
        case _:
            msg = f"malformed merge halt row: {row!r}"
            raise ValueError(msg)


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
        self._merge_locks: dict[str, asyncio.Lock] = {}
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

    def lock(self, repo: str) -> asyncio.Lock:
        """Hold a repository's merge lock, so only one merge there runs at a time.

        Args:
            repo: The repository as `owner/name`, matched case-insensitively.

        Returns:
            The repository's lock, to use with `async with`.
        """
        return self._merge_locks.setdefault(repo.casefold(), asyncio.Lock())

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
            ",".join(str(blocker) for blocker in wait.waiting_for),
            wait.reason,
            _microseconds(wait.deferred_at),
            wait.issue,
        )

        def operation(connection: sqlite3.Connection) -> None:
            """Write the row.

            Args:
                connection: The connection.
            """
            connection.execute(UPSERT_WAIT, values)

        await asyncio.to_thread(self._call, operation)

    async def waiting_on(self, repo: str, merged: int) -> Sequence[MergeWait]:
        """Read every wait on a pull request, without dropping any.

        Args:
            repo: The repository as `owner/name`.
            merged: The pull request that merged or closed.

        Returns:
            The waits, oldest first.
        """

        def operation(connection: sqlite3.Connection) -> list[MergeWait]:
            """Read the waits.

            Args:
                connection: The connection.

            Returns:
                The waits on the pull request.
            """
            rows: list[tuple[object, ...]] = connection.execute(
                SELECT_WAITS, (repo.casefold(),)
            ).fetchall()
            return [wait for wait in map(_wait, rows) if merged in wait.waiting_for]

        return await asyncio.to_thread(self._call, operation)

    async def forget(self, waits: Sequence[MergeWait]) -> None:
        """Drop waits whose wakes were delivered. A wait deferred again since is kept.

        Args:
            waits: The waits, as `waiting_on` returned them.
        """
        rows = [
            (wait.agent_id, wait.repo.casefold(), wait.number, _microseconds(wait.deferred_at))
            for wait in waits
        ]

        def operation(connection: sqlite3.Connection) -> None:
            """Delete the rows.

            Args:
                connection: The connection.
            """
            connection.executemany(DELETE_WAIT, rows)

        await asyncio.to_thread(self._call, operation)

    async def halt(self, repo: str, halt: MergeHalt) -> None:
        """Stop every SME merging in a repository, replacing any earlier stop.

        Args:
            repo: The repository as `owner/name`.
            halt: Why and after which merge.
        """
        values = (
            repo.casefold(),
            halt.kind.value,
            halt.reason,
            halt.base_ref,
            halt.pull_request,
            halt.issue,
            halt.merge_sha,
        )

        def operation(connection: sqlite3.Connection) -> None:
            """Write the row.

            Args:
                connection: The connection.
            """
            connection.execute(UPSERT_HALT, values)

        await asyncio.to_thread(self._call, operation)

    async def halted(self, repo: str) -> MergeHalt | None:
        """Tell whether merging in a repository has stopped.

        Args:
            repo: The repository as `owner/name`.

        Returns:
            The stop, or None when merging may go on.
        """

        def operation(connection: sqlite3.Connection) -> MergeHalt | None:
            """Read the row.

            Args:
                connection: The connection.

            Returns:
                The stop, or None.
            """
            row: tuple[object, ...] | None = connection.execute(
                SELECT_HALT, (repo.casefold(),)
            ).fetchone()
            return None if row is None else _halt(row)

        return await asyncio.to_thread(self._call, operation)

    async def clear(self, repo: str) -> bool:
        """Let SMEs merge in a repository again.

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

    async def clear_unverified(self, repo: str) -> MergeHalt:
        """Let SMEs merge in a repository again, only if its merges stopped unverified.

        A stop for a merge known to bypass a ruleset stays, since clearing it by hand would
        hide a real bypass.

        Args:
            repo: The repository as `owner/name`.

        Returns:
            The stop that was cleared.

        Raises:
            KeyError: If merging in the repository has not stopped.
            HaltNotClearableError: If the stop is not of kind `unverified`.
        """

        def operation(connection: sqlite3.Connection) -> MergeHalt | None:
            """Read the row, then delete it only while it is still unverified.

            Args:
                connection: The connection.

            Returns:
                The stop, or None.
            """
            row: tuple[object, ...] | None = connection.execute(
                SELECT_HALT, (repo.casefold(),)
            ).fetchone()
            if row is None:
                return None
            halt = _halt(row)
            if halt.kind is HaltKind.UNVERIFIED:
                connection.execute(DELETE_HALT_OF_KIND, (repo.casefold(), halt.kind.value))
            return halt

        halt = await asyncio.to_thread(self._call, operation)
        if halt is None:
            raise KeyError(repo)
        if halt.kind is not HaltKind.UNVERIFIED:
            msg = (
                f"merging in {repo} stopped as {halt.kind.value}, not unverified; only an "
                "unverified stop may be cleared by hand"
            )
            raise HaltNotClearableError(msg)
        return halt
