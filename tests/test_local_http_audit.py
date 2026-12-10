"""Tests for the local UI's audit routes and `omnissiah logs --audit`, over one shared store."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from omnissiah.cli.app import app as cli_app
from omnissiah.core.models import AgentId, AuditEvent, AuditOutcome, IssueKey
from omnissiah.local.audit_store import SqliteAuditSink, turn_of
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.http import create_app, new_token

pytestmark = pytest.mark.component

PORT: Final = 8767
TOKEN: Final = new_token()
ORIGIN: Final = f"http://127.0.0.1:{PORT}"
NOW: Final = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
OMNI: Final = AgentId("project-OMNI")
CAR: Final = AgentId("project-CAR")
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
EVENTS: Final = (
    AuditEvent(
        OMNI, "get_issue", AuditOutcome.DONE, NOW, "OMNI-1", issue=IssueKey("OMNI-1"), cause=("e1",)
    ),
    AuditEvent(
        OMNI,
        "set_issue_status",
        AuditOutcome.SHADOWED,
        NOW + timedelta(seconds=1),
        "OMNI-1",
        writes=True,
        shadow=True,
        issue=IssueKey("OMNI-1"),
        cause=("e1",),
    ),
    AuditEvent(
        CAR,
        "comment",
        AuditOutcome.DENIED,
        NOW + timedelta(seconds=2),
        "CAR-3",
        "observe only",
        writes=True,
        issue=IssueKey("CAR-3"),
        cause=("e2",),
    ),
)


def _install(tmp_path: Path, events: tuple[AuditEvent, ...] = EVENTS) -> Path:
    """Write a config and manifest and store audit events.

    Args:
        tmp_path: The directory to write into.
        events: The events to store, in order.

    Returns:
        The config file path.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    sink = SqliteAuditSink(tmp_path / "data", clock=lambda: NOW)

    async def write() -> None:
        """Record every event."""
        for event in events:
            await sink.record(event)

    try:
        asyncio.run(write())
    finally:
        sink.close()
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


def test_lists_every_action_newest_first_with_every_field(tmp_path: Path) -> None:
    """The log carries reads, shadowed writes and refusals, with their turn."""
    body = _client(_install(tmp_path)).get("/api/audit").json()
    assert body["next_before"] is None
    assert [entry["tool"] for entry in body["entries"]] == [
        "comment",
        "set_issue_status",
        "get_issue",
    ]
    assert body["entries"][1] == {
        "seq": 2,
        "at": "2026-12-10T12:00:01Z",
        "agent_id": OMNI,
        "tool": "set_issue_status",
        "outcome": "shadowed",
        "target": "OMNI-1",
        "detail": "",
        "writes": True,
        "shadow": True,
        "issue": "OMNI-1",
        "cause": ["e1"],
        "turn": turn_of(("e1",)),
    }


def test_filters_by_agent_issue_and_turn(tmp_path: Path) -> None:
    """Each query filter narrows the log."""
    client = _client(_install(tmp_path))
    by_agent = client.get("/api/audit", params={"agent": CAR}).json()["entries"]
    assert [entry["tool"] for entry in by_agent] == ["comment"]
    by_issue = client.get("/api/audit", params={"issue": "OMNI-1"}).json()["entries"]
    assert [entry["tool"] for entry in by_issue] == ["set_issue_status", "get_issue"]
    by_turn = client.get("/api/audit", params={"turn": turn_of(("e2",))}).json()["entries"]
    assert [entry["tool"] for entry in by_turn] == ["comment"]


def test_pages_back_with_before(tmp_path: Path) -> None:
    """A page's `next_before` reads the next, older page."""
    client = _client(_install(tmp_path))
    first = client.get("/api/audit", params={"limit": 2}).json()
    assert [entry["seq"] for entry in first["entries"]] == [3, 2]
    second = client.get("/api/audit", params={"limit": 2, "before": first["next_before"]}).json()
    assert [entry["seq"] for entry in second["entries"]] == [1]
    assert second["next_before"] is None


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 501}, {"before": 0}])
def test_rejects_out_of_range_paging(tmp_path: Path, params: dict[str, int]) -> None:
    """A limit or cursor out of range is a 422."""
    response = _client(_install(tmp_path)).get("/api/audit", params=params)
    assert response.status_code == 422


