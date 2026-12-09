"""Tests for the SQLite traffic store local mode keeps shaping state in."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from omnissiah.core import AgentId, TrafficState, TrafficStore
from omnissiah.local.traffic_store import SqliteTrafficStore

pytestmark = pytest.mark.anyio

AGENT = AgentId("project-OMNI")
NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)


async def test_state_survives_reopening_the_store(tmp_path: Path) -> None:
    """A saved state is read back by a later store on the same directory."""
    first = SqliteTrafficStore(tmp_path)
    state = TrafficState(
        burst_started_at=NOW, recent_wakes=(NOW - timedelta(minutes=5), NOW - timedelta(seconds=1))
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
