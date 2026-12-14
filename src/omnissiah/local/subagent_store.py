"""Every SME's subagents, kept in one SQLite database so other processes can see the swarm.

Subagents run inside `omnissiah up`, but the local UI and `omnissiah status` run in other
processes. `SqliteSubagentStore`, through each pool's `SubagentRecorder`, keeps one row per
SME, repository and subagent name in `<data_dir>/subagents.sqlite3`, WAL mode, with the
subagent's status, branch, launching issue, chat asks and delegations, and the pull request
its branch was opened as. A subagent spawned again under a finished one's name takes over
its row, and its session's cost so far is kept with each change.

Subagents do not survive a restart, so `recover` marks what the last run left unfinished
as failed and drops finished subagents older than `RETENTION`. Readers decode `SELECT_ALL`
rows with `decode`, and `SwarmCounts` sums them by `SwarmState`.
"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Final, cast

from omnissiah.core.models import AgentId, IssueKey
from omnissiah.core.subagents import SubagentStatus
from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Iterable, Sequence
    from pathlib import Path

    from omnissiah.core.subagents import SubagentReport
    from omnissiah.local.subagent_launches import SubagentLaunch

DATABASE_NAME: Final = "subagents.sqlite3"
RETENTION: Final = timedelta(days=7)
RESTART_ERROR: Final = "omnissiah up stopped before the subagent finished"
UNIX_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND: Final = timedelta(microseconds=1)

SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS subagents (
    agent_id TEXT NOT NULL,
    repo_key TEXT NOT NULL,
    repo TEXT NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    branch TEXT,
    issue TEXT,
    origins TEXT NOT NULL DEFAULT '[]',
    parents TEXT NOT NULL DEFAULT '[]',
    pull_request INTEGER,
    pull_request_url TEXT,
    error TEXT,
    spawned_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    finished_at INTEGER,
    cost_micro_usd INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (agent_id, repo_key, name)
) STRICT;
CREATE INDEX IF NOT EXISTS subagents_spawned ON subagents (spawned_at);
"""
COLUMNS: Final = "SELECT name FROM pragma_table_info('subagents')"
ADD_COST: Final = "ALTER TABLE subagents ADD COLUMN cost_micro_usd INTEGER NOT NULL DEFAULT 0"
SELECT_ALL: Final = """
SELECT agent_id, repo, name, status, branch, issue, origins, parents, pull_request,
    pull_request_url, error, spawned_at, updated_at, finished_at, cost_micro_usd
FROM subagents ORDER BY spawned_at, agent_id, repo_key, name
"""
SELECT_ALL_WITHOUT_COST: Final = SELECT_ALL.replace("cost_micro_usd", "0")
SELECT_ONE: Final = """
SELECT finished_at FROM subagents WHERE agent_id = ? AND repo_key = ? AND name = ?
"""
INSERT: Final = """
INSERT INTO subagents (agent_id, repo_key, repo, name, status, branch, error, spawned_at,
    updated_at, finished_at, cost_micro_usd)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
RESPAWN: Final = """
UPDATE subagents SET repo = ?, status = ?, branch = ?, pull_request = NULL,
    pull_request_url = NULL, error = ?, spawned_at = ?, updated_at = ?, finished_at = ?,
    cost_micro_usd = ?
WHERE agent_id = ? AND repo_key = ? AND name = ?
"""
UPDATE: Final = """
UPDATE subagents SET repo = ?, status = ?, branch = COALESCE(?, branch), error = ?,
    updated_at = ?, finished_at = COALESCE(finished_at, ?),
    cost_micro_usd = MAX(cost_micro_usd, ?)