def test_an_install_without_a_trail_reads_empty(tmp_path: Path) -> None:
    """Before `up` stores anything, the log and the latest actions are empty."""
    client = _client(_install(tmp_path, ()))
    assert client.get("/api/audit").json() == {"entries": [], "next_before": None}
    (tmp_path / "data" / "audit.sqlite3").unlink()
    assert client.get("/api/audit").json() == {"entries": [], "next_before": None}
    assert client.get("/api/audit/latest").json() == {"entries": []}


def test_latest_holds_each_agents_newest_action(tmp_path: Path) -> None:
    """The Agents screen's last-action column reads one entry per SME."""
    body = _client(_install(tmp_path)).get("/api/audit/latest").json()
    assert [(entry["agent_id"], entry["tool"]) for entry in body["entries"]] == [
        (CAR, "comment"),
        (OMNI, "set_issue_status"),
    ]


def test_the_cli_prints_the_same_log_oldest_first(tmp_path: Path) -> None:
    """`logs --audit` reads the store the API reads and prints one line per action."""
    config = _install(tmp_path)
    result = CliRunner().invoke(cli_app, ["logs", "--audit", "-c", str(config)])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    turn = turn_of(("e1",))
    assert lines == [
        f"2026-12-10T12:00:00+00:00 turn={turn} project-OMNI get_issue done OMNI-1 OMNI-1",
        (
            f"2026-12-10T12:00:01+00:00 turn={turn} project-OMNI set_issue_status shadowed "
            "writes shadow OMNI-1 OMNI-1"
        ),
        (
            f"2026-12-10T12:00:02+00:00 turn={turn_of(('e2',))} project-CAR comment denied "
            "writes CAR-3 CAR-3 (observe only)"
        ),
    ]


def test_the_cli_filters_like_the_api(tmp_path: Path) -> None:
    """`--sme`, `--issue` and `--turn` narrow `logs --audit` as the query filters do."""
    config = str(_install(tmp_path))
    runner = CliRunner()
    by_sme = runner.invoke(cli_app, ["logs", "--audit", "--sme", CAR, "-c", config])
    assert [line.split()[3] for line in by_sme.output.splitlines()] == ["comment"]
    by_issue = runner.invoke(cli_app, ["logs", "--audit", "--issue", "OMNI-1", "-c", config])
    assert len(by_issue.output.splitlines()) == 2
    turn = turn_of(("e2",))
    by_turn = runner.invoke(cli_app, ["logs", "--audit", "--turn", turn, "-c", config])
    assert [line.split()[3] for line in by_turn.output.splitlines()] == ["comment"]
    last = runner.invoke(cli_app, ["logs", "--audit", "-n", "1", "-c", config])
    assert [line.split()[3] for line in last.output.splitlines()] == ["comment"]


def test_the_cli_refuses_audit_filters_without_audit(tmp_path: Path) -> None:
    """`--issue` and `--turn` mean nothing to the structured log, so they are refused."""
    config = str(_install(tmp_path))
    result = CliRunner().invoke(cli_app, ["logs", "--issue", "OMNI-1", "-c", config])
    assert result.exit_code == 1
    assert "--audit" in result.output


def test_the_cli_shows_detail_and_omits_empty_fields(tmp_path: Path) -> None:
    """An action with no issue, target or cause prints without them."""
    bare = replace(EVENTS[0], target="", issue=None, cause=())
    config = str(_install(tmp_path, (bare,)))
    result = CliRunner().invoke(cli_app, ["logs", "--audit", "-c", config])
    assert result.output.splitlines() == [
        "2026-12-10T12:00:00+00:00 turn=- project-OMNI get_issue done"
    ]
