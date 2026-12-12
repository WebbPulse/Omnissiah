"""The local audit trail kept in SQLite, so the UI and the CLI can page through every action.

`SqliteAuditSink` is an `AuditSink` that stores each `AuditEvent` as one row of
`<data_dir>/audit.sqlite3`, in WAL mode, numbered by an ever-increasing sequence. Rows older
than the retention window, 30 days unless the config says otherwise, are deleted when the
sink opens and then at most once an hour as events arrive. `FanOutAuditSink` hands each
event to several sinks, so `omnissiah up` keeps the structured log and this store side by
side inside the `TrackerAuditMirror`, which stamps each event with the wake that caused it.

`AuditReader` is the read model the local UI and `omnissiah logs --audit` share. It opens
the database read-only (`mode=ro`) and runs only plain `SELECT`s, so reading never takes a
write lock and never blocks a running `omnissiah up`. Pages are keyed on the sequence, so
paging back with `before` stays stable while new events keep arriving.

A turn is the set of wake events that caused an action: every action of one turn carries
the same `cause`, and `turn_of` names that set with a short stable hash.
"""

import asyncio
import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, cast

from omnissiah.core.interfaces import AuditSink
from omnissiah.core.models import AuditEvent, AuditOutcome
from omnissiah.local.config_service import View
from omnissiah.local.sqlite_open import open_database
from omnissiah.local.status_service import open_read_only

DATABASE_NAME: Final = "audit.sqlite3"
DEFAULT_RETENTION: Final = timedelta(days=30)
PRUNE_INTERVAL: Final = timedelta(hours=1)
DEFAULT_PAGE_SIZE: Final = 100
MAX_PAGE_SIZE: Final = 500
TURN_HASH_LENGTH: Final = 12
UNIX_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND: Final = timedelta(microseconds=1)

SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS audit_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at INTEGER NOT NULL,
    agent_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    outcome TEXT NOT NULL,
    target TEXT NOT NULL,
    detail TEXT NOT NULL,
    writes INTEGER NOT NULL,
    shadow INTEGER NOT NULL,
    issue TEXT,
    cause TEXT NOT NULL,
    turn TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS audit_events_agent ON audit_events (agent_id, seq);
CREATE INDEX IF NOT EXISTS audit_events_issue ON audit_events (issue, seq);
CREATE INDEX IF NOT EXISTS audit_events_turn ON audit_events (turn, seq);
CREATE INDEX IF NOT EXISTS audit_events_at ON audit_events (at);
"""
INSERT: Final = """
INSERT INTO audit_events
    (at, agent_id, tool, outcome, target, detail, writes, shadow, issue, cause, turn)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
PAGE: Final = """
SELECT seq, at, agent_id, tool, outcome, target, detail, writes, shadow, issue, cause, turn
FROM audit_events
WHERE (:agent IS NULL OR agent_id = :agent)
    AND (:issue IS NULL OR issue = :issue)
    AND (:turn IS NULL OR turn = :turn)
    AND (:before IS NULL OR seq < :before)
ORDER BY seq DESC LIMIT :limit
"""
SINCE: Final = """
SELECT seq, at, agent_id, tool, outcome, target, detail, writes, shadow, issue, cause, turn
FROM audit_events
WHERE (:agent IS NULL OR agent_id = :agent)
    AND (:issue IS NULL OR issue = :issue)
    AND (:turn IS NULL OR turn = :turn)
    AND seq > :after
ORDER BY seq ASC LIMIT :limit
"""
BY_TOOL: Final = """
SELECT seq, at, agent_id, tool, outcome, target, detail, writes, shadow, issue, cause, turn
FROM audit_events
WHERE agent_id = :agent
    AND tool IN (SELECT value FROM json_each(:tools))
    AND seq > :after
ORDER BY seq DESC LIMIT :limit
"""
LATEST_BY_AGENT: Final = """
SELECT seq, at, agent_id, tool, outcome, target, detail, writes, shadow, issue, cause, turn
FROM audit_events
WHERE seq IN (SELECT MAX(seq) FROM audit_events GROUP BY agent_id)
ORDER BY agent_id
"""

SEARCH: Final = """
SELECT seq, at, agent_id, tool, outcome, target, detail, writes, shadow, issue, cause, turn
FROM audit_events
WHERE (:since IS NULL OR at >= :since)
    AND (:agent IS NULL OR agent_id = :agent)
    AND (:issue IS NULL OR issue = :issue)
    AND (:outcome IS NULL OR outcome = :outcome)
    AND (:causes IS NULL OR EXISTS (
        SELECT 1 FROM json_each(cause) WHERE value IN (SELECT value FROM json_each(:causes))
    ))
ORDER BY seq ASC LIMIT :limit
"""
SEARCH_LIMIT: Final = 10_000


def _micros(moment: datetime) -> int:
    """Turn an aware datetime into whole microseconds since the Unix epoch.

    Args:
        moment: The instant.

    Returns:
        The microseconds.
    """
    return (moment - UNIX_EPOCH) // MICROSECOND