WHERE agent_id = ? AND repo_key = ? AND name = ?
"""
UPSERT_LAUNCH: Final = """
INSERT INTO subagents (agent_id, repo_key, repo, name, status, issue, origins, parents,
    spawned_at, updated_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (agent_id, repo_key, name) DO UPDATE SET issue = excluded.issue,
    origins = excluded.origins, parents = excluded.parents
"""
LINK: Final = """
UPDATE subagents SET pull_request = ?, pull_request_url = ?, updated_at = ?
WHERE agent_id = ? AND repo_key = ? AND name = ?
"""
ABANDON: Final = """
UPDATE subagents SET status = ?, error = COALESCE(error, ?), updated_at = ?, finished_at = ?
WHERE finished_at IS NULL
"""
PRUNE: Final = "DELETE FROM subagents WHERE finished_at IS NOT NULL AND finished_at < ?"


class SwarmState(StrEnum):
    """A subagent's status, folded into the four states the swarm is counted by.

    Attributes:
        QUEUED: Waiting for a slot.
        RUNNING: Working or verifying.
        FINISHED: Done, or stopped by its SME.
        FAILED: Crashed, errored, or left unverified.
    """

    QUEUED = "queued"
    RUNNING = "running"
    FINISHED = "finished"
    FAILED = "failed"


SWARM_STATES: Final[dict[SubagentStatus, SwarmState]] = {
    SubagentStatus.QUEUED: SwarmState.QUEUED,
    SubagentStatus.RUNNING: SwarmState.RUNNING,
    SubagentStatus.VERIFYING: SwarmState.RUNNING,
    SubagentStatus.DONE: SwarmState.FINISHED,
    SubagentStatus.STOPPED: SwarmState.FINISHED,
    SubagentStatus.UNVERIFIED: SwarmState.FAILED,
    SubagentStatus.FAILED: SwarmState.FAILED,
}


@dataclass(frozen=True, slots=True)
class StoredSubagent:
    """One subagent as the store keeps it.

    Attributes:
        agent_id: The SME that spawned it.
        repo: Its repository, as `owner/name`.
        name: Its name, unique per SME and repository.
        status: Where it is in its life.
        branch: Its worktree's branch, or None until it leases one.
        issue: The issue its launching turn worked on, or None.
        origins: The chat asks its launching turn was answering.
        parents: The delegations its launching turn was handling.
        pull_request: The number of the pull request its branch was opened as, or None.
        pull_request_url: That pull request's web address, or None.
        error: Why it failed, or None.
        spawned_at: When it was spawned.
        updated_at: When its row last changed.
        finished_at: When it finished, or None while it is queued or running.
        cost_micro_usd: What its session has cost so far, in millionths of a dollar.
    """

    agent_id: AgentId
    repo: str
    name: str
    status: SubagentStatus
    branch: str | None
    issue: IssueKey | None
    origins: tuple[str, ...]
    parents: tuple[str, ...]
    pull_request: int | None
    pull_request_url: str | None
    error: str | None
    spawned_at: datetime
    updated_at: datetime
    finished_at: datetime | None
    cost_micro_usd: int = 0

    @property
    def state(self) -> SwarmState:
        """Its status, folded into the swarm's four states."""
        return SWARM_STATES[self.status]


@dataclass(frozen=True, slots=True)
class SwarmCounts:
    """How many subagents are in each swarm state.

    Attributes:
        queued: Waiting for a slot.
        running: Working or verifying.
        finished: Done or stopped.
        failed: Crashed, errored or unverified.
    """

    queued: int = 0
    running: int = 0
    finished: int = 0
    failed: int = 0

    @property
    def total(self) -> int:
        """Every subagent counted."""
        return self.queued + self.running + self.finished + self.failed

    @classmethod
    def of(cls, subagents: Iterable[StoredSubagent]) -> SwarmCounts:
        """Count subagents by swarm state.

        Args:
            subagents: The subagents.

        Returns:
            The counts.
        """
        counts = dict.fromkeys(SwarmState, 0)
        for subagent in subagents:
            counts[subagent.state] += 1
        return cls(
            queued=counts[SwarmState.QUEUED],
            running=counts[SwarmState.RUNNING],
            finished=counts[SwarmState.FINISHED],
            failed=counts[SwarmState.FAILED],
        )


def _micros(moment: datetime) -> int:
    """Convert a timezone-aware moment to microseconds since the Unix epoch.

    Args:
        moment: The moment.

    Returns:
        The microseconds.
    """
    return (moment - UNIX_EPOCH) // MICROSECOND


def _moment(micros: object) -> datetime:
    """Convert stored microseconds since the Unix epoch back to a moment.

    Args:
        micros: The stored value.

    Returns:
        The moment, in UTC.
    """
    return UNIX_EPOCH + timedelta(microseconds=cast("int", micros))


def _optional(value: object) -> str | None:
    """Read a nullable text column.

    Args:
        value: The stored value.

    Returns:
        The text, or None.
    """
    return None if value is None else str(value)


def _ids(value: object) -> tuple[str, ...]:
    """Read a JSON list of IDs.

    Args:
        value: The stored JSON text.

    Returns:
        The IDs.
    """
    loaded = cast("list[object]", json.loads(str(value)))
    return tuple(str(item) for item in loaded)


def decode(row: Sequence[object]) -> StoredSubagent:
    """Decode one row of `SELECT_ALL` or `SELECT_ALL_WITHOUT_COST`.

    Args:
        row: The row.

    Returns:
        The subagent.
    """
    issue = _optional(row[5])
    return StoredSubagent(
        agent_id=AgentId(str(row[0])),
        repo=str(row[1]),
        name=str(row[2]),
        status=SubagentStatus(str(row[3])),
        branch=_optional(row[4]),
        issue=None if issue is None else IssueKey(issue),
        origins=_ids(row[6]),
        parents=_ids(row[7]),
        pull_request=None if row[8] is None else cast("int", row[8]),
        pull_request_url=_optional(row[9]),
        error=_optional(row[10]),
        spawned_at=_moment(row[11]),
        updated_at=_moment(row[12]),
        finished_at=None if row[13] is None else _moment(row[13]),
        cost_micro_usd=cast("int", row[14]),
    )


class SqliteSubagentStore:
    """Keeps every SME's subagents in a SQLite database in the local data directory."""

    def __init__(self, data_dir: Path, clock: Callable[[], datetime] | None = None) -> None:
        """Open or create the store's database under a data directory.

        Args:
            data_dir: The local-mode data directory. It is created if it does not exist.
            clock: Returns the current time; the system clock when None.
        """
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / DATABASE_NAME
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        self._connection = open_database(self.path)
        self._connection.executescript(SCHEMA)
        columns = {row[0] for row in self._connection.execute(COLUMNS)}
        if "cost_micro_usd" not in columns:
            self._connection.execute(ADD_COST)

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

    def _transaction[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Run an operation in one immediate transaction, holding this store's thread lock.

        Args:
            operation: Called with the connection inside the transaction.

        Returns:
            What the operation returned.
        """
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                value = operation(self._connection)
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise
            self._connection.execute("COMMIT")
            return value

    async def changed(self, agent_id: AgentId, repo: str, report: SubagentReport) -> None:
        """Record a subagent's state after a change.

        A subagent seen again unfinished after it finished was spawned anew, so its row
        starts over, keeping only what its launching turn was working on.

        Args:
            agent_id: The SME that spawned it.
            repo: Its repository, as `owner/name` in any case.
            report: Its report after the change.
        """
        now = _micros(self._clock())
        finished_at = now if report.finished else None
        branch = None if report.worktree is None else report.worktree.branch
        key = (agent_id, repo.casefold(), report.name)
        status = report.status.value
        error = report.error
        cost = report.cost_micro_usd

        def operation(connection: sqlite3.Connection) -> None:
            """Insert, restart or update the subagent's row.

            Args:
                connection: The connection, inside a transaction.
            """
            row = connection.execute(SELECT_ONE, key).fetchone()
            if row is None:
                connection.execute(
                    INSERT,
                    (
                        agent_id,
                        key[1],
                        repo,
                        key[2],
                        status,
                        branch,
                        error,
                        now,
                        now,
                        finished_at,
                        cost,
                    ),
                )
            elif row[0] is not None and not report.finished:
                connection.execute(
                    RESPAWN, (repo, status, branch, error, now, now, finished_at, cost, *key)
                )
            else:
                connection.execute(
                    UPDATE, (repo, status, branch, error, now, finished_at, cost, *key)
                )

        await asyncio.to_thread(self._transaction, operation)

    async def launched(
        self, agent_id: AgentId, repo: str, name: str, launch: SubagentLaunch
    ) -> None:
        """Record what a subagent's launching turn was working on.

        Args:
            agent_id: The SME that spawned it.
            repo: Its repository, as `owner/name` in any case.
            name: Its name.
            launch: The issue, chat asks and delegations of the launching turn.
        """
        now = _micros(self._clock())
        parameters = (
            agent_id,
            repo.casefold(),
            repo,
            name,
            SubagentStatus.QUEUED.value,
            launch.issue,
            json.dumps(list(launch.origins)),
            json.dumps(list(launch.parents)),
            now,
            now,
        )
        await asyncio.to_thread(
            self._call, lambda connection: connection.execute(UPSERT_LAUNCH, parameters)
        )

    async def linked(self, agent_id: AgentId, repo: str, name: str, number: int, url: str) -> None:
        """Record the pull request a subagent's branch was opened as.

        Args:
            agent_id: The SME that spawned it.
            repo: Its repository, as `owner/name` in any case.
            name: Its name.
            number: The pull request's number.
            url: The pull request's web address.
        """
        parameters = (number, url, _micros(self._clock()), agent_id, repo.casefold(), name)
        await asyncio.to_thread(self._call, lambda connection: connection.execute(LINK, parameters))

    async def recover(self) -> None:
        """Fail what the last run left unfinished and drop old finished subagents.

        Call it once as `omnissiah up` starts, before any pool runs.
        """
        now = self._clock()
        stamp = _micros(now)
        cutoff = _micros(now - RETENTION)

        def operation(connection: sqlite3.Connection) -> None:
            """Fail the unfinished rows and prune the old ones.

            Args:
                connection: The connection.
            """
            connection.execute(ABANDON, (SubagentStatus.FAILED.value, RESTART_ERROR, stamp, stamp))
            connection.execute(PRUNE, (cutoff,))

        await asyncio.to_thread(self._transaction, operation)

    async def subagents(self) -> list[StoredSubagent]:
        """List every subagent kept, oldest spawn first.

        Returns:
            The subagents.
        """
        rows = await asyncio.to_thread(
            self._call, lambda connection: connection.execute(SELECT_ALL).fetchall()
        )
        return [decode(tuple(row)) for row in rows]


class SubagentRecorder:
    """The `SubagentObserver` of one SME's pool in one repository, writing to the store."""

    def __init__(self, store: SqliteSubagentStore, agent_id: AgentId, repo: str) -> None:
        """Bind the recorder to its pool's SME and repository.

        Args:
            store: Where the subagents are kept.
            agent_id: The SME whose pool it observes.
            repo: The pool's repository, as `owner/name`.
        """
        self._store = store
        self._agent_id = agent_id
        self._repo = repo

    async def changed(self, report: SubagentReport) -> None:
        """Record a subagent's state after a change.

        Args:
            report: Its report after the change.
        """
        await self._store.changed(self._agent_id, self._repo, report)

    async def linked(self, name: str, number: int, url: str) -> None:
        """Record the pull request a subagent's branch was opened as.

        Args:
            name: The subagent's name.
            number: The pull request's number.
            url: The pull request's web address.
        """
        await self._store.linked(self._agent_id, self._repo, name, number, url)
