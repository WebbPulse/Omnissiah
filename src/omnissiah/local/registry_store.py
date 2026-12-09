"""A `RegistryStore` kept in one SQLite database, shared by `omnissiah up` and the CLI.

The database lives at `<data_dir>/registry.sqlite3` in WAL mode, with one row per SME
holding the entry as a JSON object.

Every write runs in one `BEGIN IMMEDIATE` transaction, so `omnissiah pause` in one process
and a turn finishing in another never clobber each other's fields.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, cast

from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import AgentId, SessionRef
from omnissiah.core.registry import (
    PauseOrigin,
    Sme,
    SmeStatus,
    merge_change,
    with_status,
    with_wake,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from omnissiah.core.registry import SmeChange

DATABASE_NAME = "registry.sqlite3"
BUSY_TIMEOUT = timedelta(seconds=30)
ENTRY_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS smes (
    agent_id TEXT PRIMARY KEY,
    body TEXT NOT NULL
) STRICT;
"""


def encode_sme(sme: Sme) -> str:
    """Encode an SME entry as versioned JSON.

    Args:
        sme: The entry.

    Returns:
        The JSON text.
    """
    session = sme.session
    return json.dumps(
        {
            "version": ENTRY_VERSION,
            "agent_id": sme.agent_id,
            "tracker": {"kind": sme.tracker.kind.value, "id": sme.tracker.id},
            "name": sme.name,
            "status": sme.status.value,
            "autonomy": sme.autonomy.value,
            "model": sme.model.value,
            "scope_ids": list(sme.scope_ids),
            "children": list(sme.children),
            "session": None
            if session is None
            else {
                "agent_id": session.agent_id,
                "project_key": session.project_key,
                "session_id": session.session_id,
            },
            "last_wake": None if sme.last_wake is None else sme.last_wake.isoformat(),
            "paused_by": None if sme.paused_by is None else sme.paused_by.value,
        },
        sort_keys=True,
    )


def decode_sme(text: str) -> Sme:
    """Decode an SME entry written by `encode_sme`.

    An entry written before pauses carried an origin has no `paused_by`; if it is paused,
    an operator paused it, since syncs created every SME dormant then.

    Args:
        text: The JSON text.

    Returns:
        The entry.

    Raises:
        ValueError: If the text is not an entry of a known version.
    """
    body = cast("dict[str, object]", json.loads(text))
    if body.get("version") != ENTRY_VERSION:
        msg = f"unknown registry entry version: {body.get('version')!r}"
        raise ValueError(msg)
    tracker = cast("dict[str, str]", body["tracker"])
    session = cast("dict[str, str] | None", body["session"])
    last_wake = cast("str | None", body["last_wake"])
    status = SmeStatus(cast("str", body["status"]))
    paused_by = cast("str | None", body.get("paused_by"))
    if paused_by is None and status is SmeStatus.PAUSED:
        paused_by = PauseOrigin.OPERATOR.value
    return Sme(
        agent_id=AgentId(cast("str", body["agent_id"])),
        tracker=TrackerScope(kind=TrackerScopeKind(tracker["kind"]), id=tracker["id"]),
        name=cast("str", body["name"]),
        status=status,
        autonomy=Autonomy(cast("str", body["autonomy"])),
        model=Model(cast("str", body["model"])),
        scope_ids=tuple(cast("list[str]", body["scope_ids"])),
        children=tuple(AgentId(child) for child in cast("list[str]", body["children"])),
        session=None
        if session is None
        else SessionRef(
            agent_id=AgentId(session["agent_id"]),
            project_key=session["project_key"],
            session_id=session["session_id"],
        ),
        last_wake=None if last_wake is None else datetime.fromisoformat(last_wake),
        paused_by=None if paused_by is None else PauseOrigin(paused_by),
    )


def _read(connection: sqlite3.Connection, agent_id: str) -> Sme | None:
    """Read one stored entry.

    Args:
        connection: The open connection.
        agent_id: The SME's agent ID.

    Returns:
        The entry, or None if there is none.
    """
    row = connection.execute("SELECT body FROM smes WHERE agent_id = ?", (agent_id,)).fetchone()
    return None if row is None else decode_sme(cast("str", row[0]))


