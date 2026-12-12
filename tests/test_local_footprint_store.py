"""Tests for the local SQLite footprint store: growth, persistence and repository matching."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from omnissiah.local.footprint_store import DATABASE_NAME, SqliteFootprintStore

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
