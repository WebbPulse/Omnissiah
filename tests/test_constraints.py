"""Tests for cross-area constraints: release freezes, same-release ties and the merge gate."""

from collections.abc import Mapping
from datetime import datetime, timedelta

import pytest

from omnissiah.core.constraints import (
    ChangeState,
    Constraint,
    ConstraintGate,
    ConstraintKind,
    ConstraintStore,
    GatedAction,
    GateRequest,
    LiftRefusedError,
    MergeGate,
    ReleaseFreeze,
    Rule,
    SameRelease,
    StoredRule,
    UnreadableRule,
    authorize_lift,
    blocks,
    change_ref,
    rule_document,
    rule_from_document,
)
from omnissiah.core.ownership import Principal, PrincipalKind
from tests.fakes import EPOCH, InMemoryConstraintStore, ManualClock

HUB = Principal("workspace-acme", PrincipalKind.AGENT)
SHOP_SME = Principal("project-shop", PrincipalKind.AGENT)
OWNER = Principal("alice", PrincipalKind.PERSON)
SHOP_FIX = change_ref("acme/shop", 12)
MODULE_BUMP = change_ref("acme/modules", 40)


def _constraint(
    rule: StoredRule, constraint_id: str = "1", *, lifted_by: Principal | None = None
) -> Constraint:
    """Build a constraint the hub recorded at the epoch, lifted at the epoch if `lifted_by`."""
    lifted_at = None if lifted_by is None else EPOCH
    return Constraint(constraint_id, rule, "release e2e running", HUB, EPOCH, lifted_by, lifted_at)


def _merge(repo: str, branch: str = "staging", *changes: str) -> GateRequest:
    """Build a merge request."""
    return GateRequest(GatedAction.MERGE, repo, branch, frozenset(changes))


def _release(*changes: str) -> GateRequest:
    """Build a release of the shop repository."""
    return GateRequest(GatedAction.RELEASE, "acme/shop", "main", frozenset(changes))


def test_change_refs_are_case_insensitive() -> None:
    """A change is named the same however its repository is spelled."""
    assert change_ref("Acme/Shop", 12) == SHOP_FIX == "acme/shop#12"


@pytest.mark.parametrize("action", list(GatedAction))
def test_a_release_freeze_blocks_merges_and_releases_onto_its_branch(
    action: GatedAction,
) -> None:
    """A frozen branch takes neither a merge nor a release."""
    freeze = _constraint(ReleaseFreeze("acme/shop", "staging"))
    request = GateRequest(action, "ACME/shop", "staging", frozenset({SHOP_FIX}))
    (block,) = blocks([freeze], request, {}, EPOCH)
    assert block.constraint_id == "1"
    assert "ACME/shop@staging is frozen: release e2e running" in block.reason


def test_a_release_freeze_leaves_other_branches_and_repositories_alone() -> None:
    """A freeze on one branch does not hold another branch or repository."""
    freeze = _constraint(ReleaseFreeze("acme/shop", "staging"))
    assert blocks([freeze], _merge("acme/shop", "main"), {}, EPOCH) == ()
    assert blocks([freeze], _merge("acme/modules"), {}, EPOCH) == ()


def test_a_freeze_without_a_branch_holds_every_branch() -> None:
    """A repository-wide freeze blocks each branch."""
    freeze = _constraint(ReleaseFreeze("acme/shop"))
    assert blocks([freeze], _merge("acme/shop", "feature"), {}, EPOCH) != ()


def test_a_freeze_expires_and_a_lifted_constraint_blocks_nothing() -> None:
    """A freeze past its end, or lifted, no longer holds."""
    timed = _constraint(ReleaseFreeze("acme/shop", until=EPOCH + timedelta(hours=1)))
    assert blocks([timed], _merge("acme/shop"), {}, EPOCH) != ()
    assert blocks([timed], _merge("acme/shop"), {}, EPOCH + timedelta(hours=1)) == ()
    lifted = _constraint(ReleaseFreeze("acme/shop"), lifted_by=OWNER)
    assert blocks([lifted], _merge("acme/shop"), {}, EPOCH) == ()


def test_a_same_release_member_waits_to_merge_until_the_others_are_ready() -> None:
    """A tied change merges only once every other member is ready or merged."""
    tie = _constraint(SameRelease(frozenset({SHOP_FIX, MODULE_BUMP})))
    request = _merge("acme/shop", "staging", SHOP_FIX)
    (block,) = blocks([tie], request, {}, EPOCH)
    assert f"same release as {MODULE_BUMP}, which is not ready" in block.reason
    open_state = {MODULE_BUMP: ChangeState.OPEN}
    assert blocks([tie], request, open_state, EPOCH) != ()
    for state in (ChangeState.READY, ChangeState.MERGED):
        assert blocks([tie], request, {MODULE_BUMP: state}, EPOCH) == ()


def test_a_same_release_tie_ignores_changes_outside_it() -> None:
    """An unrelated merge passes a same-release tie."""
    tie = _constraint(SameRelease(frozenset({SHOP_FIX, MODULE_BUMP})))
    other = change_ref("acme/shop", 99)
    assert blocks([tie], _merge("acme/shop", "staging", other), {}, EPOCH) == ()


def test_a_release_carries_every_tied_change_or_none() -> None:
    """A release with only some members of a tie is blocked; all of them passes."""
    tie = _constraint(SameRelease(frozenset({SHOP_FIX, MODULE_BUMP})))
    states = {MODULE_BUMP: ChangeState.MERGED}
    (block,) = blocks([tie], _release(SHOP_FIX), states, EPOCH)
    assert "which is not in this release" in block.reason
    assert blocks([tie], _release(SHOP_FIX, MODULE_BUMP), {}, EPOCH) == ()
    assert blocks([tie], _release(change_ref("acme/shop", 3)), {}, EPOCH) == ()


