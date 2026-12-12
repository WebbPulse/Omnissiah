"""People's side of the hub's cross-area constraints: list, add and lift them, owner-checked.

The CLI (`omnissiah constraints`) and the local UI's constraints section both go through
`ConstraintService`, over the same `SqliteConstraintStore` the hub SME writes. Anyone who
runs Omnissiah may read the constraints. Only the owner of the ownership config, or one of
its designated writers, may add or lift one, as for the ownership config itself; a refused
write changes nothing and is recorded in the audit trail with who tried, and an allowed one
is recorded by the store.
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Literal

from pydantic import AwareDatetime, Field

from omnissiah.core.constraints import (
    Constraint,
    ConstraintKind,
    ReleaseFreeze,
    Rule,
    SameRelease,
)
from omnissiah.core.models import AgentId, AuditEvent, AuditOutcome
from omnissiah.core.ownership import Principal, PrincipalKind
from omnissiah.local.audit_store import SqliteAuditSink
from omnissiah.local.config_service import View
from omnissiah.local.constraint_store import ADD_TOOL, LIFT_TOOL, SqliteConstraintStore
from omnissiah.local.ownership_store import SqliteOwnershipStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

NO_OWNER: Final = (
    "no ownership config has been written yet, so nobody may change constraints; write one "
    "with `omnissiah ownership set` first"
)


class ConstraintRefusedError(Exception):
    """A person who is neither the owner nor a designated writer tried to change constraints."""


class ConstraintView(View):
    """One recorded constraint, as people read it.

    Attributes:
        id: The constraint's id.
        kind: `release_freeze`, `same_release`, or `unreadable` for a row that no longer parses.
        repo: The frozen repository, for a freeze.
        branch: The frozen branch, or None for every branch or another kind.
        until: When a freeze ends on its own, or None.
        members: The pull requests a same-release constraint ties, as `owner/name#N`.
        detail: Why an unreadable constraint cannot be read, or None.
        reason: Why the constraint holds.
        created_by: Who recorded it.
        created_at: When it was recorded.
        lifted_by: Who lifted it, or None while it stands.
        lifted_at: When it was lifted, or None.
        active: Whether it blocks merges now.
    """

    id: str
    kind: Literal["release_freeze", "same_release", "unreadable"]
    repo: str | None = None
    branch: str | None = None
    until: datetime | None = None
    members: tuple[str, ...] = ()
    detail: str | None = None
    reason: str
    created_by: str
    created_at: datetime
    lifted_by: str | None = None
    lifted_at: datetime | None = None
    active: bool


class ConstraintsView(View):
    """Every recorded constraint and whether the person asking may change them.

    Attributes:
        constraints: The constraints, oldest first, lifted ones included.
        principal: The person the service acts as.
        may_write: Whether that person may add and lift constraints.
    """

    constraints: tuple[ConstraintView, ...]
    principal: str
    may_write: bool


class NewConstraint(View):
    """A constraint to record.

    Attributes:
        kind: `release_freeze` or `same_release`.
        reason: Why it holds, shown to every SME it blocks.
        repo: For a freeze, the repository as `owner/name`.
        branch: For a freeze, the frozen branch, or None for every branch.
        until: For a freeze, when it ends on its own, with its offset; None to hold until lifted.
        members: For a same-release tie, at least two pull requests as `owner/name#N`.
    """

    kind: Literal["release_freeze", "same_release"]
    reason: str = Field(min_length=1)
    repo: str | None = None
    branch: str | None = None
    until: AwareDatetime | None = None
    members: tuple[str, ...] = ()

    def rule(self) -> Rule:
        """Build the rule this constraint describes.

        Returns:
            The rule.

        Raises:
            ValueError: If a freeze names no repository or a tie fewer than two changes.
        """
        if self.kind == ConstraintKind.RELEASE_FREEZE.value:
            if self.repo is None:
                msg = "a release freeze needs a repo"
                raise ValueError(msg)
            return ReleaseFreeze(self.repo, self.branch or None, self.until)
        return SameRelease(frozenset(self.members))


def constraint_view(constraint: Constraint, now: datetime) -> ConstraintView:
    """Render one constraint for people.

    Args:
        constraint: The constraint.
        now: The current time, to say whether it is active.

    Returns:
        The view.
    """
    rule = constraint.rule
    fields: dict[str, object] = {}
    if isinstance(rule, ReleaseFreeze):
        fields = {"repo": rule.repo, "branch": rule.branch, "until": rule.until}
    elif isinstance(rule, SameRelease):
        fields = {"members": tuple(sorted(rule.members))}
    else:
        fields = {"detail": rule.detail}
    return ConstraintView.model_validate(
        {
            "id": constraint.id,
            "kind": constraint.kind.value,
            "reason": constraint.reason,
            "created_by": constraint.created_by.id,
            "created_at": constraint.created_at,
            "lifted_by": None if constraint.lifted_by is None else constraint.lifted_by.id,
            "lifted_at": constraint.lifted_at,
            "active": constraint.active(now),
            **fields,
        }
    )


def _now() -> datetime:
    """Read the current time.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


