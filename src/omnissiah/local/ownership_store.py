"""The local config store for the ownership config, versioned so every change can be undone.

`SqliteOwnershipStore` keeps each version of the ownership config as one row of
`<data_dir>/ownership.sqlite3`, numbered from 1, with who wrote it, when, and whether it
restored an earlier version. A write never edits a row: it appends the next version, so
the history holds the before and after of every change, and `revert` restores an earlier
version by appending it again.

Only the owner or a designated writer may write, and never an agent
(`omnissiah.core.ownership.authorize_write`). Every attempt, allowed or refused, is also
recorded in the audit trail (OMNI-85) when the store is given an `AuditSink`. Two writers
racing for the same version leave one stored; the other is refused with
`OwnershipConflictError`, audited as denied, and may retry against the new version.

`stored_config_problems` checks the stored config against a manifest without the async
API, so a reload can refuse a manifest the stored config no longer holds against.

A version stored before area `scopes`, `default_scope` and rule `scope` were removed is read
as if they were gone, and `migrate` stores it again without them as the next version.
`revert` to such a version stores it without them too.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from omnissiah.core.models import AgentId, AuditEvent, AuditOutcome
from omnissiah.core.ownership import (
    OwnershipConfig,
    OwnershipError,
    Principal,
    PrincipalKind,
    WriteRefusedError,
    authorize_write,
    migrate_removed_keys,
    parse_ownership,
    removed_key_paths,
)
from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from omnissiah.core.interfaces import AuditSink
    from omnissiah.core.manifest import Manifest

DATABASE_NAME: Final = "ownership.sqlite3"
AUDIT_TOOL: Final = "write_ownership_config"
UNIX_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND: Final = timedelta(microseconds=1)
MIGRATION_AUTHOR: Final = Principal("omnissiah-migration", PrincipalKind.AGENT)

SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS ownership_versions (
    version INTEGER PRIMARY KEY,
    written_at INTEGER NOT NULL,
    author TEXT NOT NULL,
    author_kind TEXT NOT NULL,
    restores INTEGER,
    document TEXT NOT NULL
) STRICT;
"""
SELECT_ALL: Final = """
SELECT version, written_at, author, author_kind, restores, document
FROM ownership_versions ORDER BY version
"""
SELECT_LATEST: Final = "SELECT document FROM ownership_versions ORDER BY version DESC LIMIT 1"
INSERT: Final = """
INSERT INTO ownership_versions (version, written_at, author, author_kind, restores, document)
VALUES (?, ?, ?, ?, ?, ?)
"""


class OwnershipConflictError(Exception):
    """Another writer stored the same ownership config version first.

    Attributes:
        version: The version number both writers tried to store.
    """

    def __init__(self, version: int) -> None:
        """Create the error for the version that was taken.

        Args:
            version: The version number both writers tried to store.
        """
        super().__init__(
            f"ownership config v{version} was written by someone else first; "
            "read the config in force and retry"
        )
        self.version = version


@dataclass(frozen=True, slots=True)
class OwnershipVersion:
    """One stored version of the ownership config.

    Attributes:
        version: Its number, from 1.
        written_at: When it was written.
        author: Who wrote it.
        restores: The earlier version it restored, or None for an ordinary write.
        text: The config's YAML text, as written.
        before: The text of the version it replaced, or None for the first version.
    """

    version: int
    written_at: datetime
    author: Principal
    restores: int | None
    text: str
    before: str | None


def _in_force(text: str) -> str:
    """Read stored config text in the current shape, without any keys the format removed.

    Args:
        text: The stored YAML text.

    Returns:
        The migrated text when it held removed keys and is otherwise valid, else the text.
    """
    migrated = migrate_removed_keys(text)
    return text if migrated is None else migrated


def _micros(moment: datetime) -> int:
    """Convert a timezone-aware moment to microseconds since the Unix epoch.

    Args:
        moment: The moment.

    Returns:
        The microseconds.
    """
    return (moment - UNIX_EPOCH) // MICROSECOND


