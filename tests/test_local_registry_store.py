"""Tests for the SQLite registry store."""

import json
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import AgentId, SessionRef
from omnissiah.core.registry import (
    ChangeKind,
    KillSwitchState,
    PauseOrigin,
    Sme,
    SmeChange,
    SmeStatus,
)
from omnissiah.local.registry_store import (
    DATABASE_NAME,
    SqliteRegistryStore,
    decode_sme,
    encode_sme,
)

if TYPE_CHECKING:
    from omnissiah.core.interfaces import KillSwitch

pytestmark = [pytest.mark.anyio, pytest.mark.component]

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
    assert stored.paused_by is PauseOrigin.OPERATOR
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


def test_manifest_pause_round_trips() -> None:
    """A manifest pause keeps its origin through encoding."""
    paused = replace(SME, status=SmeStatus.PAUSED, paused_by=PauseOrigin.MANIFEST)
    assert decode_sme(encode_sme(paused)) == paused


@pytest.mark.parametrize(
    ("status", "origin"), [(SmeStatus.PAUSED, PauseOrigin.OPERATOR), (SmeStatus.DORMANT, None)]
)
def test_entry_without_pause_origin_decodes(status: SmeStatus, origin: PauseOrigin | None) -> None:
    """An entry stored before pauses had an origin reads a pause as the operator's."""
    body = json.loads(encode_sme(replace(SME, status=status)))
    del body["paused_by"]
    decoded = decode_sme(json.dumps(body))
    assert decoded.status is status
    assert decoded.paused_by is origin


async def test_store_opens_while_another_connection_creates_the_database(tmp_path: Path) -> None:
    """A first open that races another writer on a fresh database waits instead of failing."""
    other = sqlite3.connect(tmp_path / DATABASE_NAME, isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.2, lambda: other.execute("COMMIT"))
    release.start()
    try:
        store = SqliteRegistryStore(tmp_path)
    finally:
        release.join()
        other.close()
    assert await store.list_smes() == []
    store.close()


async def test_kill_switch_survives_a_reopen_until_released(tmp_path: Path) -> None:
    """An engaged kill switch is read back by a new connection, and released once."""
    store: KillSwitch = SqliteRegistryStore(tmp_path)
    assert await store.kill_switch() is None
    engaged = await store.engage_kill_switch("runaway", NOW)
    assert engaged == KillSwitchState(engaged_at=NOW, reason="runaway")
    reopened = SqliteRegistryStore(tmp_path)
    assert await reopened.kill_switch() == engaged
    assert await reopened.release_kill_switch() == engaged
    assert await reopened.release_kill_switch() is None
    assert await store.kill_switch() is None
    reopened.close()


async def test_engaging_an_engaged_kill_switch_keeps_the_first(tmp_path: Path) -> None:
    """A second engage keeps the first time and reason."""
    store = SqliteRegistryStore(tmp_path)
    first = await store.engage_kill_switch("first", NOW)
    assert await store.engage_kill_switch("second", NOW.replace(hour=13)) == first
    store.close()


async def test_kill_switch_refuses_a_naive_time(tmp_path: Path) -> None:
    """Engaging with a naive time raises and leaves the switch off."""
    store = SqliteRegistryStore(tmp_path)
    with pytest.raises(ValueError, match="timezone-aware"):
        await store.engage_kill_switch("x", datetime(2026, 12, 8))  # noqa: DTZ001
    assert await store.kill_switch() is None
    store.close()
