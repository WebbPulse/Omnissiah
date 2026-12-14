"""Tests for the fixture the Playwright suite serves `omnissiah ui` through."""

import json
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Final, cast

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from omnissiah.cli.app import app as cli_app
from omnissiah.local.audit_store import turn_of
from omnissiah.local.http import new_token
from tests.e2e_ui import serve

pytestmark = pytest.mark.component

PORT: Final = 8792
TOKEN: Final = new_token()


@pytest.fixture
def prepared(tmp_path: Path) -> Iterator[serve.Fixture]:
    """Prepare an install in a fresh directory, undoing its model guard afterwards.

    Args:
        tmp_path: The directory to install into.

    Yields:
        The prepared fixture.
    """
    fixture = serve.prepare(tmp_path)
    try:
        yield fixture
    finally:
        fixture.close()


def _client(fixture: serve.Fixture) -> TestClient:
    """Open a signed-in client on the fixture's application.

    Args:
        fixture: The prepared install.

    Returns:
        The client.
    """
    app = serve.build_app(fixture, token=TOKEN, port=PORT)
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
    response = client.get("/session", params={"token": TOKEN}, follow_redirects=False)
    assert response.status_code == 303
    return client


def test_the_seeded_agent_is_running_with_the_fake_runtime_spend(
    prepared: serve.Fixture,
) -> None:
    """The running SME's spend today is the cost the scripted runtime reported."""
    agents = _client(prepared).get("/api/agents").json()["agents"]
    running = next(agent for agent in agents if agent["agent_id"] == serve.RUNNING_AGENT)
    assert (running["status"], running["lease_holder"]) == ("running", serve.RUNTIME_HOLDER)
    assert running["spent_today_usd"] == pytest.approx(serve.TURN_COST_MICRO_USD / 1_000_000)
    evidence = json.loads((prepared.home / serve.EVIDENCE_FILE).read_text())
    assert (evidence["runtime"], evidence["runtime_turns"]) == ("ScriptedRuntime", 1)
    assert evidence["model_guard"] is True


def test_the_running_agent_has_a_running_and_a_finished_subagent(
    prepared: serve.Fixture,
) -> None:
    """The running SME lists the seeded subagents with their issue, branch and spend."""
    agents = _client(prepared).get("/api/agents").json()["agents"]
    running = next(agent for agent in agents if agent["agent_id"] == serve.RUNNING_AGENT)
    rows = {
        subagent["name"]: (
            subagent["state"],
            subagent["issue"],
            subagent["branch"],
            subagent["spent_usd"],
        )
        for subagent in running["subagents"]
    }
    assert rows == {
        serve.RUNNING_SUBAGENT: (
            "running",
            serve.RUNNING_SUBAGENT_ISSUE,
            f"omnissiah/{serve.RUNNING_AGENT}/{serve.RUNNING_SUBAGENT}",
            pytest.approx(serve.RUNNING_SUBAGENT_COST_MICRO_USD / 1_000_000),
        ),
        serve.FINISHED_SUBAGENT: (
            "finished",
            serve.FINISHED_SUBAGENT_ISSUE,
            f"omnissiah/{serve.RUNNING_AGENT}/{serve.FINISHED_SUBAGENT}",
            0.0,
        ),
    }


def test_the_cli_reads_the_same_install(prepared: serve.Fixture) -> None:
    """`omnissiah status` over the fixture's config shows the running SME."""
    result = CliRunner().invoke(cli_app, ["status", "--config", str(prepared.config_path)])
    assert result.exit_code == 0
    assert serve.RUNNING_AGENT in result.output
    assert "running" in result.output


def test_directive_reads_go_to_the_fake_tracker(prepared: serve.Fixture) -> None:
    """A directive read answers from the fake tracker and is recorded as evidence."""
    body = _client(prepared).get("/api/scopes/omnissiah/directive").json()
    assert (body["source"], body["text"]) == ("tracker", serve.TRUSTED_DIRECTIVE)
    evidence = json.loads((prepared.home / serve.EVIDENCE_FILE).read_text())
    assert (evidence["tracker"], evidence["directive_reads"]) == ("InMemoryTracker", ["OMNI"])


def test_the_tree_shows_the_seeded_projects(prepared: serve.Fixture) -> None:
    """The SME tree names each manifest project from the seeded tracker, with its SME."""
    body = _client(prepared).get("/api/chat/tree").json()
    assert body["error"] == ""
    pending = [body["root"]]
    projects: dict[str, tuple[str, str | None]] = {}
    while pending:
        node = pending.pop()
        pending.extend(node["children"])
        if node["kind"] == "project":
            projects[node["id"]] = (node["name"], node["agent_id"])
    assert projects == {
        "omnissiah": ("Omnissiah", serve.RUNNING_AGENT),
        "site": ("Website", serve.IDLE_AGENT),
    }


def test_the_tree_nests_the_team_and_initiative_under_the_workspace_hub(
    prepared: serve.Fixture,
) -> None:
    """The workspace hub roots the tree, holding the team, its initiative and its project."""
    root = _client(prepared).get("/api/chat/tree").json()["root"]

    def shape(node: dict[str, object]) -> tuple[object, ...]:
        """Reduce a node to its id, kind, state and children.

        Args:
            node: The node as the route serves it.

        Returns:
            The node's shape.
        """
        children = cast("list[dict[str, object]]", node["children"])
        return (node["id"], node["kind"], node["state"], tuple(shape(child) for child in children))

    assert shape(root) == (
        "hub",
        "root",
        "active",
        (
            (
                "omni-team",
                "team",
                "active",
                (("platform", "initiative", "active", (("omnissiah", "project", "active", ()),)),),
            ),
            ("site", "project", "active", ()),
        ),
    )
    assert root["agent_id"] == "workspace-ws-e2e"


def test_the_session_url_file_is_private(tmp_path: Path) -> None:
    """The session URL is written for its owner alone."""
    serve.write_session_url(tmp_path, "http://127.0.0.1:1/session?token=t")
    mode = stat.S_IMODE((tmp_path / serve.SESSION_URL_FILE).stat().st_mode)
    assert mode == 0o600


def test_the_audit_trail_holds_the_seeded_turns(prepared: serve.Fixture) -> None:
    """`omnissiah logs --audit` lists every seeded action, grouped into its turn."""
    config = str(prepared.config_path)
    every = CliRunner().invoke(cli_app, ["logs", "--audit", "--config", config])
    assert every.exit_code == 0
    assert len(every.output.splitlines()) == len(serve.audit_events(serve.SEEDED_AT))
    turn = turn_of(serve.FIRST_TURN_CAUSE)
    one = CliRunner().invoke(cli_app, ["logs", "--audit", "--turn", turn, "--config", config])
    tools = [line.split()[3] for line in one.output.splitlines()]
    assert tools == ["get_issue", "add_comment"]
