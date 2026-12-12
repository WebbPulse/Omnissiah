"""Tests for the local SQLite watch store: dedupe, persistence and per-SME removal."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.core.models import AgentId
from omnissiah.core.watches import WatchDraft, WatchKind
from omnissiah.local.watch_store import DATABASE_NAME, SqliteWatchStore
from tests.fakes import EPOCH

if TYPE_CHECKING:
    from pathlib import Path

    from omnissiah.core.watches import WatchStore

pytestmark = [pytest.mark.anyio, pytest.mark.component]

SECURITY = AgentId("project-SEC")
DOCS = AgentId("team-DOCS")
ROUTES = WatchDraft(WatchKind.PATH, "src/**/routes/*.py", "Example/Shop", "new API routes")


async def test_a_watch_survives_a_reopen(tmp_path: Path) -> None:
    """A stored watch is listed again after the database is reopened."""
    first = SqliteWatchStore(tmp_path)
    store: WatchStore = first
    added = await store.add(SECURITY, ROUTES, EPOCH)
    first.close()

    reopened = SqliteWatchStore(tmp_path)
    try:
        assert (tmp_path / DATABASE_NAME).exists()
        assert await reopened.watches() == [added]
        assert added.agent_id == SECURITY
        assert added.kind is WatchKind.PATH
        assert added.pattern == "src/**/routes/*.py"
        assert added.repo == "Example/Shop"
        assert added.reason == "new API routes"
        assert added.created_at == EPOCH
    finally:
        reopened.close()


async def test_adding_the_same_watch_twice_keeps_one(tmp_path: Path) -> None:
    """The same kind, pattern and repository, whatever its case, is one watch per SME."""
    store = SqliteWatchStore(tmp_path)
    try:
        first = await store.add(SECURITY, ROUTES, EPOCH)
        again = WatchDraft(WatchKind.PATH, ROUTES.pattern, "example/shop", "again")
        second = await store.add(SECURITY, again, EPOCH + timedelta(minutes=1))
        other = await store.add(DOCS, ROUTES, EPOCH + timedelta(minutes=2))

        assert second == first
        assert other.watch_id != first.watch_id
        assert len(await store.watches()) == 2
    finally:
        store.close()


async def test_watches_list_per_sme_oldest_first(tmp_path: Path) -> None:
    """Listing by SME returns only its watches, oldest first."""
    store = SqliteWatchStore(tmp_path)
    try:
        later = await store.add(SECURITY, WatchDraft(WatchKind.LABEL, "security"), EPOCH)
        docs = await store.add(DOCS, WatchDraft(WatchKind.KEYWORD, "readme"), EPOCH)
        earlier = await store.add(SECURITY, ROUTES, EPOCH - timedelta(hours=1))

        assert await store.watches(SECURITY) == [earlier, later]
        assert await store.watches(DOCS) == [docs]
        assert await store.watches(AgentId("team-NONE")) == []
    finally:
        store.close()


async def test_an_sme_removes_only_its_own_watch(tmp_path: Path) -> None:
    """Removing another SME's watch, or an unknown one, changes nothing."""
    store = SqliteWatchStore(tmp_path)
    try:
        watch = await store.add(SECURITY, ROUTES, EPOCH)

        assert await store.remove(DOCS, watch.watch_id) is False
        assert await store.remove(SECURITY, "missing") is False
        assert await store.watches() == [watch]
        assert await store.remove(SECURITY, watch.watch_id) is True
        assert await store.watches() == []
    finally:
        store.close()
