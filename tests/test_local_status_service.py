"""Tests for the read-only status and spend read model behind the local UI's Agents screen."""

import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Final

import pytest

from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import AgentId, IssueKey, Reservation
from omnissiah.core.registry import (
    ADHOC_AGENT_ID,
    ADHOC_NAME,
    ADHOC_TRACKER,
    ChangeKind,
    PauseOrigin,
    Sme,
    SmeChange,
    SmeStatus,
)
from omnissiah.core.subagents import SubagentReport, SubagentStatus
from omnissiah.core.traffic import TrafficState
from omnissiah.local import control
from omnissiah.local.budget_store import SqliteBudget
from omnissiah.local.chat_store import SqliteChatStore
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.status_service import (
    ChatLinkView,
    ScopeLabelView,
    StatusService,
    open_read_only,
)
from omnissiah.local.subagent_launches import SubagentLaunch
from omnissiah.local.subagent_store import SqliteSubagentStore, SwarmState
from omnissiah.local.traffic_store import SqliteTrafficStore
from tests.fakes import ManualClock

pytestmark = [pytest.mark.anyio, pytest.mark.component]

NOW: Final = datetime(2026, 12, 10, 15, tzinfo=UTC)
CORE: Final = AgentId("project-OMNI")
CONFIG: Final = """\
manifest = "manifest.yaml"
data_dir = "data"
daily_budget_usd = 10.0

[tracker]
kind = "standupless"
workspace_id = "ws-1"
"""
MANIFEST: Final = """\
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
"""