def _version(row: tuple[object, ...], before: str | None) -> OwnershipVersion:
    """Build a version from a row.

    Args:
        row: The row, in `SELECT_ALL` column order.
        before: The previous version's text, or None.

    Returns:
        The version.
    """
    version, written_at, author, kind, restores, document = row
    return OwnershipVersion(
        version=int(str(version)),
        written_at=UNIX_EPOCH + int(str(written_at)) * MICROSECOND,
        author=Principal(str(author), PrincipalKind(str(kind))),
        restores=None if restores is None else int(str(restores)),
        text=str(document),
        before=before,
    )


class SqliteOwnershipStore:
    """A versioned store for the ownership config in the local data directory."""

    def __init__(
        self,
        data_dir: Path,
        audit: AuditSink | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Open or create the store's database under a data directory.

        Args:
            data_dir: The local-mode data directory. It is created if it does not exist.
            audit: Where each write attempt is recorded, or None.
            clock: Returns the current time; the system clock when None.
        """
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / DATABASE_NAME
        self._audit = audit
        self._clock = clock or (lambda: datetime.now(UTC))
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

    def _rows(self) -> list[tuple[object, ...]]:
        """Read every version row, oldest first.

        Returns:
            The rows, in `SELECT_ALL` column order.
        """
        return self._call(lambda connection: connection.execute(SELECT_ALL).fetchall())

    def latest_text(self) -> str | None:
        """Read the text of the version in force, blocking the calling thread.

        Returns:
            The latest version's YAML text, or None if nothing was ever written.
        """
        row: tuple[object, ...] | None = self._call(
            lambda connection: connection.execute(SELECT_LATEST).fetchone()
        )
        return None if row is None else str(row[0])

    async def history(self) -> list[OwnershipVersion]:
        """Read every version, each with the text it replaced.

        Returns:
            The versions, oldest first.
        """
        rows = await asyncio.to_thread(self._rows)
        versions: list[OwnershipVersion] = []
        before: str | None = None
        for row in rows:
            version = _version(row, before)
            versions.append(version)
            before = version.text
        return versions

    async def current_version(self) -> OwnershipVersion | None:
        """Read the version in force.

        Returns:
            The latest version, or None if nothing was ever written.
        """
        versions = await self.history()
        return versions[-1] if versions else None

    async def current(self, manifest: Manifest | None = None) -> OwnershipConfig | None:
        """Load the config in force, parsed afresh so every call sees the latest write.

        Args:
            manifest: The scope manifest to check tool profile scopes against, or None.

        Returns:
            The config, or None if nothing was ever written.

        Raises:
            OwnershipError: If the stored config no longer holds against the manifest.
        """
        latest = await self.current_version()
        return None if latest is None else parse_ownership(_in_force(latest.text), manifest)

    async def migrate(self) -> OwnershipVersion | None:
        """Store the version in force again without the keys the config format removed.

        Returns:
            The migrated version, or None when nothing was stored, the version in force
            holds no removed keys, is invalid without them, or another writer won the race.
        """
        latest = await self.current_version()
        if latest is None:
            return None
        migrated = migrate_removed_keys(latest.text)
        if migrated is None:
            return None
        at = self._clock()
        number = latest.version + 1
        author = MIGRATION_AUTHOR
        values = (number, _micros(at), author.id, author.kind.value, None, migrated)

        def operation(connection: sqlite3.Connection) -> None:
            """Insert the row.

            Args:
                connection: The connection.
            """
            connection.execute(INSERT, values)

        try:
            await asyncio.to_thread(self._call, operation)
        except sqlite3.IntegrityError:
            return None
        removed = ", ".join(removed_key_paths(latest.text))
        await self._record(
            author, AuditOutcome.DONE, f"ownership config v{number}", f"migrated off {removed}"
        )
        return OwnershipVersion(number, at, author, None, migrated, latest.text)

    async def write(
        self, text: str, principal: Principal, manifest: Manifest | None = None
    ) -> OwnershipVersion:
        """Validate a new config and store it as the next version.

        Args:
            text: The config's YAML text.
            principal: Who is writing.
            manifest: The scope manifest to check tool profile scopes against, or None.

        Returns:
            The stored version.

        Raises:
            OwnershipError: If the text is not a valid config. Nothing is stored.
            WriteRefusedError: If the principal may not write it. Nothing is stored.
            OwnershipConflictError: If another writer stored the next version first.
                Nothing is stored.
        """
        return await self._append(text, principal, manifest, restores=None)

    async def revert(
        self, version: int, principal: Principal, manifest: Manifest | None = None
    ) -> OwnershipVersion:
        """Restore an earlier version by storing it again as the next version.

        A version stored before keys were removed from the config format is restored
        without them, as `migrate` would store it.

        Args:
            version: The version to restore.
            principal: Who is restoring it.
            manifest: The scope manifest to check tool profile scopes against, or None.

        Returns:
            The stored version.

        Raises:
            KeyError: If there is no such version.
            OwnershipError: If the restored config does not hold against the manifest.
            WriteRefusedError: If the principal may not write the config.
            OwnershipConflictError: If another writer stored the next version first.
        """
        for stored in await self.history():
            if stored.version == version:
                return await self._append(
                    _in_force(stored.text), principal, manifest, restores=version
                )
        raise KeyError(version)

    async def _append(
        self, text: str, principal: Principal, manifest: Manifest | None, restores: int | None
    ) -> OwnershipVersion:
        """Authorize, validate and store one write, recording the attempt in the audit trail.

        Args:
            text: The config's YAML text.
            principal: Who is writing.
            manifest: The scope manifest to check tool profile scopes against, or None.
            restores: The version being restored, or None.

        Returns:
            The stored version.

        Raises:
            OwnershipError: If the text is not a valid config.
            WriteRefusedError: If the principal may not write it.
            OwnershipConflictError: If another writer stored the same version first.
        """
        try:
            latest = await self.current_version()
            current = None if latest is None else parse_ownership(_in_force(latest.text))
            proposed = parse_ownership(text, manifest)
            authorize_write(current, proposed, principal)
        except (OwnershipError, WriteRefusedError) as error:
            await self._record(principal, AuditOutcome.DENIED, "ownership config", str(error))
            raise
        at = self._clock()
        number = 1 if latest is None else latest.version + 1
        values = (number, _micros(at), principal.id, principal.kind.value, restores, text)

        def operation(connection: sqlite3.Connection) -> None:
            """Insert the row.

            Args:
                connection: The connection.
            """
            connection.execute(INSERT, values)

        try:
            await asyncio.to_thread(self._call, operation)
        except sqlite3.IntegrityError:
            conflict = OwnershipConflictError(number)
            await self._record(principal, AuditOutcome.DENIED, "ownership config", str(conflict))
            raise conflict from None
        stored = OwnershipVersion(
            number, at, principal, restores, text, None if latest is None else latest.text
        )
        detail = f"restored v{restores}" if restores is not None else ""
        await self._record(principal, AuditOutcome.DONE, f"ownership config v{number}", detail)
        return stored

    async def _record(
        self, principal: Principal, outcome: AuditOutcome, target: str, detail: str
    ) -> None:
        """Record one write attempt in the audit trail, if there is one.

        Args:
            principal: Who attempted it.
            outcome: Whether it was stored or refused.
            target: What it acted on.
            detail: Why it was refused, or what it restored.
        """
        if self._audit is None:
            return
        event = AuditEvent(
            agent_id=AgentId(principal.id),
            tool=AUDIT_TOOL,
            outcome=outcome,
            at=self._clock(),
            target=target,
            detail=detail,
            writes=True,
        )
        await self._audit.record(event)


def stored_config_problems(data_dir: Path, manifest: Manifest) -> list[str]:
    """Check the ownership config in force against a manifest, as a write would be checked.

    Args:
        data_dir: The local-mode data directory holding the store.
        manifest: The manifest to check the config's tool profile scopes against.

    Returns:
        One line per problem, each prefixed `ownership config:`, or nothing when no config
        was ever written or it still holds.
    """
    store = SqliteOwnershipStore(data_dir)
    try:
        text = store.latest_text()
    finally:
        store.close()
    if text is None:
        return []
    try:
        parse_ownership(_in_force(text), manifest)
    except OwnershipError as error:
        return [f"ownership config: {problem}" for problem in error.problems]
    return []