def test_a_same_release_tie_needs_two_changes() -> None:
    """A tie of one change is refused."""
    with pytest.raises(ValueError, match="at least two changes"):
        SameRelease(frozenset({SHOP_FIX}))


def test_blocks_are_reported_in_constraint_order() -> None:
    """Every blocking constraint is reported, ordered by id."""
    freeze = _constraint(ReleaseFreeze("acme/shop"), "2")
    tie = _constraint(SameRelease(frozenset({SHOP_FIX, MODULE_BUMP})), "1")
    found = blocks([freeze, tie], _merge("acme/shop", "staging", SHOP_FIX), {}, EPOCH)
    assert [block.constraint_id for block in found] == ["1", "2"]


def test_a_person_lifts_any_constraint_and_an_agent_only_its_own() -> None:
    """Only a person or the constraint's author may lift it."""
    freeze = _constraint(ReleaseFreeze("acme/shop"))
    authorize_lift(freeze, OWNER)
    authorize_lift(freeze, HUB)
    with pytest.raises(LiftRefusedError, match="only a person or its author"):
        authorize_lift(freeze, SHOP_SME)


@pytest.mark.parametrize(
    "rule",
    [
        ReleaseFreeze("acme/shop"),
        ReleaseFreeze("acme/shop", "staging", EPOCH + timedelta(days=1)),
        SameRelease(frozenset({SHOP_FIX, MODULE_BUMP})),
    ],
)
def test_rules_round_trip_through_their_documents(rule: Rule) -> None:
    """A rule written to a document reads back unchanged."""
    assert rule_from_document(rule_document(rule)) == rule


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"kind": "release_freeze"}, "needs a repo"),
        ({"kind": "release_freeze", "repo": "a/b", "until": "soon"}, "ISO 8601"),
        ({"kind": "release_freeze", "repo": "a/b", "until": "2026-12-10T12:00"}, "ISO 8601"),
        ({"kind": "release_freeze", "repo": "a/b", "until": 3}, "ISO 8601"),
        ({"kind": "same_release"}, "needs its members"),
        ({"kind": "embargo"}, "unknown constraint kind"),
    ],
)
def test_malformed_rule_documents_are_refused(document: Mapping[str, object], message: str) -> None:
    """A document that does not describe a rule is refused."""
    with pytest.raises(ValueError, match=message):
        rule_from_document(document)


@pytest.mark.anyio
async def test_the_gate_reads_the_store_and_the_forge_states() -> None:
    """The merge gate blocks on stored constraints and clears once they are lifted."""
    clock = ManualClock()
    store: ConstraintStore = InMemoryConstraintStore(clock)
    asked: list[frozenset[str]] = []

    async def states(members: frozenset[str]) -> Mapping[str, ChangeState]:
        """Report every member open."""
        asked.append(members)
        return dict.fromkeys(members, ChangeState.OPEN)

    gate: MergeGate = ConstraintGate(store, states, clock)
    request = _merge("acme/shop", "staging", SHOP_FIX)
    assert await gate.check(request) == ()
    assert asked == []
    freeze = await store.add(ReleaseFreeze("acme/shop"), "release e2e running", HUB)
    assert freeze.kind is ConstraintKind.RELEASE_FREEZE
    tie = await store.add(SameRelease(frozenset({SHOP_FIX, MODULE_BUMP})), "one API", HUB)
    assert [block.constraint_id for block in await gate.check(request)] == ["1", "2"]
    assert asked == [frozenset({SHOP_FIX, MODULE_BUMP})]
    with pytest.raises(LiftRefusedError):
        await store.lift(freeze.id, SHOP_SME)
    await store.lift(freeze.id, OWNER)
    await store.lift(tie.id, HUB)
    assert await gate.check(request) == ()


def test_a_freeze_refuses_a_timezone_naive_end_or_a_blank_repository() -> None:
    """A freeze that could not be compared or stored safely is never built."""
    with pytest.raises(ValueError, match="timezone-aware"):
        ReleaseFreeze("acme/shop", until=datetime(2026, 12, 10, 12))  # noqa: DTZ001
    with pytest.raises(ValueError, match="needs a repo"):
        ReleaseFreeze(" ")


def test_an_unreadable_constraint_blocks_every_action_until_lifted() -> None:
    """A stored row that cannot be read fails closed, on any repository."""
    unreadable = _constraint(UnreadableRule("bad JSON"))
    assert unreadable.kind is ConstraintKind.UNREADABLE
    for request in (_merge("acme/modules"), _release(SHOP_FIX)):
        (block,) = blocks([unreadable], request, {}, EPOCH)
        assert "cannot be read (bad JSON)" in block.reason
    lifted = _constraint(UnreadableRule("bad JSON"), lifted_by=OWNER)
    assert blocks([lifted], _merge("acme/modules"), {}, EPOCH) == ()


def test_same_release_states_match_whatever_their_case() -> None:
    """A forge that reports a member in another case still clears the tie."""
    tie = _constraint(SameRelease(frozenset({SHOP_FIX, MODULE_BUMP})))
    states = {"Acme/Modules#40": ChangeState.READY}
    assert blocks([tie], _merge("acme/shop", "staging", "ACME/shop#12"), states, EPOCH) == ()
