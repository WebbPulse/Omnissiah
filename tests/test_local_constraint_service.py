"""Tests for the people's constraint service: listing, and owner-checked adds and lifts."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import pytest

from omnissiah.core.models import AuditOutcome
from omnissiah.core.ownership import Principal, PrincipalKind
from omnissiah.local.audit_store import AuditReader
from omnissiah.local.constraint_service import (
    NO_OWNER,
    ConstraintRefusedError,
    ConstraintService,
    NewConstraint,
)
from omnissiah.local.ownership_store import SqliteOwnershipStore

pytestmark = [pytest.mark.anyio, pytest.mark.component]

NOW: Final = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
OWNERSHIP: Final = """
version: 1
owner: alice
writers: [bob]
areas:
  - id: platform
    teams: [PLAT]
    scopes: [modules]
    default_scope: modules
"""
ALICE: Final = Principal("alice", PrincipalKind.PERSON)
BOB: Final = Principal("bob", PrincipalKind.PERSON)
MALLORY: Final = Principal("mallory", PrincipalKind.PERSON)
FREEZE: Final = NewConstraint(
    kind="release_freeze", reason="holiday freeze", repo="acme/app", branch="main"
)


async def _own(data_dir: Path) -> None:
    """Write an ownership config naming alice the owner and bob a writer."""
    with closing(SqliteOwnershipStore(data_dir, clock=lambda: NOW)) as store:
        await store.write(OWNERSHIP, ALICE)


def _service(data_dir: Path, principal: Principal) -> ConstraintService:
    """Open the service as a person with a fixed clock."""
    return ConstraintService(data_dir, principal, lambda: NOW)


async def test_the_owner_adds_lists_and_lifts_a_freeze(tmp_path: Path) -> None:
    """The owner records a freeze, sees it active, lifts it, and sees it inactive."""
    await _own(tmp_path)
    service = _service(tmp_path, ALICE)
    added = await service.add(FREEZE)
    assert (added.kind, added.repo, added.branch, added.active) == (
        "release_freeze",
        "acme/app",
        "main",
        True,
    )
    listed = await service.constraints()
    assert listed.may_write
    assert listed.principal == "alice"
    assert [item.id for item in listed.constraints] == [added.id]
    lifted = await service.lift(added.id)
    assert (lifted.active, lifted.lifted_by) == (False, "alice")


async def test_a_writer_records_a_same_release_tie(tmp_path: Path) -> None:
    """A designated writer may tie two pull requests into one release."""
    await _own(tmp_path)
    tie = NewConstraint(
        kind="same_release", reason="schema and code", members=("acme/app#2", "acme/api#1")
    )
    added = await _service(tmp_path, BOB).add(tie)
    assert added.members == ("acme/api#1", "acme/app#2")
    assert added.created_by == "bob"


async def test_a_freeze_with_an_end_expires(tmp_path: Path) -> None:
    """A freeze whose end has passed reads as inactive."""
    await _own(tmp_path)
    ended = FREEZE.model_copy(update={"until": NOW - timedelta(minutes=1)})
    added = await _service(tmp_path, ALICE).add(ended)
    assert not added.active


async def test_a_stranger_is_refused_and_audited(tmp_path: Path) -> None:
    """Someone neither owner nor writer cannot add, and the refusal is in the audit trail."""
    await _own(tmp_path)
    service = _service(tmp_path, MALLORY)
    with pytest.raises(ConstraintRefusedError, match="neither the owner"):
        await service.add(FREEZE)
    assert not (await service.constraints()).may_write
    assert (await service.constraints()).constraints == ()
    entries = (await AuditReader(tmp_path).page(agent="person:mallory")).entries
    assert [(entry.tool, entry.outcome) for entry in entries] == [
        ("add_constraint", AuditOutcome.DENIED)
    ]


async def test_a_stranger_cannot_lift(tmp_path: Path) -> None:
    """A lift by someone neither owner nor writer is refused and the freeze stands."""
    await _own(tmp_path)
    added = await _service(tmp_path, ALICE).add(FREEZE)
    with pytest.raises(ConstraintRefusedError):
        await _service(tmp_path, MALLORY).lift(added.id)
    (standing,) = (await _service(tmp_path, ALICE).constraints()).constraints
    assert standing.active


async def test_nobody_writes_without_an_ownership_config(tmp_path: Path) -> None:
    """With no ownership config, every write is refused with how to fix it."""
    service = _service(tmp_path, ALICE)
    with pytest.raises(ConstraintRefusedError) as refused:
        await service.add(FREEZE)
    assert str(refused.value) == NO_OWNER


async def test_lifting_an_unknown_constraint_is_a_key_error(tmp_path: Path) -> None:
    """The owner lifting an id that was never recorded gets a KeyError."""
    await _own(tmp_path)
    with pytest.raises(KeyError):
        await _service(tmp_path, ALICE).lift("missing")


async def test_a_freeze_needs_a_repository(tmp_path: Path) -> None:
    """A freeze with no repository is refused before anything is written."""
    await _own(tmp_path)
    with pytest.raises(ValueError, match="needs a repo"):
        await _service(tmp_path, ALICE).add(FREEZE.model_copy(update={"repo": None}))
