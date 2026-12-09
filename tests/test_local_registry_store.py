"""Tests for the SQLite registry store."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import AgentId, SessionRef
from omnissiah.core.registry import ChangeKind, Sme, SmeChange, SmeStatus
from omnissiah.local.registry_store import SqliteRegistryStore, decode_sme, encode_sme

pytestmark = pytest.mark.anyio

CORE = AgentId("initiative-I1")
CHILD = AgentId("project-OMNI")
NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
SME = Sme(
    agent_id=CORE,
    tracker=TrackerScope(TrackerScopeKind.INITIATIVE, "I1"),
    name="Initiative",
    status=SmeStatus.DORMANT,
    autonomy=Autonomy.SHADOW,
    model=Model.FABLE,
    scope_ids=("a", "b"),
    children=(CHILD,),
    session=SessionRef(CORE, "proj", "s-1"),
    last_wake=NOW,
)


def test_encoding_round_trips() -> None:
    """Every field of an SME survives encoding and decoding."""
    assert decode_sme(encode_sme(SME)) == SME


async def test_store_persists_across_reopen(tmp_path: Path) -> None:
    """Applied changes, status and wake records survive closing and reopening the store."""
    store = SqliteRegistryStore(tmp_path)
    await store.apply([SmeChange(kind=ChangeKind.CREATED, after=SME)])
    await store.set_status(CORE, SmeStatus.PAUSED)
    await store.record_wake(CORE, NOW, SessionRef(CORE, "proj", "s-2"))
    store.close()
    reopened = SqliteRegistryStore(tmp_path)
    (stored,) = await reopened.list_smes()
    assert stored.status is SmeStatus.PAUSED
    assert stored.session == SessionRef(CORE, "proj", "s-2")
    assert stored.children == (CHILD,)
    reopened.close()


async def test_unknown_sme_raises(tmp_path: Path) -> None:
    """Reading or updating an SME the store does not hold raises KeyError."""
    store = SqliteRegistryStore(tmp_path)
    with pytest.raises(KeyError):
        await store.get(CHILD)
    with pytest.raises(KeyError):
        await store.set_status(CHILD, SmeStatus.PAUSED)
    store.close()
