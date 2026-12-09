"""Tests for the SQLite traffic store local mode keeps shaping state in."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from omnissiah.core import AgentId, TrafficState, TrafficStore
from omnissiah.local.traffic_store import DATABASE_NAME, SqliteTrafficStore

pytestmark = [pytest.mark.anyio, pytest.mark.component]

AGENT = AgentId("project-OMNI")
NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)


async def test_state_survives_reopening_the_store(tmp_path: Path) -> None:
    """A saved state is read back by a later store on the same directory."""
    first = SqliteTrafficStore(tmp_path)
    state = TrafficState(
        burst_started_at=NOW,
        recent_wakes=(NOW - timedelta(minutes=5), NOW - timedelta(seconds=1)),
        last_capped_at=NOW - timedelta(minutes=2),
    )
    await first.save(AGENT, state)
    first.close()
    second: TrafficStore = SqliteTrafficStore(tmp_path)
    assert await second.load(AGENT) == state


async def test_an_unknown_agent_loads_a_fresh_state(tmp_path: Path) -> None:
    """An agent never saved loads with no burst and no recent wakes."""
    store = SqliteTrafficStore(tmp_path)
    assert await store.load(AGENT) == TrafficState()
    await store.save(AGENT, TrafficState(recent_wakes=(NOW,)))
    await store.save(AGENT, TrafficState())
    assert await store.load(AGENT) == TrafficState()
    store.close()


async def test_a_store_from_before_capped_turns_gains_the_column(tmp_path: Path) -> None:
    """A database written before `last_capped_at` existed keeps its rows and records caps."""
    connection = sqlite3.connect(tmp_path / DATABASE_NAME)
    connection.execute(
        "CREATE TABLE traffic (agent_id TEXT PRIMARY KEY, burst_started_at INTEGER,"
        " recent_wakes TEXT NOT NULL) STRICT"
    )
    connection.execute("INSERT INTO traffic VALUES (?, NULL, '[]')", (AGENT,))
    connection.commit()
    connection.close()
    store = SqliteTrafficStore(tmp_path)
    assert await store.load(AGENT) == TrafficState()
    await store.save(AGENT, TrafficState(last_capped_at=NOW))
    assert await store.load(AGENT) == TrafficState(last_capped_at=NOW)
    store.close()
