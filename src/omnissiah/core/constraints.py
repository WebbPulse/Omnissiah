"""Cross-area constraints the hub SME keeps and every area SME checks before it lands work.

The hub SME (`omnissiah.core.hub`) records constraints that no single area can see, and an
area SME checks them before it merges a pull request or cuts a release. Two kinds exist:

- A `ReleaseFreeze` stops merges into a branch of one repository, or every branch of it,
  until it is lifted or expires: "freeze product X's staging while its release e2e runs".
- A `SameRelease` ties changes together so they ship in one release: "this fix must ship
  in the same release as these pull requests". A member may merge only once every other
  member is ready or merged, and a release that carries some members must carry them all.

A store row that can no longer be read becomes an `UnreadableRule`, which fails closed: it
blocks every merge and release until a person, or the agent that recorded it, lifts it.

Constraints live in a configured `ConstraintStore`, never in a product repository, so
people can read, add and lift them as well as agents. A person may lift any constraint;
an agent may lift only the ones it recorded. `ConstraintGate` is the seam the merge and
release judgment calls: the forge's own rules stay the hard floor, and a constraint that
blocks is one more reason above it to defer.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol, cast

from omnissiah.core.ownership import Principal, PrincipalKind

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping

MIN_SAME_RELEASE_MEMBERS: Final = 2


class ConstraintKind(StrEnum):
    """The kinds of cross-area constraint.

    Attributes:
        RELEASE_FREEZE: A `ReleaseFreeze`.
        SAME_RELEASE: A `SameRelease`.
        UNREADABLE: A stored constraint that can no longer be read, an `UnreadableRule`.
    """

    RELEASE_FREEZE = "release_freeze"
    SAME_RELEASE = "same_release"
    UNREADABLE = "unreadable"


class GatedAction(StrEnum):
    """The actions a constraint can block.

    Attributes:
        MERGE: Merging one pull request into its base branch.
        RELEASE: Promoting a set of changes into a release branch.
    """

    MERGE = "merge"
    RELEASE = "release"


class ChangeState(StrEnum):
    """How far a change tied by a same-release constraint has got.

    Attributes:
        OPEN: Not ready to merge, or unknown.
        READY: Ready to merge, with nothing but the constraint holding it back.
        MERGED: Already merged.
    """

    OPEN = "open"
    READY = "ready"
    MERGED = "merged"


class LiftRefusedError(Exception):
    """A principal tried to lift a constraint it has no right to lift."""


def change_ref(repo: str, number: int) -> str:
    """Name one pull request the way constraints refer to it.

    Args:
        repo: The repository as `owner/name`.
        number: The pull request number.

    Returns:
        `owner/name#number`, lower-cased so that references compare case-insensitively.
    """
    return f"{repo.casefold()}#{number}"


def _normalize_ref(ref: str) -> str:
    """Lower-case a change reference so that references compare case-insensitively.

    Args:
        ref: A reference such as `Owner/Repo#12`.

    Returns:
        The lower-cased reference.
    """
    return ref.strip().casefold()


@dataclass(frozen=True, slots=True)
class ReleaseFreeze:
    """No merges into a branch of one repository while the freeze holds.

    Attributes:
        repo: The repository as `owner/name`, matched case-insensitively.
        branch: The frozen branch, or None to freeze every branch of the repository.
        until: When the freeze expires on its own, or None to hold until it is lifted.
    """

    repo: str
    branch: str | None = None
    until: datetime | None = None

    def __post_init__(self) -> None:
        """Check the freeze names a repository and, if it ends, a timezone-aware end.

        Raises:
            ValueError: If the repository is blank or `until` is timezone-naive.
        """
        if not self.repo.strip():
            msg = "a release freeze needs a repo"
            raise ValueError(msg)
        if self.until is not None and self.until.utcoffset() is None:
            msg = "a release freeze's until must be timezone-aware"
            raise ValueError(msg)

    def covers(self, repo: str, branch: str) -> bool:
        """Tell whether the freeze covers a branch.

        Args:
            repo: The repository as `owner/name`.
            branch: The branch an action lands on.

        Returns:
            True if the repository matches and the freeze names that branch or none.
        """
        same_repo = self.repo.casefold() == repo.casefold()
        return same_repo and (self.branch is None or self.branch == branch)


@dataclass(frozen=True, slots=True)
class SameRelease:
    """Changes that must ship in one release, all or none.

    Attributes:
        members: The changes, as `change_ref` names them.
    """

    members: frozenset[str]

    def __post_init__(self) -> None:
        """Normalize the members and check there are enough to tie together.

        Raises:
            ValueError: If fewer than two distinct changes are named.
        """
        normalized = frozenset(_normalize_ref(member) for member in self.members if member.strip())
        if len(normalized) < MIN_SAME_RELEASE_MEMBERS:
            msg = "a same-release constraint ties together at least two changes"
            raise ValueError(msg)
        object.__setattr__(self, "members", normalized)


@dataclass(frozen=True, slots=True)
class UnreadableRule:
    """A stored constraint whose rule can no longer be read.

    It is never recorded, only read back: a store reports a row it cannot parse as one,
    so that the row blocks every action rather than vanishing or breaking every read.

    Attributes:
        detail: Why it could not be read.
    """

    detail: str


type Rule = ReleaseFreeze | SameRelease
type StoredRule = Rule | UnreadableRule


@dataclass(frozen=True, slots=True)
class Constraint:
    """One recorded constraint.

    Attributes:
        id: The store's identifier for it.
        rule: What it constrains.
        reason: Why it holds, in words a person reads on a blocked merge.
        created_by: Who recorded it.
        created_at: When it was recorded.
        lifted_by: Who lifted it, or None while it stands.
        lifted_at: When it was lifted, or None while it stands.
    """

    id: str
    rule: StoredRule
    reason: str
    created_by: Principal
    created_at: datetime
    lifted_by: Principal | None = None
    lifted_at: datetime | None = None

    @property
    def kind(self) -> ConstraintKind:
        """The kind of constraint its rule makes it."""
        if isinstance(self.rule, ReleaseFreeze):
            return ConstraintKind.RELEASE_FREEZE
        if isinstance(self.rule, SameRelease):
            return ConstraintKind.SAME_RELEASE
        return ConstraintKind.UNREADABLE

    def active(self, now: datetime) -> bool:
        """Tell whether the constraint holds at a moment.

        Args:
            now: The moment, timezone-aware.

        Returns:
            False once it is lifted, or once a freeze's `until` has passed.
        """
        if self.lifted_at is not None:
            return False
        if isinstance(self.rule, ReleaseFreeze) and self.rule.until is not None:
            return now < self.rule.until
        return True


@dataclass(frozen=True, slots=True)
class GateRequest:
    """An action an SME is about to take, for the constraints to judge.

    Attributes:
        action: Whether it merges a pull request or cuts a release.
        repo: The repository as `owner/name`.
        branch: The branch the action lands on: a merge's base, or a release's target.
        changes: The changes the action lands, as `change_ref` names them: the one pull
            request a merge lands, or every change a release carries.
    """

    action: GatedAction
    repo: str
    branch: str
    changes: frozenset[str]


@dataclass(frozen=True, slots=True)
class Block:
    """One constraint that blocks an action.

    Attributes:
        constraint_id: The blocking constraint.
        reason: Why it blocks, naming the constraint's own reason.
    """

    constraint_id: str
    reason: str


def _freeze_block(
    constraint: Constraint, rule: ReleaseFreeze, request: GateRequest
) -> Block | None:
    """Judge one freeze against an action.

    Args:
        constraint: The constraint.
        rule: Its freeze.
        request: The action.

    Returns:
        The block, or None if the freeze does not cover the action's branch.
    """
    if not rule.covers(request.repo, request.branch):
        return None
    target = f"{request.repo}@{request.branch}"
    return Block(constraint.id, f"{target} is frozen: {constraint.reason}")


def _same_release_block(
    constraint: Constraint,
    rule: SameRelease,
    request: GateRequest,
    states: Mapping[str, ChangeState],
) -> Block | None:
    """Judge one same-release constraint against an action.

    Args:
        constraint: The constraint.
        rule: Its members.
        request: The action.
        states: How far each member has got; a member left out counts as open.

    Returns:
        The block, or None if the action lands no member, or lands them consistently.
    """
    landing = frozenset(_normalize_ref(change) for change in request.changes) & rule.members
    if not landing:
        return None
    if request.action is GatedAction.RELEASE:
        missing = rule.members - landing
    else:
        missing = frozenset(
            member
            for member in rule.members - landing
            if states.get(member, ChangeState.OPEN) is ChangeState.OPEN
        )
    if not missing:
        return None
    waiting = ", ".join(sorted(missing))
    verb = "is not in this release" if request.action is GatedAction.RELEASE else "is not ready"
    return Block(
        constraint.id,
        f"must ship in the same release as {waiting}, which {verb}: {constraint.reason}",
    )


def blocks(
    constraints: Iterable[Constraint],
    request: GateRequest,
    states: Mapping[str, ChangeState],
    now: datetime,
) -> tuple[Block, ...]:
    """Find every active constraint that blocks an action.

    Args:
        constraints: The recorded constraints, lifted or not.
        request: The action an SME is about to take.
        states: How far each same-release member has got, by `change_ref`.
        now: The current time, timezone-aware.

    Returns:
        One block per active constraint that blocks the action, ordered by constraint id.
        Empty when the action may go ahead.
    """
    found: list[Block] = []
    known = {_normalize_ref(change): state for change, state in states.items()}
    for constraint in constraints:
        if not constraint.active(now):
            continue
        rule = constraint.rule
        if isinstance(rule, ReleaseFreeze):
            block = _freeze_block(constraint, rule, request)
        elif isinstance(rule, SameRelease):
            block = _same_release_block(constraint, rule, request, known)
        else:
            block = Block(
                constraint.id,
                f"constraint {constraint.id} cannot be read ({rule.detail}), so it blocks "
                f"every merge and release until it is lifted: {constraint.reason}",
            )
        if block is not None:
            found.append(block)
    return tuple(sorted(found, key=lambda block: block.constraint_id))


def authorize_lift(constraint: Constraint, principal: Principal) -> None:
    """Refuse a lift the principal has no right to make.

    Args:
        constraint: The constraint to lift.
        principal: Who is lifting it.

    Raises:
        LiftRefusedError: If an agent tries to lift a constraint someone else recorded.
    """
    if principal.kind is PrincipalKind.PERSON or principal == constraint.created_by:
        return
    msg = (
        f"{principal.id!r} may not lift constraint {constraint.id}, which "
        f"{constraint.created_by.id!r} recorded; only a person or its author may lift it"
    )
    raise LiftRefusedError(msg)


def rule_document(rule: Rule) -> dict[str, object]:
    """Serialize a rule for a store.

    Args:
        rule: The rule.

    Returns:
        A JSON-ready mapping, tagged with the rule's kind.
    """
    if isinstance(rule, ReleaseFreeze):
        return {
            "kind": ConstraintKind.RELEASE_FREEZE.value,
            "repo": rule.repo,
            "branch": rule.branch,
            "until": None if rule.until is None else rule.until.isoformat(),
        }
    return {"kind": ConstraintKind.SAME_RELEASE.value, "members": sorted(rule.members)}


def _until(value: object) -> datetime | None:
    """Read a freeze's stored end.

    Args:
        value: The stored value: None, or a timezone-aware ISO 8601 time.

    Returns:
        The end, or None for a freeze that holds until it is lifted.

    Raises:
        ValueError: If the value is not a timezone-aware ISO 8601 time.
    """
    if value is None:
        return None
    msg = "a release freeze's until must be a timezone-aware ISO 8601 time"
    try:
        until = datetime.fromisoformat(value if isinstance(value, str) else "")
    except ValueError as error:
        raise ValueError(msg) from error
    if until.tzinfo is None:
        raise ValueError(msg)
    return until


def rule_from_document(document: Mapping[str, object]) -> Rule:
    """Rebuild a rule that `rule_document` serialized.

    Args:
        document: The mapping.

    Returns:
        The rule.

    Raises:
        ValueError: If the mapping is not a serialized rule.
    """
    kind = document.get("kind")
    if kind == ConstraintKind.RELEASE_FREEZE.value:
        repo, branch, until = document.get("repo"), document.get("branch"), document.get("until")
        if not isinstance(repo, str) or not isinstance(branch, str | None):
            msg = "a release freeze needs a repo and an optional branch"
            raise ValueError(msg)
        return ReleaseFreeze(repo, branch, _until(until))
    if kind == ConstraintKind.SAME_RELEASE.value:
        members = document.get("members")
        if not isinstance(members, list):
            msg = "a same-release constraint needs its members"
            raise ValueError(msg)
        return SameRelease(frozenset(str(member) for member in cast("list[object]", members)))
    msg = f"unknown constraint kind {kind!r}"
    raise ValueError(msg)


class ConstraintStore(Protocol):
    """Where cross-area constraints are kept, readable and editable by people and agents."""

    async def add(self, rule: Rule, reason: str, principal: Principal) -> Constraint:
        """Record a new constraint.

        Args:
            rule: What it constrains.
            reason: Why it holds.
            principal: Who records it.

        Returns:
            The recorded constraint.
        """
        ...

    async def lift(self, constraint_id: str, principal: Principal) -> Constraint:
        """Lift a standing constraint.

        Args:
            constraint_id: The constraint.
            principal: Who lifts it.

        Returns:
            The lifted constraint.

        Raises:
            KeyError: If there is no such constraint.
            LiftRefusedError: If the principal may not lift it.
        """
        ...

    async def constraints(self) -> list[Constraint]:
        """Read every recorded constraint, lifted ones included.

        Returns:
            The constraints, oldest first.
        """
        ...


type ChangeStates = Callable[[frozenset[str]], Awaitable[Mapping[str, ChangeState]]]


class MergeGate(Protocol):
    """What the merge and release judgment asks before it lands work."""

    async def check(self, request: GateRequest) -> tuple[Block, ...]:
        """Find what blocks an action.

        Args:
            request: The action an SME is about to take.

        Returns:
            Every block, or nothing when the action may go ahead.
        """
        ...


class ConstraintGate:
    """A `MergeGate` that judges actions against the constraints in a store."""

    def __init__(
        self, store: ConstraintStore, states: ChangeStates, clock: Callable[[], datetime]
    ) -> None:
        """Create the gate.

        Args:
            store: Where the constraints are kept.
            states: Reads how far each named change has got, from the forge.
            clock: Returns the current time, timezone-aware.
        """
        self._store = store
        self._states = states
        self._clock = clock

    async def check(self, request: GateRequest) -> tuple[Block, ...]:
        """Find the active constraints that block an action.

        Args:
            request: The action an SME is about to take.

        Returns:
            Every block, ordered by constraint id, or nothing when it may go ahead.
        """
        now = self._clock()
        active = [item for item in await self._store.constraints() if item.active(now)]
        members = frozenset(
            member
            for item in active
            if isinstance(item.rule, SameRelease)
            for member in item.rule.members
        )
        states: Mapping[str, ChangeState] = await self._states(members) if members else {}
        return blocks(active, request, states, now)