def _install(tmp_path: Path) -> LocalConfigService:
    """Write a config and manifest and register the core and ad-hoc SMEs.

    Args:
        tmp_path: The directory to write into.

    Returns:
        A config service over the config.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    return LocalConfigService(path, {})


async def _register(data_dir: Path) -> None:
    """Register the core SME and the ad-hoc SME in a data directory.

    Args:
        data_dir: The data directory.
    """
    core = Sme(
        agent_id=CORE,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
        name="Omnissiah",
        status=SmeStatus.DORMANT,
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        scope_ids=("omnissiah",),
    )
    adhoc = Sme(
        agent_id=ADHOC_AGENT_ID,
        tracker=ADHOC_TRACKER,
        name=ADHOC_NAME,
        status=SmeStatus.DORMANT,
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
    )
    store = SqliteRegistryStore(data_dir)
    try:
        await store.apply([SmeChange(kind=ChangeKind.CREATED, after=sme) for sme in (core, adhoc)])
    finally:
        store.close()


async def _installed(tmp_path: Path) -> LocalConfigService:
    """Install a config and register its SMEs.

    Args:
        tmp_path: The directory to write into.

    Returns:
        A config service over the config.
    """
    service = _install(tmp_path)
    await _register(tmp_path / "data")
    return service


async def test_an_empty_data_directory_reads_as_no_agents_and_no_spend(tmp_path: Path) -> None:
    """Before `omnissiah up` creates any store, nothing is listed and nothing is created."""
    reader = StatusService(_install(tmp_path), clock=ManualClock(NOW))
    listed = await reader.agents()
    assert listed.agents == ()
    assert listed.kill_switch is None
    spend = await reader.spend()
    assert (spend.spent_usd, spend.reserved_usd, spend.agents) == (0.0, 0.0, ())
    assert spend.remaining_usd == pytest.approx(10.0)
    assert not (tmp_path / "data").exists()


async def test_agents_match_the_status_command(tmp_path: Path) -> None:
    """Every SME shows with the same state, queue, lease and caps as `omnissiah status`."""
    service = await _installed(tmp_path)
    data_dir = tmp_path / "data"
    store = SqliteRegistryStore(data_dir)
    queue = SqliteLockQueue(data_dir)
    traffic = SqliteTrafficStore(data_dir)
    try:
        await control.wake(store, queue, CORE, note="look")
        await queue.claim("worker-1", timedelta(hours=1))
        await control.wake(store, queue, ADHOC_AGENT_ID)
        await control.set_paused(store, ADHOC_AGENT_ID, paused=True)
        await traffic.save(CORE, TrafficState(last_capped_at=NOW))
    finally:
        traffic.close()
        queue.close()
        store.close()
    listed = await StatusService(service).agents()
    expected = (await service.status()).rows
    assert [agent.agent_id for agent in listed.agents] == [row.agent_id for row in expected]
    for agent, row in zip(listed.agents, expected, strict=True):
        assert (
            agent.status,
            agent.paused_by,
            agent.autonomy,
            agent.overridden,
            agent.last_wake,
            agent.pending_events,
            agent.not_before,
            agent.lease_holder,
            agent.lease_expires_at,
            agent.last_capped,
        ) == (
            row.status,
            row.paused_by,
            row.autonomy,
            row.overridden,
            row.last_wake,
            row.pending_events,
            row.not_before,
            row.lease_holder,
            row.lease_expires_at,
            row.last_capped,
        )
    by_id = {agent.agent_id: agent for agent in listed.agents}
    assert by_id[CORE].lease_holder == "worker-1"
    assert by_id[CORE].last_capped == NOW
    assert by_id[CORE].scope_ids == ("omnissiah",)
    assert by_id[CORE].kind is TrackerScopeKind.PROJECT
    assert by_id[ADHOC_AGENT_ID].kind is TrackerScopeKind.ADHOC
    assert by_id[ADHOC_AGENT_ID].paused_by is PauseOrigin.OPERATOR
    assert by_id[ADHOC_AGENT_ID].pending_events == 1


async def test_an_expired_lease_reads_as_not_held(tmp_path: Path) -> None:
    """A lease past its expiry shows no holder, as the next claim would find it."""
    service = await _installed(tmp_path)
    data_dir = tmp_path / "data"
    clock = ManualClock(NOW)
    store = SqliteRegistryStore(data_dir)
    queue = SqliteLockQueue(data_dir, clock=clock)
    try:
        await control.wake(store, queue, CORE, clock=clock)
        await queue.claim("worker-1", timedelta(minutes=5))
    finally:
        queue.close()
        store.close()
    held = await StatusService(service, clock=clock).agents()
    assert held.agents[1].lease_holder == "worker-1"
    clock.advance(timedelta(minutes=10))
    lapsed = await StatusService(service, clock=clock).agents()
    assert (lapsed.agents[1].lease_holder, lapsed.agents[1].lease_expires_at) == (None, None)


async def test_the_kill_switch_shows_while_engaged(tmp_path: Path) -> None:
    """An engaged kill switch is reported with its reason."""
    service = await _installed(tmp_path)
    await service.engage_kill_switch("runaway")
    listed = await StatusService(service).agents()
    assert listed.kill_switch is not None
    assert listed.kill_switch.reason == "runaway"


async def test_spend_counts_settled_turns_per_agent_for_today_only(tmp_path: Path) -> None:
    """Today's spend sums settled turns per SME, holds open ones, and ignores other days."""
    service = await _installed(tmp_path)
    data_dir = tmp_path / "data"
    clock = ManualClock(NOW - timedelta(days=1))
    budget = SqliteBudget(data_dir, 100_000_000, clock=clock)
    try:
        yesterday = await budget.reserve(CORE, 9_000_000)
        assert isinstance(yesterday, Reservation)
        await budget.settle(yesterday, 9_000_000)
        clock.now = NOW
        first = await budget.reserve(CORE, 2_000_000)
        second = await budget.reserve(CORE, 1_000_000)
        adhoc = await budget.reserve(ADHOC_AGENT_ID, 500_000)
        running = await budget.reserve(ADHOC_AGENT_ID, 750_000)
        assert isinstance(first, Reservation)
        assert isinstance(second, Reservation)
        assert isinstance(adhoc, Reservation)
        assert isinstance(running, Reservation)
        await budget.settle(first, 1_250_000)
        await budget.settle(second, 250_000)
        await budget.settle(adhoc, 500_000)
    finally:
        budget.close()
    reader = StatusService(service, clock=ManualClock(NOW))
    spend = await reader.spend()
    assert spend.day == date(2026, 12, 10)
    assert spend.resets_at == datetime(2026, 12, 11, tzinfo=UTC)
    assert spend.spent_usd == pytest.approx(2.0)
    assert spend.reserved_usd == pytest.approx(0.75)
    assert spend.cap.daily_budget_usd == pytest.approx(10.0)
    assert spend.cap.source == "file"
    assert spend.remaining_usd == pytest.approx(7.25)
    by_id = {agent.agent_id: agent for agent in spend.agents}
    assert by_id[CORE].spent_usd == pytest.approx(1.5)
    assert by_id[ADHOC_AGENT_ID].spent_usd == pytest.approx(0.5)
    assert by_id[ADHOC_AGENT_ID].reserved_usd == pytest.approx(0.75)
    listed = {agent.agent_id: agent for agent in (await reader.agents()).agents}
    assert listed[CORE].spent_today_usd == pytest.approx(1.5)
    assert listed[ADHOC_AGENT_ID].spent_today_usd == pytest.approx(0.5)


async def test_no_cap_leaves_remaining_unset(tmp_path: Path) -> None:
    """Without a global cap, spend is shown with nothing remaining to compare against."""
    service = await _installed(tmp_path)
    service.set_global_cap(None)
    spend = await StatusService(service, clock=ManualClock(NOW)).spend()
    assert spend.cap.daily_budget_usd is None
    assert spend.remaining_usd is None


