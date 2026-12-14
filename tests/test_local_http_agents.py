"""Tests for the local UI's agents routes, driven in-process through the ASGI test client."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from omnissiah.cli.app import app as cli_app
from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import AgentId, IssueKey
from omnissiah.core.registry import ChangeKind, Sme, SmeChange, SmeStatus
from omnissiah.core.subagents import SubagentReport, SubagentStatus
from omnissiah.core.worktrees import Worktree
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.http import create_app, new_token
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.subagent_launches import SubagentLaunch
from omnissiah.local.subagent_store import SqliteSubagentStore
from tests.fakes import ManualClock

pytestmark = pytest.mark.component

SPAWNED: Final = datetime(2026, 12, 14, 9, tzinfo=UTC)
REPO: Final = "WebbPulse/Omnissiah"
BRANCH: Final = "omnissiah/project-OMNI/fix-login"
PORT: Final = 8766
TOKEN: Final = new_token()
ORIGIN: Final = f"http://127.0.0.1:{PORT}"
CORE: Final = AgentId("project-OMNI")
CONFIG: Final = """\
manifest = "manifest.yaml"
data_dir = "data"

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


async def _register(data_dir: Path) -> None:
    """Register the core SME in a data directory.

    Args:
        data_dir: The data directory.
    """
    store = SqliteRegistryStore(data_dir)
    sme = Sme(
        agent_id=CORE,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
        name="Omnissiah",
        status=SmeStatus.DORMANT,
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        scope_ids=("omnissiah",),
    )
    try:
        await store.apply([SmeChange(kind=ChangeKind.CREATED, after=sme)])
    finally:
        store.close()


async def _spawn(data_dir: Path) -> None:
    """Record a running subagent of the core SME, with its issue, branch, pull request and cost.

    Args:
        data_dir: The data directory.
    """
    store = SqliteSubagentStore(data_dir, clock=ManualClock(SPAWNED))
    worktree = Worktree(
        owner=CORE, name="fix-login", path=data_dir / "fix-login", branch=BRANCH, base=None
    )
    try:
        await store.launched(CORE, REPO, "fix-login", SubagentLaunch(issue=IssueKey("OMNI-7")))
        await store.changed(
            CORE,
            REPO,
            SubagentReport(
                "fix-login", SubagentStatus.RUNNING, worktree=worktree, cost_micro_usd=420_000
            ),
        )
        await store.linked(CORE, REPO, "fix-login", 12, "https://pr.test/12")
    finally:
        store.close()


async def _retire(data_dir: Path) -> None:
    """Retire the core SME.

    Args:
        data_dir: The data directory.
    """
    store = SqliteRegistryStore(data_dir)
    try:
        before = await store.get(CORE)
        after = replace(before, status=SmeStatus.RETIRED)
        await store.apply([SmeChange(kind=ChangeKind.RETIRED, before=before, after=after)])
    finally:
        store.close()


async def _pending(data_dir: Path) -> int:
    """Count the core SME's pending events in the lock queue.

    Args:
        data_dir: The data directory.

    Returns:
        The pending events.
    """
    queue = SqliteLockQueue(data_dir)
    try:
        entries = await queue.snapshot()
    finally:
        queue.close()
    return next((entry.pending_events for entry in entries if entry.agent_id == CORE), 0)


def _install(tmp_path: Path) -> Path:
    """Write a config and manifest and register the core SME.

    Args:
        tmp_path: The directory to write into.

    Returns:
        The config file path.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    asyncio.run(_register(tmp_path / "data"))
    return path


def _client(config: Path) -> TestClient:
    """Open a signed-in test client over a config file.

    Args:
        config: The config file.

    Returns:
        The client, holding a session cookie.
    """
    app = create_app(
        LocalConfigService(config, {}),
        token=TOKEN,
        port=PORT,
        bundle=config.parent / "no-bundle",
    )
    client = TestClient(app, base_url=ORIGIN)
    response = client.get("/session", params={"token": TOKEN}, follow_redirects=False)
    assert response.status_code == 303
    return client


def test_agents_list_every_sme_with_its_status_and_spend(tmp_path: Path) -> None:
    """The agent list carries each SME's status row and its spend today."""
    body = _client(_install(tmp_path)).get("/api/agents").json()
    assert body["kill_switch"] is None
    assert body["agents"] == [
        {
            "agent_id": CORE,
            "name": "Omnissiah",
            "kind": "project",
            "scope_ids": ["omnissiah"],
            "status": "dormant",
            "paused_by": None,
            "autonomy": "propose",
            "overridden": False,
            "last_wake": None,
            "pending_events": 0,
            "not_before": None,
            "lease_holder": None,
            "lease_expires_at": None,
            "last_capped": None,
            "spent_today_usd": 0.0,
            "subagents": [],
            "scopes": [
                {
                    "scope_id": "omnissiah",
                    "name": "Omnissiah",
                    "key": None,
                    "manifest_scope_id": "omnissiah",
                }
            ],
        }
    ]
    assert body["swarm"] == {
        "smes": 1,
        "subagents": 0,
        "queued": 0,
        "running": 0,
        "finished": 0,
        "failed": 0,
        "total": 1,
    }


