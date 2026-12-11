"""The local store for cross-area constraints, kept so people and agents can both read them.

`SqliteConstraintStore` keeps each constraint as one row of
`<data_dir>/constraints.sqlite3`, with who recorded it and when, and who lifted it and
when. Lifting never deletes a row, so the history of every freeze and same-release tie
stays readable. A person may lift any constraint; an agent only the ones it recorded
(`omnissiah.core.constraints.authorize_lift`). Every attempt is also recorded in the audit
trail (OMNI-85) when the store is given an `AuditSink`; a person is recorded as
`person:<id>`, so a person is never taken for an agent of the same name.

A row whose rule can no longer be parsed is read back as an `UnreadableRule`, which blocks
every action until it is lifted, so one bad row neither hides the others nor lets a merge
through. Two lifts that race are settled by the database: only the first takes effect, and
the second is answered with the constraint as the first left it.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, cast

from omnissiah.core.constraints import (
    Constraint,
    LiftRefusedError,
    Rule,
    StoredRule,
    UnreadableRule,
    authorize_lift,
    rule_document,
    rule_from_document,
)
from omnissiah.core.models import AgentId, AuditEvent, AuditOutcome
from omnissiah.core.ownership import Principal, PrincipalKind
from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable
    from pathlib import Path

    from omnissiah.core.interfaces import AuditSink

DATABASE_NAME: Final = "constraints.sqlite3"
ADD_TOOL: Final = "add_constraint"
LIFT_TOOL: Final = "lift_constraint"
UNIX_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND: Final = timedelta(microseconds=1)

SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS constraints (
    id INTEGER PRIMARY KEY,
    rule TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_by_kind TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    lifted_by TEXT,
    lifted_by_kind TEXT,
    lifted_at INTEGER
) STRICT;
"""
SELECT_ALL: Final = """
SELECT id, rule, reason, created_by, created_by_kind, created_at,
       lifted_by, lifted_by_kind, lifted_at
FROM constraints ORDER BY id
"""
INSERT: Final = """
INSERT INTO constraints (rule, reason, created_by, created_by_kind, created_at)
VALUES (?, ?, ?, ?, ?)
"""
LIFT: Final = """
UPDATE constraints SET lifted_by = ?, lifted_by_kind = ?, lifted_at = ?
WHERE id = ? AND lifted_at IS NULL
"""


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
        micros: The stored integer.

    Returns:
        The UTC moment.
    """
    return UNIX_EPOCH + int(str(micros)) * MICROSECOND


def _rule(stored: object) -> StoredRule:
    """Parse a stored rule, or describe why it cannot be parsed.

    Args:
        stored: The stored JSON text.

    Returns:
        The rule, or an `UnreadableRule` saying what is wrong with it.
    """
    try:
        document: object = json.loads(str(stored))
        if not isinstance(document, dict):
            return UnreadableRule("the stored rule is not a JSON object")
        return rule_from_document(cast("dict[str, object]", document))
    except ValueError as error:
        return UnreadableRule(str(error))


def _audit_id(principal: Principal) -> AgentId:
    """Name a principal in the audit trail.

    Args:
        principal: The principal.

    Returns:
        An agent's own id, or `person:<id>` for a person.
    """
    if principal.kind is PrincipalKind.AGENT:
        return AgentId(principal.id)
    return AgentId(f"{principal.kind.value}:{principal.id}")


def _constraint(row: tuple[object, ...]) -> Constraint:
    """Build a constraint from a row.

    Args:
        row: The row, in `SELECT_ALL` column order.

    Returns:
        The constraint.
    """
    number, rule, reason, author, author_kind, created_at, lifter, lifter_kind, lifted_at = row
    lifted_by = None if lifter is None else Principal(str(lifter), PrincipalKind(str(lifter_kind)))
    return Constraint(
        id=str(number),
        rule=_rule(rule),
        reason=str(reason),
        created_by=Principal(str(author), PrincipalKind(str(author_kind))),
        created_at=_moment(created_at),
        lifted_by=lifted_by,
        lifted_at=None if lifted_at is None else _moment(lifted_at),
    )


class SqliteConstraintStore:
    """A `ConstraintStore` in the local data directory."""

    def __init__(
        self,
        data_dir: Path,
        audit: AuditSink | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Open or create the store's database under a data directory.

        Args:
            data_dir: The local-mode data directory. It is created if it does not exist.
            audit: Where each add and lift attempt is recorded, or None.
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

    async def constraints(self) -> list[Constraint]:
        """Read every recorded constraint, lifted ones included.

        Returns:
            The constraints, oldest first.
        """
        rows = await asyncio.to_thread(
            self._call, lambda connection: connection.execute(SELECT_ALL).fetchall()
        )
        return [_constraint(row) for row in rows]

    async def add(self, rule: Rule, reason: str, principal: Principal) -> Constraint:
        """Record a new constraint.

        Args:
            rule: What it constrains.
            reason: Why it holds.
            principal: Who records it.

        Returns:
            The recorded constraint.

        Raises:
            ValueError: If the reason is blank. Nothing is stored.
        """
        if not reason.strip():
            await self._record(principal, ADD_TOOL, AuditOutcome.DENIED, "", "no reason given")
            msg = "a constraint needs a reason"
            raise ValueError(msg)
        at = self._clock()
        values = (
            json.dumps(rule_document(rule), sort_keys=True),
            reason,
            principal.id,
            principal.kind.value,
            _micros(at),
        )

        def operation(connection: sqlite3.Connection) -> int:
            """Insert the row.

            Args:
                connection: The connection.

            Returns:
                The new row's id.
            """
            cursor = connection.execute(INSERT, values)
            return int(cursor.lastrowid or 0)

        number = await asyncio.to_thread(self._call, operation)
        constraint = Constraint(str(number), rule, reason, principal, at)
        await self._record(
            principal, ADD_TOOL, AuditOutcome.DONE, f"constraint {number}", constraint.kind.value
        )
        return constraint

    async def lift(self, constraint_id: str, principal: Principal) -> Constraint:
        """Lift a standing constraint, keeping its row.

        Args:
            constraint_id: The constraint.
            principal: Who lifts it.

        Returns:
            The lifted constraint, or the constraint as it was if it was already lifted,
            including when a concurrent lift won the race; its `lifted_by` says who lifted it.

        Raises:
            KeyError: If there is no such constraint.
            LiftRefusedError: If the principal may not lift it. Nothing changes.
        """
        target = f"constraint {constraint_id}"
        found = {item.id: item for item in await self.constraints()}.get(constraint_id)
        if found is None:
            raise KeyError(constraint_id)
        if found.lifted_at is not None:
            return found
        try:
            authorize_lift(found, principal)
        except LiftRefusedError as error:
            await self._record(principal, LIFT_TOOL, AuditOutcome.DENIED, target, str(error))
            raise
        at = self._clock()
        values = (principal.id, principal.kind.value, _micros(at), int(constraint_id))
        changed = await asyncio.to_thread(
            self._call, lambda connection: connection.execute(LIFT, values).rowcount
        )
        if changed == 0:
            settled = {item.id: item for item in await self.constraints()}[constraint_id]
            lifter = settled.lifted_by.id if settled.lifted_by is not None else "someone else"
            await self._record(
                principal, LIFT_TOOL, AuditOutcome.DENIED, target, f"already lifted by {lifter}"
            )
            return settled
        await self._record(principal, LIFT_TOOL, AuditOutcome.DONE, target, "")
        return Constraint(
            found.id,
            found.rule,
            found.reason,
            found.created_by,
            found.created_at,
            lifted_by=principal,
            lifted_at=at,
        )

    async def _record(
        self, principal: Principal, tool: str, outcome: AuditOutcome, target: str, detail: str
    ) -> None:
        """Record one attempt in the audit trail, if there is one.

        Args:
            principal: Who attempted it.
            tool: Whether it added or lifted a constraint.
            outcome: Whether it went through or was refused.
            target: The constraint it acted on, or an empty string.
            detail: Why it was refused, or what kind of constraint it added.
        """
        if self._audit is None:
            return
        event = AuditEvent(
            agent_id=_audit_id(principal),
            tool=tool,
            outcome=outcome,
            at=self._clock(),
            target=target,
            detail=detail,
            writes=True,
        )
        await self._audit.record(event)
