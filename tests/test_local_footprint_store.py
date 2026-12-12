"""Tests for the local SQLite footprint store: growth, persistence, matching and aging."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.local.footprint_store import DATABASE_NAME, SqliteFootprintStore
from tests.fakes import ManualClock

if TYPE_CHECKING:
    from pathlib import Path

    from omnissiah.core.footprints import FootprintStore

pytestmark = [pytest.mark.anyio, pytest.mark.component]

REPO = "WebbPulse/omnissiah"


async def test_a_footprint_grows_over_two_pull_requests_and_survives_a_reopen(
    tmp_path: Path,
) -> None:
    """Two linked pull requests grow one footprint, kept across a reopen of the database."""
    first = SqliteFootprintStore(tmp_path)
    store: FootprintStore = first
    await store.record("web--site", REPO, ["docs/a.md", "./docs/b.md"])
    await store.record("web--site", REPO, ["docs/b.md", "src/c.py"])
    first.close()

    reopened = SqliteFootprintStore(tmp_path)
    try:
        assert (tmp_path / DATABASE_NAME).exists()
        assert await reopened.footprints(REPO) == {
            "web--site": {"docs/a.md", "docs/b.md", "src/c.py"}
        }
    finally:
        reopened.close()


async def test_footprints_are_kept_per_scope_and_matched_by_repository_case(
    tmp_path: Path,
) -> None:
    """Each scope keeps its own paths, and a repository matches whatever its case."""
    store = SqliteFootprintStore(tmp_path)
    try:
        await store.record("web--site", REPO, ["docs/a.md"])
        await store.record("web--blog", "webbpulse/OMNISSIAH", ["blog/x.md"])
        await store.record("web--site", "WebbPulse/other", ["docs/a.md"])

        assert await store.footprints("webbpulse/omnissiah") == {
            "web--site": {"docs/a.md"},
            "web--blog": {"blog/x.md"},
        }
        assert await store.footprints("WebbPulse/unknown") == {}
    finally:
        store.close()


async def test_a_path_no_linked_pull_request_touches_ages_out(tmp_path: Path) -> None:
    """A path untouched for longer than the max age drops off; a touched one stays."""
    clock = ManualClock()
    store = SqliteFootprintStore(tmp_path, clock=clock, max_age=timedelta(days=30))
    try:
        await store.record("web--site", REPO, ["docs/old.md", "docs/kept.md"])
        clock.advance(timedelta(days=20))
        await store.record("web--site", REPO, ["docs/kept.md"])
        clock.advance(timedelta(days=11))

        assert await store.footprints(REPO) == {"web--site": {"docs/kept.md"}}

        clock.advance(timedelta(days=30))
        assert await store.footprints(REPO) == {}
    finally:
        store.close()


async def test_a_write_prunes_aged_paths_of_every_footprint(tmp_path: Path) -> None:
    """Recording any footprint deletes rows aged past the max age."""
    clock = ManualClock()
    store = SqliteFootprintStore(tmp_path, clock=clock, max_age=timedelta(days=30))
    try:
        await store.record("web--blog", REPO, ["blog/x.md"])
        clock.advance(timedelta(days=31))
        await store.record("web--site", "WebbPulse/other", ["docs/a.md"])
    finally:
        store.close()

    with closing(sqlite3.connect(tmp_path / DATABASE_NAME)) as connection:
        rows = connection.execute("SELECT scope_id, path FROM footprints").fetchall()
    assert rows == [("web--site", "docs/a.md")]


async def test_a_database_from_before_aging_keeps_its_paths_for_a_full_max_age(
    tmp_path: Path,
) -> None:
    """Rows stored without a touch time are stamped on open and age from then."""
    with closing(sqlite3.connect(tmp_path / DATABASE_NAME)) as connection, connection:
        connection.execute(
            "CREATE TABLE footprints (scope_id TEXT NOT NULL, repo_key TEXT NOT NULL, "
            "repo TEXT NOT NULL, path TEXT NOT NULL, PRIMARY KEY (scope_id, repo_key, path)) "
            "STRICT"
        )
        connection.execute(
            "INSERT INTO footprints VALUES (?, ?, ?, ?)",
            ("web--site", REPO.casefold(), REPO, "docs/a.md"),
        )
    clock = ManualClock()
    store = SqliteFootprintStore(tmp_path, clock=clock, max_age=timedelta(days=30))
    try:
        clock.advance(timedelta(days=29))
        assert await store.footprints(REPO) == {"web--site": {"docs/a.md"}}
        clock.advance(timedelta(days=2))
        assert await store.footprints(REPO) == {}
    finally:
        store.close()