def _write(connection: sqlite3.Connection, sme: Sme) -> None:
    """Store one entry, replacing any stored before.

    Args:
        connection: The open connection.
        sme: The entry.
    """
    connection.execute(
        "INSERT INTO smes VALUES (?, ?) ON CONFLICT (agent_id) DO UPDATE SET body = excluded.body",
        (sme.agent_id, encode_sme(sme)),
    )


def _require(connection: sqlite3.Connection, agent_id: AgentId) -> Sme:
    """Read one stored entry that must exist.

    Args:
        connection: The open connection.
        agent_id: The SME's agent ID.

    Returns:
        The entry.

    Raises:
        KeyError: If the registry has no such SME.
    """
    sme = _read(connection, agent_id)
    if sme is None:
        raise KeyError(agent_id)
    return sme


class SqliteRegistryStore:
    """The SME registry in a SQLite database in the local data directory.

    Safe for concurrent use from many tasks and threads, and from several processes that
    share the data directory.
    """

    def __init__(self, data_dir: Path) -> None:
        """Open or create the registry's database under a data directory.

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
        self._connection.execute("PRAGMA synchronous=FULL")
        self._connection.executescript(SCHEMA)

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._connection.close()

    def _transact[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Run an operation in one write transaction, holding this store's thread lock.

        Args:
            operation: Called with the connection.

        Returns:
            What the operation returned.
        """
        with self._lock:
            connection = self._connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                result = operation(connection)
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")
            return result

    async def _run[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Run an operation in a write transaction on a worker thread.

        Args:
            operation: Called with the connection.

        Returns:
            What the operation returned.
        """
        return await asyncio.to_thread(self._transact, operation)

    async def list_smes(self) -> list[Sme]:
        """List every SME, retired ones included.

        Returns:
            The SMEs, sorted by agent ID.
        """

        def operation(connection: sqlite3.Connection) -> list[Sme]:
            """Read every entry.

            Args:
                connection: The open connection.

            Returns:
                The entries, sorted by agent ID.
            """
            rows = connection.execute("SELECT body FROM smes ORDER BY agent_id").fetchall()
            return [decode_sme(cast("str", row[0])) for row in rows]

        return await self._run(operation)

    async def get(self, agent_id: AgentId) -> Sme:
        """Fetch one SME.

        Args:
            agent_id: The SME's agent ID.

        Returns:
            The SME.

        Raises:
            KeyError: If the registry has no such SME.
        """
        return await self._run(lambda connection: _require(connection, agent_id))

    async def apply(self, changes: Sequence[SmeChange]) -> None:
        """Apply a sync's changes in one transaction, each merged by `merge_change`.

        Args:
            changes: The changes to apply. An empty sequence is a no-op.
        """

        def operation(connection: sqlite3.Connection) -> None:
            """Merge and store each change.

            Args:
                connection: The open connection.
            """
            for change in changes:
                _write(connection, merge_change(_read(connection, change.agent_id), change))

        if changes:
            await self._run(operation)

    async def set_status(self, agent_id: AgentId, status: SmeStatus) -> Sme:
        """Move a live SME between dormant, running and paused, as `with_status` does.

        Args:
            agent_id: The SME's agent ID.
            status: The status to move it to.

        Returns:
            The SME after the move.

        Raises:
            KeyError: If the registry has no such SME.
            ValueError: If the SME is retired, or `status` is `RETIRED`.
        """

        def operation(connection: sqlite3.Connection) -> Sme:
            """Move the stored entry.

            Args:
                connection: The open connection.

            Returns:
                The entry after the move.
            """
            moved = with_status(_require(connection, agent_id), status)
            _write(connection, moved)
            return moved

        return await self._run(operation)

    async def record_wake(self, agent_id: AgentId, at: datetime, session: SessionRef | None) -> Sme:
        """Record a wake and the session to resume next, as `with_wake` does.

        Args:
            agent_id: The SME's agent ID.
            at: When it woke. Must be timezone-aware.
            session: The session to resume next time, or None to keep the current one.

        Returns:
            The SME after the update.

        Raises:
            KeyError: If the registry has no such SME.
            ValueError: If `at` is naive, or `session` belongs to another agent.
        """

        def operation(connection: sqlite3.Connection) -> Sme:
            """Update the stored entry.

            Args:
                connection: The open connection.

            Returns:
                The entry after the update.
            """
            woken = with_wake(_require(connection, agent_id), at, session)
            _write(connection, woken)
            return woken

        return await self._run(operation)