async def test_reading_takes_no_write_lock_while_a_writer_holds_one(tmp_path: Path) -> None:
    """Polling reads every store while another connection holds each one's write lock."""
    service = await _installed(tmp_path)
    data_dir = tmp_path / "data"
    SqliteLockQueue(data_dir).close()
    SqliteTrafficStore(data_dir).close()
    SqliteBudget(data_dir, 1_000_000, clock=ManualClock(NOW)).close()
    writers: list[sqlite3.Connection] = []
    for name in ("registry", "lock_queue", "traffic", "budget"):
        writer = sqlite3.connect(data_dir / f"{name}.sqlite3", isolation_level=None, timeout=0)
        writer.execute("BEGIN IMMEDIATE")
        writers.append(writer)
    try:
        reader = StatusService(service, clock=ManualClock(NOW))
        listed = await asyncio.wait_for(reader.agents(), timeout=5)
        spend = await asyncio.wait_for(reader.spend(), timeout=5)
    finally:
        for writer in writers:
            writer.execute("COMMIT")
            writer.close()
    assert len(listed.agents) == 2
    assert spend.spent_usd == 0.0


async def test_a_read_only_connection_refuses_writes(tmp_path: Path) -> None:
    """The connection the reader opens cannot write, so it can never hold a write lock."""
    store = SqliteRegistryStore(tmp_path)
    store.close()
    assert open_read_only(tmp_path / "missing.sqlite3") is None
    connection = open_read_only(tmp_path / "registry.sqlite3")
    assert connection is not None
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("DELETE FROM smes")
    finally:
        connection.close()


async def test_a_retired_sme_is_listed(tmp_path: Path) -> None:
    """Retired SMEs show, as they do in `omnissiah status`."""
    service = await _installed(tmp_path)
    store = SqliteRegistryStore(tmp_path / "data")
    try:
        before = await store.get(CORE)
        after = replace(before, status=SmeStatus.RETIRED)
        await store.apply([SmeChange(kind=ChangeKind.RETIRED, before=before, after=after)])
    finally:
        store.close()
    listed = {agent.agent_id: agent for agent in (await StatusService(service).agents()).agents}
    assert listed[CORE].status is SmeStatus.RETIRED


async def test_agents_list_each_smes_subagents_and_count_the_swarm(tmp_path: Path) -> None:
    """Subagents show under their SME with chat links, and the swarm counts every agent."""
    service = await _installed(tmp_path)
    data_dir = tmp_path / "data"
    SqliteChatStore(data_dir).close()
    writer = sqlite3.connect(data_dir / "chat.sqlite3", isolation_level=None)
    try:
        writer.execute(
            "INSERT INTO turns (turn_id, thread_id, agent_id, message, asked_at, state)"
            " VALUES ('ask-1', 't-1', ?, 'fix it', 0, 'done')",
            (CORE,),
        )
        writer.execute(
            "INSERT INTO messages (message_id, thread_id, turn_id, call_id, body)"
            " VALUES ('m-1', 't-2', 'turn-2', 'delegation:del-1', '{}')"
        )
    finally:
        writer.close()
    clock = ManualClock(NOW)
    store = SqliteSubagentStore(data_dir, clock=clock)
    try:
        await store.launched(
            CORE,
            "WebbPulse/Omnissiah",
            "fix-login",
            SubagentLaunch(issue=IssueKey("OMNI-7"), origins=("ask-1",), parents=("del-1",)),
        )
        await store.changed(
            CORE,
            "WebbPulse/Omnissiah",
            SubagentReport("fix-login", SubagentStatus.RUNNING, cost_micro_usd=1_500_000),
        )
        await store.linked(CORE, "WebbPulse/Omnissiah", "fix-login", 12, "https://pr.test/12")
        clock.advance(timedelta(minutes=1))
        await store.changed(
            CORE, "WebbPulse/Omnissiah", SubagentReport("docs", SubagentStatus.QUEUED)
        )
        clock.advance(timedelta(minutes=1))
        await store.changed(
            CORE, "WebbPulse/Omnissiah", SubagentReport("old", SubagentStatus.FAILED, error="x")
        )
    finally:
        store.close()

    listed = await StatusService(service).agents()

    by_id = {agent.agent_id: agent for agent in listed.agents}
    assert by_id[ADHOC_AGENT_ID].subagents == ()
    fix, docs, old = by_id[CORE].subagents
    assert (fix.name, fix.state, fix.issue) == ("fix-login", SwarmState.RUNNING, "OMNI-7")
    assert (fix.pull_request, fix.pull_request_url) == (12, "https://pr.test/12")
    assert fix.started_at == NOW
    assert (fix.spent_usd, docs.spent_usd) == (1.5, 0.0)
    assert fix.delegations == ("del-1",)
    assert fix.chats == (
        ChatLinkView(thread_id="t-1", turn_id="ask-1"),
        ChatLinkView(thread_id="t-2", turn_id="turn-2", delegation_id="del-1"),
    )
    assert (docs.state, docs.chats) == (SwarmState.QUEUED, ())
    assert (old.state, old.error) == (SwarmState.FAILED, "x")
    swarm = listed.swarm
    assert (swarm.smes, swarm.subagents, swarm.total) == (2, 3, 5)
    assert (swarm.queued, swarm.running, swarm.finished, swarm.failed) == (1, 1, 0, 1)