def turn_of(cause: Sequence[str]) -> str:
    """Name the turn an action belongs to by the wake events that caused it.

    Args:
        cause: The IDs of the events whose wake led to the action.

    Returns:
        A short stable hash of the IDs, or an empty string when the cause is unknown.
    """
    if not cause:
        return ""
    digest = hashlib.sha256("\n".join(cause).encode()).hexdigest()
    return digest[:TURN_HASH_LENGTH]


class SqliteAuditSink:
    """An `AuditSink` that stores every action in the local data directory."""

    def __init__(
        self,
        data_dir: Path,
        *,
        retention: timedelta = DEFAULT_RETENTION,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Open or create the store's database and drop rows past the retention window.

        Args:
            data_dir: The local-mode data directory. It is created if it does not exist.
            retention: How long a row is kept, counted from when its action was attempted.
            clock: Returns the current time, which decides what has aged out on open.
        """
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / DATABASE_NAME
        self._retention = retention
        self._lock = threading.Lock()
        self._connection = open_database(self.path)
        self._connection.executescript(SCHEMA)
        now = clock()
        self._prune(now)
        self._next_prune = now + PRUNE_INTERVAL

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._connection.close()

    def _prune(self, now: datetime) -> None:
        """Delete every row older than the retention window.

        Args:
            now: The current time.
        """
        with self._lock:
            self._connection.execute(
                "DELETE FROM audit_events WHERE at < ?", (_micros(now - self._retention),)
            )

    def _insert(self, values: tuple[object, ...]) -> None:
        """Write one row.

        Args:
            values: The row's columns, in `INSERT` order.
        """
        with self._lock:
            self._connection.execute(INSERT, values)

    async def record(self, event: AuditEvent) -> None:
        """Store one attempted action, then drop aged rows if the hourly sweep is due.

        Args:
            event: The action and its outcome, already redacted.
        """
        values: tuple[object, ...] = (
            _micros(event.at),
            event.agent_id,
            event.tool,
            event.outcome.value,
            event.target,
            event.detail,
            int(event.writes),
            int(event.shadow),
            event.issue,
            json.dumps(list(event.cause)),
            turn_of(event.cause),
        )
        await asyncio.to_thread(self._insert, values)
        if event.at >= self._next_prune:
            self._next_prune = event.at + PRUNE_INTERVAL
            await asyncio.to_thread(self._prune, event.at)


class FanOutAuditSink:
    """An `AuditSink` that hands every event to several sinks in order."""

    def __init__(self, *sinks: AuditSink) -> None:
        """Bind the sinks.

        Args:
            *sinks: The sinks every event reaches, in the order they are called.
        """
        self._sinks = sinks

    async def record(self, event: AuditEvent) -> None:
        """Record one attempted action in every sink.

        Args:
            event: The action and its outcome, already redacted.
        """
        for sink in self._sinks:
            await sink.record(event)


class AuditEntry(View):
    """One stored action, as the local UI and `omnissiah logs --audit` show it.

    Attributes:
        seq: Its place in the trail; later actions have larger numbers.
        at: When it was attempted.
        agent_id: The SME that attempted it.
        tool: The tool's name.
        outcome: Whether it ran, was refused, failed or was shadowed.
        target: What it acted on, or an empty string.
        detail: Why it was refused or how it failed, redacted, or an empty string.
        writes: Whether it changes the tracker, the forge or a repository.
        shadow: Whether the SME ran in shadow, so nothing reached the tracker.
        issue: The tracker issue it named, or None.
        cause: The wake events that led to it; empty if unknown.
        turn: The turn it belongs to, from `turn_of`; empty if unknown.
    """

    seq: int
    at: datetime
    agent_id: str
    tool: str
    outcome: AuditOutcome
    target: str
    detail: str
    writes: bool
    shadow: bool
    issue: str | None
    cause: tuple[str, ...]
    turn: str


class AuditPage(View):
    """One page of the trail, newest first.

    Attributes:
        entries: The actions, newest first.
        next_before: The `before` that reads the next, older page, or None at the end.
    """

    entries: tuple[AuditEntry, ...]
    next_before: int | None


class AuditLatest(View):
    """Each SME's most recent action.

    Attributes:
        entries: One action per SME that has any, sorted by agent ID.
    """

    entries: tuple[AuditEntry, ...]


def _entry(row: tuple[object, ...]) -> AuditEntry:
    """Decode one stored row.

    Args:
        row: The columns, in the order every query selects them.

    Returns:
        The entry.
    """
    seq, at, agent_id, tool, outcome, target, detail, writes, shadow, issue, cause, turn = cast(
        "tuple[int, int, str, str, str, str, str, int, int, str | None, str, str]", row
    )
    return AuditEntry(
        seq=seq,
        at=UNIX_EPOCH + timedelta(microseconds=at),
        agent_id=agent_id,
        tool=tool,
        outcome=AuditOutcome(outcome),
        target=target,
        detail=detail,
        writes=bool(writes),
        shadow=bool(shadow),
        issue=issue,
        cause=tuple(cast("list[str]", json.loads(cause))),
        turn=turn,
    )


def _select(path: Path, query: str, parameters: Mapping[str, object]) -> list[AuditEntry]:
    """Run one read-only query and decode its rows.

    Args:
        path: The database file.
        query: The `SELECT` to run.
        parameters: Its named parameters.

    Returns:
        The entries, or none if the database does not exist yet.
    """
    connection = open_read_only(path)
    if connection is None:
        return []
    try:
        return [_entry(tuple(row)) for row in connection.execute(query, dict(parameters))]
    except sqlite3.OperationalError as error:
        if "no such table" in str(error):
            return []
        raise
    finally:
        connection.close()


def _filters(agent: str | None, issue: str | None, turn: str | None) -> dict[str, object]:
    """Bind the optional filters, treating an empty filter as none.

    Args:
        agent: Keep only this SME's actions, if given.
        issue: Keep only actions naming this issue, if given.
        turn: Keep only this turn's actions, if given.

    Returns:
        The named parameters, None for each filter not given.
    """
    return {"agent": agent or None, "issue": issue or None, "turn": turn or None}


class AuditReader:
    """Reads the audit trail without a write lock."""

    def __init__(self, data_dir: Path) -> None:
        """Bind the reader to a data directory.

        Args:
            data_dir: The local-mode data directory.
        """
        self.path = data_dir / DATABASE_NAME

    async def page(
        self,
        *,
        agent: str | None = None,
        issue: str | None = None,
        turn: str | None = None,
        before: int | None = None,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> AuditPage:
        """Read one page of actions, newest first.

        Args:
            agent: Keep only this SME's actions, if given.
            issue: Keep only actions naming this issue, if given.
            turn: Keep only this turn's actions, if given.
            before: Keep only actions older than this sequence number, to read the page
                after one whose `next_before` it is.
            limit: The most actions to return, clamped to 1 through `MAX_PAGE_SIZE`.

        Returns:
            The page and the cursor for the next one.
        """
        size = min(max(limit, 1), MAX_PAGE_SIZE)
        parameters = {**_filters(agent, issue, turn), "before": before, "limit": size + 1}
        rows = await asyncio.to_thread(_select, self.path, PAGE, parameters)
        entries = tuple(rows[:size])
        next_before = entries[-1].seq if len(rows) > size else None
        return AuditPage(entries=entries, next_before=next_before)

    async def since(
        self,
        after: int,
        *,
        agent: str | None = None,
        issue: str | None = None,
        turn: str | None = None,
        limit: int = MAX_PAGE_SIZE,
    ) -> tuple[AuditEntry, ...]:
        """Read the actions stored after a sequence number, oldest first, for following.

        Args:
            after: Keep only actions with a larger sequence number.
            agent: Keep only this SME's actions, if given.
            issue: Keep only actions naming this issue, if given.
            turn: Keep only this turn's actions, if given.
            limit: The most actions to return.

        Returns:
            The actions, oldest first.
        """
        parameters = {**_filters(agent, issue, turn), "after": after, "limit": limit}
        return tuple(await asyncio.to_thread(_select, self.path, SINCE, parameters))

    async def by_tool(
        self,
        agent: str,
        tools: Sequence[str],
        *,
        after: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> tuple[AuditEntry, ...]:
        """Read one SME's most recent actions under some tools, oldest first.

        Args:
            agent: The SME.
            tools: The tool names to keep.
            after: Keep only actions with a larger sequence number.
            limit: The most actions to return, the newest ones, clamped to 1 through
                `MAX_PAGE_SIZE`.

        Returns:
            The actions, oldest first.
        """
        parameters = {
            "agent": agent,
            "tools": json.dumps(list(tools)),
            "after": after,
            "limit": min(max(limit, 1), MAX_PAGE_SIZE),
        }
        rows = await asyncio.to_thread(_select, self.path, BY_TOOL, parameters)
        return tuple(reversed(rows))

    async def latest(self) -> AuditLatest:
        """Read each SME's most recent action.

        Returns:
            One action per SME that has any, sorted by agent ID.
        """
        rows = await asyncio.to_thread(_select, self.path, LATEST_BY_AGENT, {})
        return AuditLatest(entries=tuple(rows))

    async def search(  # noqa: PLR0913
        self,
        *,
        since: datetime | None = None,
        agent: str | None = None,
        issue: str | None = None,
        outcome: AuditOutcome | None = None,
        causes: Iterable[str] | None = None,
        limit: int = SEARCH_LIMIT,
    ) -> tuple[AuditEntry, ...]:
        """Read the actions that match every filter given, oldest first.

        Args:
            since: Keep only actions attempted at or after this time.
            agent: Keep only this SME's actions.
            issue: Keep only actions naming this issue.
            outcome: Keep only actions that ended this way.
            causes: Keep only actions caused by at least one of these event IDs.
            limit: The most actions to return, the oldest ones.

        Returns:
            The actions, oldest first.
        """
        parameters: dict[str, object] = {
            **_filters(agent, issue, None),
            "since": None if since is None else _micros(since),
            "outcome": None if outcome is None else outcome.value,
            "causes": None if causes is None else json.dumps(list(causes)),
            "limit": max(limit, 1),
        }
        return tuple(await asyncio.to_thread(_select, self.path, SEARCH, parameters))
