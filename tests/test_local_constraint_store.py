"""Tests for the local constraint store: durable rows, lift rules and the audit trail."""

import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from omnissiah.core.constraints import (
    ChangeState,
    ConstraintGate,
    ConstraintKind,
    ConstraintStore,
    GatedAction,
    GateRequest,
    LiftRefusedError,
    ReleaseFreeze,
    SameRelease,
    UnreadableRule,
    change_ref,
)
from omnissiah.core.models import AuditOutcome
from omnissiah.core.ownership import Principal, PrincipalKind
from omnissiah.local.constraint_store import ADD_TOOL, LIFT_TOOL, SqliteConstraintStore
from tests.fakes import InMemoryAuditSink

pytestmark = [pytest.mark.anyio, pytest.mark.component]

AT = datetime(2026, 12, 10, 12, 0, 0, 123456, tzinfo=UTC)
HUB = Principal("workspace-acme", PrincipalKind.AGENT)
SHOP_SME = Principal("project-shop", PrincipalKind.AGENT)
OWNER = Principal("alice", PrincipalKind.PERSON)
FREEZE = ReleaseFreeze("acme/shop", "staging", AT + timedelta(hours=2))
TIE = SameRelease(frozenset({change_ref("acme/shop", 1), change_ref("acme/modules", 2)}))


def _store(tmp_path: Path, audit: InMemoryAuditSink | None = None) -> SqliteConstraintStore:
    """Open a store with a fixed clock."""
    return SqliteConstraintStore(tmp_path, audit, clock=lambda: AT)


async def test_constraints_survive_reopening_the_store(tmp_path: Path) -> None:
    """Each constraint is kept with who recorded it, when and why."""
    store: ConstraintStore = _store(tmp_path)
    freeze = await store.add(FREEZE, "release e2e running", HUB)
    tie = await store.add(TIE, "one API change", OWNER)
    assert (freeze.id, tie.id) == ("1", "2")
    reopened = _store(tmp_path)
    assert await reopened.constraints() == [freeze, tie]
    assert reopened.path == tmp_path / "constraints.sqlite3"
    first = (await reopened.constraints())[0]
    assert first.created_at == AT
    assert first.created_by == HUB
    assert first.rule == FREEZE


async def test_a_lift_keeps_the_row_and_records_who_lifted_it(tmp_path: Path) -> None:
    """A lifted constraint stays readable, inactive, with its lifter."""
    store = _store(tmp_path)
    freeze = await store.add(FREEZE, "release e2e running", HUB)
    lifted = await store.lift(freeze.id, OWNER)
    assert lifted.lifted_by == OWNER
    assert lifted.lifted_at == AT
    assert not lifted.active(AT)
    assert await store.constraints() == [lifted]
    assert await store.lift(freeze.id, SHOP_SME) == lifted


async def test_an_agent_may_lift_only_its_own_constraints(tmp_path: Path) -> None:
    """Another agent's lift is refused, audited, and changes nothing."""
    audit = InMemoryAuditSink()
    store = _store(tmp_path, audit)
    freeze = await store.add(FREEZE, "release e2e running", HUB)
    with pytest.raises(LiftRefusedError):
        await store.lift(freeze.id, SHOP_SME)
    assert await store.constraints() == [freeze]
    await store.lift(freeze.id, HUB)
    assert [(event.tool, event.outcome) for event in audit.events] == [
        (ADD_TOOL, AuditOutcome.DONE),
        (LIFT_TOOL, AuditOutcome.DENIED),
        (LIFT_TOOL, AuditOutcome.DONE),
    ]
    assert audit.events[1].agent_id == SHOP_SME.id
    assert audit.events[1].target == "constraint 1"


async def test_a_person_is_audited_as_a_person(tmp_path: Path) -> None:
    """A person's lift is recorded under `person:<id>`, never as an agent id."""
    audit = InMemoryAuditSink()
    store = _store(tmp_path, audit)
    freeze = await store.add(FREEZE, "release e2e running", HUB)
    await store.lift(freeze.id, OWNER)
    assert [event.agent_id for event in audit.events] == [HUB.id, "person:alice"]


async def test_a_constraint_needs_a_reason(tmp_path: Path) -> None:
    """A constraint with no reason is refused and not stored."""
    audit = InMemoryAuditSink()
    store = _store(tmp_path, audit)
    with pytest.raises(ValueError, match="needs a reason"):
        await store.add(FREEZE, "  ", HUB)
    assert await store.constraints() == []
    assert [event.outcome for event in audit.events] == [AuditOutcome.DENIED]


async def test_lifting_an_unknown_constraint_is_an_error(tmp_path: Path) -> None:
    """There is nothing to lift under an unknown id."""
    with pytest.raises(KeyError):
        await _store(tmp_path).lift("7", OWNER)


def _corrupt(tmp_path: Path, constraint_id: int, rule: str) -> None:
    """Overwrite one stored rule behind the store's back."""
    with sqlite3.connect(tmp_path / "constraints.sqlite3") as connection:
        connection.execute("UPDATE constraints SET rule = ? WHERE id = ?", (rule, constraint_id))
    connection.close()


async def _all_open(members: frozenset[str]) -> Mapping[str, ChangeState]:
    """Report every member open."""
    return dict.fromkeys(members, ChangeState.OPEN)


@pytest.mark.parametrize("rule", ["{not json", "[1, 2]", '{"kind": "embargo"}'])
async def test_a_corrupt_row_blocks_every_merge_without_hiding_the_others(
    tmp_path: Path, rule: str
) -> None:
    """An unreadable row fails closed, and every other constraint still reads and holds."""
    store = _store(tmp_path)
    await store.add(FREEZE, "release e2e running", HUB)
    tie = await store.add(TIE, "one API change", OWNER)
    _corrupt(tmp_path, 1, rule)
    first, second = await store.constraints()
    assert isinstance(first.rule, UnreadableRule)
    assert first.kind is ConstraintKind.UNREADABLE
    assert second == tie
    gate = ConstraintGate(store, _all_open, lambda: AT)
    unrelated = GateRequest(GatedAction.MERGE, "acme/other", "main", frozenset())
    (block,) = await gate.check(unrelated)
    assert block.constraint_id == "1"
    await store.lift("1", OWNER)
    assert await gate.check(unrelated) == ()


async def test_a_lift_that_loses_a_race_reports_the_winner(tmp_path: Path) -> None:
    """When another lift lands first, the second neither overwrites it nor claims it."""
    audit = InMemoryAuditSink()
    winner = Principal("bob", PrincipalKind.PERSON)

    def racing_clock() -> datetime:
        """Let another process lift the constraint while this lift is under way."""
        with sqlite3.connect(tmp_path / "constraints.sqlite3") as connection:
            connection.execute(
                "UPDATE constraints SET lifted_by = 'bob', lifted_by_kind = 'person', "
                "lifted_at = 0 WHERE id = 1 AND lifted_at IS NULL"
            )
        connection.close()
        return AT

    freeze = await _store(tmp_path).add(FREEZE, "release e2e running", HUB)
    store = SqliteConstraintStore(tmp_path, audit, clock=racing_clock)
    settled = await store.lift(freeze.id, OWNER)
    assert settled.lifted_by == winner
    assert [(event.outcome, event.detail) for event in audit.events] == [
        (AuditOutcome.DENIED, "already lifted by bob")
    ]
