"""Tests for the SQLite registry store."""

import json
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import AgentId, SessionRef
from omnissiah.core.registry import ChangeKind, PauseOrigin, Sme, SmeChange, SmeStatus
from omnissiah.local import registry_store
from omnissiah.local.registry_store import (
    DATABASE_NAME,
    SqliteRegistryStore,
    decode_sme,
    encode_sme,
)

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


def test_store_open_gives_up_on_a_database_that_stays_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first open names the locked database once the busy timeout runs out."""
    monkeypatch.setattr(registry_store, "BUSY_TIMEOUT", timedelta(milliseconds=100))
    other = sqlite3.connect(tmp_path / DATABASE_NAME, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError, match="stayed locked"):
            SqliteRegistryStore(tmp_path)
    finally:
        other.close()
