"""Reading constraint tool arguments, rendering constraints, and judging a merge against them.

The workspace hub SME records, lists and lifts cross-area constraints through the tools
named in `CONSTRAINT_TOOLS`; this module turns their arguments into rules and their results
into plain mappings. `merge_blocks` is what the merge path asks before it lands a pull
request: a feature merge is judged as a merge into its base branch, and a release pull
request, one whose head is a release branch, as a release out of its head into its base.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Final

from omnissiah.core.constraints import (
    Block,
    ChangeState,
    Constraint,
    ConstraintGate,
    ConstraintKind,
    GatedAction,
    GateRequest,
    ReleaseFreeze,
    Rule,
    SameRelease,
    UnreadableRule,
    change_ref,
)
from omnissiah.core.models import MERGEABLE_STATES, PullRequestState
from omnissiah.tools.arguments import optional_text, strings, text

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from omnissiah.core.constraints import ConstraintStore
    from omnissiah.core.models import PullRequest
    from omnissiah.tools.arguments import Arguments
    from omnissiah.tools.context import ToolContext

CONSTRAINT_TOOLS: Final = frozenset({"add_constraint", "lift_constraint", "list_constraints"})
RULE_KINDS: Final = (ConstraintKind.RELEASE_FREEZE.value, ConstraintKind.SAME_RELEASE.value)


def parse_until(value: str) -> datetime:
    """Read a freeze's end from an ISO 8601 time that names its offset.

    Args:
        value: The time, such as `2026-12-24T17:00:00+00:00`.

    Returns:
        The end, timezone-aware.

    Raises:
        ValueError: If the value is not ISO 8601 or names no offset.
    """
    msg = (
        "until must be an ISO 8601 time with an offset, such as 2026-12-24T17:00:00Z, "
        f"not {value!r}"
    )
    try:
        until = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(msg) from error
    if until.utcoffset() is None:
        raise ValueError(msg)
    return until


def rule_from_arguments(arguments: Arguments) -> Rule:
    """Build the rule an `add_constraint` call describes.

    Args:
        arguments: `kind`, then `repo`, `branch` and `until` for a freeze, or `members` for
            a same-release tie.

    Returns:
        The rule.

    Raises:
        ValueError: If the kind is unknown, a field is missing, or `until` is malformed.
    """
    kind = text(arguments, "kind")
    if kind == ConstraintKind.RELEASE_FREEZE.value:
        until = optional_text(arguments, "until")
        return ReleaseFreeze(
            text(arguments, "repo"),
            optional_text(arguments, "branch"),
            None if until is None else parse_until(until),
        )
    if kind == ConstraintKind.SAME_RELEASE.value:
        return SameRelease(frozenset(strings(arguments, "members")))
    msg = f"kind must be one of {', '.join(RULE_KINDS)}, not {kind!r}"
    raise ValueError(msg)


def describe_rule(constraint: Constraint) -> dict[str, object]:
    """Render a constraint's rule as a plain mapping.

    Args:
        constraint: The constraint.

    Returns:
        The rule's fields, with its kind.
    """
    rule = constraint.rule
    if isinstance(rule, ReleaseFreeze):
        return {
            "repo": rule.repo,
            "branch": rule.branch,
            "until": None if rule.until is None else rule.until.isoformat(),
        }
    if isinstance(rule, SameRelease):
        return {"members": sorted(rule.members)}
    unreadable: UnreadableRule = rule
    return {"detail": unreadable.detail}


def render_constraint(constraint: Constraint, now: datetime) -> dict[str, object]:
    """Render a constraint for a tool result.

    Args:
        constraint: The constraint.
        now: The current time, to say whether it still holds.

    Returns:
        Its id, kind, rule, reason, who recorded and lifted it and when, and whether it is
        active.
    """
    return {
        "id": constraint.id,
        "kind": constraint.kind.value,
        "rule": describe_rule(constraint),
        "reason": constraint.reason,
        "created_by": constraint.created_by.id,
        "created_at": constraint.created_at.isoformat(),
        "lifted_by": None if constraint.lifted_by is None else constraint.lifted_by.id,
        "lifted_at": None if constraint.lifted_at is None else constraint.lifted_at.isoformat(),
        "active": constraint.active(now),
    }


def _split_ref(ref: str) -> tuple[str, int] | None:
    """Split a change reference into its repository and number.

    Args:
        ref: A reference such as `owner/name#12`.

    Returns:
        The repository and number, or None if the reference is not of that form.
    """
    repo, _, number = ref.rpartition("#")
    if not repo or not number.isdigit():
        return None
    return repo, int(number)


class ForgeChangeStates:
    """Reads how far each change a same-release constraint names has got, from the forge.

    A change in a repository the SME cannot reach, or one the forge does not hold, counts
    as open. Each change is read once per instance.
    """

    def __init__(self, context: ToolContext) -> None:
        """Create the reader.

        Args:
            context: The SME's repositories.
        """
        self._context = context
        self._known: dict[str, ChangeState] = {}

    async def __call__(self, refs: frozenset[str]) -> Mapping[str, ChangeState]:
        """Read the state of each change.

        Args:
            refs: The changes, as `change_ref` names them.

        Returns:
            Each change's state.
        """
        for ref in refs - self._known.keys():
            self._known[ref] = await self._read(ref)
        return {ref: self._known[ref] for ref in refs}

    async def _read(self, ref: str) -> ChangeState:
        """Read one change's state.

        Args:
            ref: The change.

        Returns:
            Merged, ready when it is open, not a draft and mergeable, or open otherwise.
        """
        split = _split_ref(ref)
        if split is None:
            return ChangeState.OPEN
        repo, number = split
        try:
            pull_request = await self._context.repo(repo).forge.get_pull_request(number)
        except KeyError:
            return ChangeState.OPEN
        if pull_request.state is PullRequestState.MERGED:
            return ChangeState.MERGED
        ready = (
            pull_request.state is PullRequestState.OPEN
            and not pull_request.draft
            and pull_request.merge_state in MERGEABLE_STATES
        )
        return ChangeState.READY if ready else ChangeState.OPEN


async def _released_changes(
    store: ConstraintStore, states: ForgeChangeStates, repo: str, now: datetime
) -> frozenset[str]:
    """Find the same-release members a release out of a repository would carry.

    Args:
        store: Where the constraints are kept.
        states: Reads each member's state.
        repo: The repository being released.
        now: The current time.

    Returns:
        The active same-release members in the repository that have already merged.
    """
    members = frozenset(
        member
        for constraint in await store.constraints()
        if constraint.active(now) and isinstance(constraint.rule, SameRelease)
        for member in constraint.rule.members
        if (_split_ref(member) or ("", 0))[0] == repo.casefold()
    )
    if not members:
        return frozenset()
    known = await states(members)
    return frozenset(member for member, state in known.items() if state is ChangeState.MERGED)


async def merge_blocks(
    context: ToolContext,
    clock: Callable[[], datetime],
    repo: str,
    pull_request: PullRequest,
    release_heads: frozenset[str],
) -> tuple[Block, ...]:
    """Find every active constraint that blocks merging a pull request.

    Args:
        context: The SME, with the constraint store and its repositories.
        clock: Returns the current time, timezone-aware.
        repo: The repository as `owner/name`.
        pull_request: The pull request about to merge.
        release_heads: The branches a release pull request comes from.

    Returns:
        Every block, or nothing when no store is configured or nothing blocks.

    Raises:
        Exception: Whatever reading the store raised, so the caller can fail closed.
    """
    store = context.constraints
    if store is None:
        return ()
    states = ForgeChangeStates(context)
    gate = ConstraintGate(store, states, clock)
    own = change_ref(repo, pull_request.number)
    if pull_request.head_ref not in release_heads:
        return await gate.check(
            GateRequest(GatedAction.MERGE, repo, pull_request.base_ref, frozenset({own}))
        )
    changes = frozenset({own}) | await _released_changes(store, states, repo, clock())
    found: dict[str, Block] = {}
    for branch in (pull_request.base_ref, pull_request.head_ref):
        for block in await gate.check(GateRequest(GatedAction.RELEASE, repo, branch, changes)):
            found.setdefault(block.constraint_id, block)
    return tuple(found[key] for key in sorted(found))


def denial(blocks: tuple[Block, ...], constraints: Mapping[str, Constraint]) -> str:
    """Explain why a merge is refused, and what the SME does next.

    Args:
        blocks: What blocks the merge.
        constraints: The recorded constraints by id, to tell which freezes never end.

    Returns:
        The reasons, with the instruction to comment and, for a freeze with no end,
        escalate.
    """
    reasons = "; ".join(f"constraint {block.constraint_id}: {block.reason}" for block in blocks)
    endless = any(
        isinstance(rule, ReleaseFreeze) and rule.until is None
        for rule in (
            constraints[block.constraint_id].rule
            for block in blocks
            if block.constraint_id in constraints
        )
    )
    advice = (
        "Comment the reason on the issue and defer the merge. The freeze has no end, so "
        "escalate with escalate_decision asking the owner whether it can be lifted."
        if endless
        else "Comment the reason on the issue and defer the merge until the constraint "
        "expires or is lifted."
    )
    return f"an active hub constraint forbids this merge: {reasons}. {advice}"