class ConstraintService:
    """Lists, adds and lifts constraints in a data directory as one person."""

    def __init__(
        self,
        data_dir: Path,
        principal: Principal,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        """Bind the service to a data directory and a person.

        Args:
            data_dir: The local-mode data directory holding the stores.
            principal: The person acting.
            clock: Returns the current time.
        """
        self._data_dir = data_dir
        self._principal = principal
        self._clock = clock

    async def _may_write(self) -> tuple[bool, str]:
        """Tell whether the person may change constraints.

        Returns:
            Whether they may, and why not when they may not.
        """
        if self._principal.kind is not PrincipalKind.PERSON:
            return False, "only a person may change constraints here"
        with closing(SqliteOwnershipStore(self._data_dir)) as ownership:
            config = await ownership.current()
        if config is None:
            return False, NO_OWNER
        if not config.may_write(self._principal):
            return False, (
                f"{self._principal.id!r} is neither the owner nor a designated writer of the "
                "ownership config, so may not change constraints"
            )
        return True, ""

    async def _require_writer(self, tool: str, target: str) -> None:
        """Refuse a write the person has no right to make, and audit the refusal.

        Args:
            tool: The write, as the audit trail names it.
            target: The constraint it acts on, or an empty string.

        Raises:
            ConstraintRefusedError: If the person may not change constraints.
        """
        allowed, why = await self._may_write()
        if allowed:
            return
        with closing(SqliteAuditSink(self._data_dir)) as audit:
            await audit.record(
                AuditEvent(
                    agent_id=AgentId(f"{PrincipalKind.PERSON.value}:{self._principal.id}"),
                    tool=tool,
                    outcome=AuditOutcome.DENIED,
                    at=self._clock(),
                    target=target,
                    detail=why,
                    writes=True,
                )
            )
        raise ConstraintRefusedError(why)

    async def constraints(self) -> ConstraintsView:
        """Read every constraint.

        Returns:
            The constraints, oldest first, and whether the person may change them.
        """
        with closing(SqliteConstraintStore(self._data_dir)) as store:
            recorded = await store.constraints()
        now = self._clock()
        allowed, _ = await self._may_write()
        return ConstraintsView(
            constraints=tuple(constraint_view(item, now) for item in recorded),
            principal=self._principal.id,
            may_write=allowed,
        )

    async def add(self, new: NewConstraint) -> ConstraintView:
        """Record a constraint.

        Args:
            new: The constraint.

        Returns:
            The recorded constraint.

        Raises:
            ConstraintRefusedError: If the person may not change constraints.
            ValueError: If the rule is incomplete or the reason is blank.
        """
        rule = new.rule()
        await self._require_writer(ADD_TOOL, "")
        with (
            closing(SqliteAuditSink(self._data_dir)) as audit,
            closing(SqliteConstraintStore(self._data_dir, audit, self._clock)) as store,
        ):
            added = await store.add(rule, new.reason, self._principal)
        return constraint_view(added, self._clock())

    async def lift(self, constraint_id: str) -> ConstraintView:
        """Lift a constraint.

        Args:
            constraint_id: The constraint.

        Returns:
            The lifted constraint.

        Raises:
            ConstraintRefusedError: If the person may not change constraints.
            KeyError: If there is no such constraint.
        """
        await self._require_writer(LIFT_TOOL, constraint_id)
        with (
            closing(SqliteAuditSink(self._data_dir)) as audit,
            closing(SqliteConstraintStore(self._data_dir, audit, self._clock)) as store,
        ):
            lifted = await store.lift(constraint_id, self._principal)
        return constraint_view(lifted, self._clock())