def test_agents_list_each_subagent_with_what_its_tree_row_shows(tmp_path: Path) -> None:
    """A subagent carries its state, issue, repository, branch, pull request, spend and start."""
    config = _install(tmp_path)
    asyncio.run(_spawn(tmp_path / "data"))
    body = _client(config).get("/api/agents").json()
    (agent,) = body["agents"]
    assert agent["subagents"] == [
        {
            "name": "fix-login",
            "repo": REPO,
            "status": "running",
            "state": "running",
            "branch": BRANCH,
            "issue": "OMNI-7",
            "pull_request": 12,
            "pull_request_url": "https://pr.test/12",
            "error": None,
            "started_at": "2026-12-14T09:00:00Z",
            "updated_at": "2026-12-14T09:00:00Z",
            "finished_at": None,
            "spent_usd": 0.42,
            "delegations": [],
            "chats": [],
        }
    ]
    assert (body["swarm"]["subagents"], body["swarm"]["running"]) == (1, 1)


def test_spend_reports_today_against_the_global_cap(tmp_path: Path) -> None:
    """With nothing spent, spend is zero and the whole cap remains."""
    config = _install(tmp_path)
    client = _client(config)
    assert client.put("/api/global-cap", json={"daily_budget_usd": 5}).status_code == 200
    body = client.get("/api/spend").json()
    assert (body["spent_usd"], body["reserved_usd"], body["agents"]) == (0.0, 0.0, [])
    assert body["cap"] == {"daily_budget_usd": 5.0, "source": "file"}
    assert body["remaining_usd"] == 5.0


def test_a_ui_wake_queues_the_same_event_as_the_cli(tmp_path: Path) -> None:
    """A wake from the UI queues a manual event the status table then shows."""
    config = _install(tmp_path)
    client = _client(config)
    response = client.post(f"/api/agents/{CORE}/wake", json={"note": "check the build"})
    assert response.status_code == 200
    assert response.json()["subject"] == "check the build"
    assert asyncio.run(_pending(tmp_path / "data")) == 1
    result = CliRunner().invoke(cli_app, ["wake", CORE, "--config", str(config)])
    assert result.exit_code == 0
    assert asyncio.run(_pending(tmp_path / "data")) == 2
    assert client.get("/api/agents").json()["agents"][0]["pending_events"] == 2


def test_pause_and_resume_from_the_ui_show_in_the_cli(tmp_path: Path) -> None:
    """Pausing from the UI is what `omnissiah status` then shows, and resume undoes it."""
    config = _install(tmp_path)
    client = _client(config)
    assert client.post(f"/api/agents/{CORE}/pause").json() == {"paused": True, "changed": [CORE]}
    status = CliRunner().invoke(cli_app, ["status", "--config", str(config)])
    assert "paused" in status.output
    agent = client.get("/api/agents").json()["agents"][0]
    assert (agent["status"], agent["paused_by"]) == ("paused", "operator")
    assert client.post(f"/api/agents/{CORE}/resume").json() == {
        "paused": False,
        "changed": [CORE],
    }
    assert client.get("/api/agents").json()["agents"][0]["status"] == "dormant"


@pytest.mark.parametrize("action", ["wake", "pause"])
def test_a_retired_sme_is_a_conflict(tmp_path: Path, action: str) -> None:
    """A retired SME cannot be woken or paused."""
    config = _install(tmp_path)
    asyncio.run(_retire(tmp_path / "data"))
    response = _client(config).post(f"/api/agents/{CORE}/{action}", json={})
    assert response.status_code == 409


def test_resuming_a_retired_sme_changes_nothing(tmp_path: Path) -> None:
    """Resuming a retired SME leaves it retired, as `omnissiah resume` does."""
    config = _install(tmp_path)
    asyncio.run(_retire(tmp_path / "data"))
    client = _client(config)
    assert client.post(f"/api/agents/{CORE}/resume").json() == {"paused": False, "changed": []}
    assert client.get("/api/agents").json()["agents"][0]["status"] == "retired"


@pytest.mark.parametrize("agent_id", ["project-NOPE", "all"])
@pytest.mark.parametrize("action", ["wake", "pause", "resume"])
def test_an_unknown_sme_is_not_found(tmp_path: Path, agent_id: str, action: str) -> None:
    """An SME the registry lacks, or the CLI's `all`, answers 404 and changes nothing."""
    config = _install(tmp_path)
    response = _client(config).post(f"/api/agents/{agent_id}/{action}", json={})
    assert response.status_code == 404
    assert "omnissiah status" in response.json()["detail"]
    assert asyncio.run(_pending(tmp_path / "data")) == 0


def test_an_invalid_config_is_reported(tmp_path: Path) -> None:
    """A broken config answers a problem with every issue, not an empty list."""
    config = _install(tmp_path)
    config.write_text(CONFIG.replace('kind = "standupless"', 'kind = "nope"'))
    client = _client(config)
    for path in ("/api/agents", "/api/spend"):
        response = client.get(path)
        assert response.status_code == 500
        assert response.json()["problems"]
