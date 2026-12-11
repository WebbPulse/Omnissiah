"""Tests for the local constraint store: durable rows, lift rules and the audit trail."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from omnissiah.core.constraints import (
    ConstraintStore,
    LiftRefusedError,
    ReleaseFreeze,
    SameRelease,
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
OWNER = Principal("alice")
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