async def test_a_subagent_store_from_before_costs_reads_as_no_spend(tmp_path: Path) -> None:
    """A store written before costs were kept is read as is, each subagent at zero spend."""
    service = await _installed(tmp_path)
    path = tmp_path / "data" / "subagents.sqlite3"
    legacy = sqlite3.connect(path, isolation_level=None)
    try:
        legacy.executescript(
            """
            CREATE TABLE subagents (
                agent_id TEXT NOT NULL, repo_key TEXT NOT NULL, repo TEXT NOT NULL,
                name TEXT NOT NULL, status TEXT NOT NULL, branch TEXT, issue TEXT,
                origins TEXT NOT NULL DEFAULT '[]', parents TEXT NOT NULL DEFAULT '[]',
                pull_request INTEGER, pull_request_url TEXT, error TEXT,
                spawned_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, finished_at INTEGER,
                PRIMARY KEY (agent_id, repo_key, name)
            ) STRICT;
            INSERT INTO subagents (agent_id, repo_key, repo, name, status, spawned_at, updated_at)
            VALUES ('project-OMNI', 'webbpulse/omnissiah', 'WebbPulse/Omnissiah', 'old',
                'running', 0, 0);
            """
        )
    finally:
        legacy.close()
    listed = await StatusService(service).agents()
    (old,) = next(agent for agent in listed.agents if agent.agent_id == CORE).subagents
    assert (old.name, old.state, old.spent_usd) == ("old", SwarmState.RUNNING, 0.0)
    columns = sqlite3.connect(path)
    try:
        names = {row[1] for row in columns.execute("PRAGMA table_info(subagents)")}
    finally:
        columns.close()
    assert "cost_micro_usd" not in names


async def test_no_subagent_store_reads_as_a_swarm_of_smes(tmp_path: Path) -> None:
    """Before any subagent is spawned, the swarm is the SMEs alone and nothing is created."""
    service = await _installed(tmp_path)
    listed = await StatusService(service).agents()
    assert all(agent.subagents == () for agent in listed.agents)
    assert (listed.swarm.smes, listed.swarm.subagents, listed.swarm.total) == (2, 0, 2)
    assert not (tmp_path / "data" / "subagents.sqlite3").exists()


TEAM_MANIFEST: Final = """\
version: 1
scopes:
  - id: omni
    tracker: {kind: team, id: OMNI}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
"""


async def test_scopes_carry_the_tracker_name_and_team_key(tmp_path: Path) -> None:
    """A derived scope names its project and team; an unknown one keeps only the SME's name."""
    service = _install(tmp_path)
    (tmp_path / "manifest.yaml").write_text(TEAM_MANIFEST)
    hub = Sme(
        agent_id=AgentId("team-OMNI"),
        tracker=TrackerScope(TrackerScopeKind.TEAM, "OMNI"),
        name="Team hub OMNI",
        status=SmeStatus.DORMANT,
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        scope_ids=("omni",),
    )
    project = Sme(
        agent_id=AgentId("project-01ABC"),
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "01ABC"),
        name="Cloud infra",
        status=SmeStatus.DORMANT,
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        scope_ids=("gone", "omni--01abc"),
    )
    store = SqliteRegistryStore(tmp_path / "data")
    try:
        await store.apply([SmeChange(kind=ChangeKind.CREATED, after=sme) for sme in (hub, project)])
    finally:
        store.close()
    listed = {agent.agent_id: agent for agent in (await StatusService(service).agents()).agents}
    assert listed[hub.agent_id].scopes == (
        ScopeLabelView(scope_id="omni", name="Team hub OMNI", key="OMNI", manifest_scope_id="omni"),
    )
    assert listed[project.agent_id].scopes == (
        ScopeLabelView(scope_id="gone", name="Cloud infra", key=None, manifest_scope_id=None),
        ScopeLabelView(
            scope_id="omni--01abc", name="Cloud infra", key="OMNI", manifest_scope_id="omni"
        ),
    )
