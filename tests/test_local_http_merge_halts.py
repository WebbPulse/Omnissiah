"""Tests for the merge halts' routes: list every stop and clear an unverified one."""

import asyncio
from contextlib import closing
from pathlib import Path
from typing import Final

import pytest
from fastapi.testclient import TestClient

from omnissiah.core.merging import HaltKind, MergeHalt
from omnissiah.core.models import IssueKey
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.http import create_app, new_token
from omnissiah.local.merge_store import DATABASE_NAME, SqliteMergeLedger

pytestmark = pytest.mark.component

PORT: Final = 8769
TOKEN: Final = new_token()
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
REASON: Final = (
    "GitHub refused an installation token for WebbPulse/Omnissiah: "
    "GitHub answered 422 to a token narrowed to administration: read; "
    "the installation may lack one of these permissions"
)


def _halt(kind: HaltKind) -> MergeHalt:
    """Build a stop on merging of one kind."""
    return MergeHalt(
        kind=kind,
        reason=REASON,
        base_ref="main",
        pull_request=7,
        issue=IssueKey("OMNI-443"),
        merge_sha="a" * 40,
    )


async def _stop(data_dir: Path, halts: dict[str, MergeHalt]) -> None:
    """Record stops on merging in a data directory's merge ledger."""
    with closing(SqliteMergeLedger(data_dir)) as ledger:
        for repo, halt in halts.items():
            await ledger.halt(repo, halt)


async def _halted(data_dir: Path, repo: str) -> MergeHalt | None:
    """Read a repository's stop from a data directory's merge ledger."""
    with closing(SqliteMergeLedger(data_dir)) as ledger:
        return await ledger.halted(repo)


def _client(tmp_path: Path, halts: dict[str, MergeHalt] | None = None) -> TestClient:
    """Install a config, record any stops, and open a signed-in client.

    Args:
        tmp_path: The directory to write into.
        halts: The stops to record by repository, or None to leave no ledger at all.

    Returns:
        The client.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    if halts is not None:
        asyncio.run(_stop(tmp_path / "data", halts))
    service = LocalConfigService(path, {})
    app = create_app(service, token=TOKEN, port=PORT, bundle=tmp_path / "no-bundle")
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
    response = client.get("/session", params={"token": TOKEN}, follow_redirects=False)
    assert response.status_code == 303
    return client


def test_listing_without_a_ledger_is_empty_and_creates_none(tmp_path: Path) -> None:
    """Reading the halts never creates the merge ledger."""
    body = _client(tmp_path).get("/api/merge-halts").json()
    assert body == {"halts": []}
    assert not (tmp_path / "data" / DATABASE_NAME).exists()


def test_listing_shows_every_halt_and_whether_it_may_be_cleared(tmp_path: Path) -> None:
    """Each stopped repository is listed with its kind, reason and clearability."""
    halts = {
        "WebbPulse/Omnissiah": _halt(HaltKind.UNVERIFIED),
        "WebbPulse/Site": _halt(HaltKind.BYPASS),
    }
    body = _client(tmp_path, halts).get("/api/merge-halts").json()
    common = {
        "reason": REASON,
        "base_ref": "main",
        "pull_request": 7,
        "issue": "OMNI-443",
        "merge_sha": "a" * 40,
    }
    assert body == {
        "halts": [
            {"repository": "webbpulse/omnissiah", "kind": "unverified", "clearable": True} | common,
            {"repository": "webbpulse/site", "kind": "bypass", "clearable": False} | common,
        ]
    }


def test_clearing_an_unverified_halt_lets_merging_resume(tmp_path: Path) -> None:
    """An unverified stop is cleared and answered back."""
    client = _client(tmp_path, {"WebbPulse/Omnissiah": _halt(HaltKind.UNVERIFIED)})
    response = client.post("/api/merge-halts/WebbPulse/Omnissiah/clear")
    assert response.status_code == 200
    assert response.json()["kind"] == "unverified"
    assert response.json()["repository"] == "webbpulse/omnissiah"
    assert asyncio.run(_halted(tmp_path / "data", "WebbPulse/Omnissiah")) is None
    assert client.get("/api/merge-halts").json() == {"halts": []}


def test_clearing_a_bypass_halt_is_refused_and_keeps_it(tmp_path: Path) -> None:
    """A bypass stop answers 409 and stays in force."""
    client = _client(tmp_path, {"WebbPulse/Site": _halt(HaltKind.BYPASS)})
    response = client.post("/api/merge-halts/WebbPulse/Site/clear")
    assert response.status_code == 409
    assert "only an unverified stop may be cleared" in response.json()["detail"]
    assert asyncio.run(_halted(tmp_path / "data", "WebbPulse/Site")) == _halt(HaltKind.BYPASS)


def test_clearing_where_merging_never_stopped_is_not_found(tmp_path: Path) -> None:
    """A repository with no stop answers 404."""
    response = _client(tmp_path, {}).post("/api/merge-halts/WebbPulse/Omnissiah/clear")
    assert response.status_code == 404
    assert response.json()["detail"] == "merging in WebbPulse/Omnissiah has not stopped"
