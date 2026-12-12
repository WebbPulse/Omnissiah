"""Tests for the constraints section's routes: list, add and lift, owner-checked."""

import asyncio
import getpass
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest
from fastapi.testclient import TestClient

from omnissiah.core.ownership import Principal, PrincipalKind
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.http import create_app, new_token
from omnissiah.local.ownership_store import SqliteOwnershipStore

pytestmark = pytest.mark.component

PORT: Final = 8768
TOKEN: Final = new_token()
NOW: Final = datetime(2026, 12, 10, 9, tzinfo=UTC)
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
FREEZE: Final = {
    "kind": "release_freeze",
    "reason": "holiday freeze",
    "repo": "acme/app",
    "branch": "main",
}


def _ownership(owner: str) -> str:
    """Build an ownership config with one owner."""
    return (
        f"version: 1\nowner: {owner}\nareas:\n  - id: platform\n    teams: [PLAT]\n"
        "    scopes: [omnissiah]\n    default_scope: omnissiah\n"
    )


async def _own(data_dir: Path, owner: str) -> None:
    """Write an ownership config naming one owner."""
    with closing(SqliteOwnershipStore(data_dir, clock=lambda: NOW)) as store:
        await store.write(_ownership(owner), Principal(owner, PrincipalKind.PERSON))


def _client(tmp_path: Path, owner: str | None) -> TestClient:
    """Install a config, optionally an ownership config, and open a signed-in client.

    Args:
        tmp_path: The directory to write into.
        owner: Who owns the ownership config, or None to write none.

    Returns:
        The client.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    if owner is not None:
        asyncio.run(_own(tmp_path / "data", owner))
    service = LocalConfigService(path, {}, clock=lambda: NOW)
    app = create_app(service, token=TOKEN, port=PORT, bundle=tmp_path / "no-bundle")
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
    response = client.get("/session", params={"token": TOKEN}, follow_redirects=False)
    assert response.status_code == 303
    return client


def test_no_constraints_reads_as_an_empty_list(tmp_path: Path) -> None:
    """Before anything is recorded the list is empty and nobody may write."""
    body = _client(tmp_path, None).get("/api/constraints").json()
    assert body == {"constraints": [], "principal": getpass.getuser(), "may_write": False}


def test_the_owner_adds_and_lifts_a_freeze(tmp_path: Path) -> None:
    """The owner records a freeze, sees it listed, and lifts it."""
    client = _client(tmp_path, getpass.getuser())
    added = client.post("/api/constraints", json=FREEZE)
    assert added.status_code == 201
    constraint = added.json()
    assert (constraint["repo"], constraint["branch"], constraint["active"]) == (
        "acme/app",
        "main",
        True,
    )
    listed = client.get("/api/constraints").json()
    assert listed["may_write"]
    assert [item["id"] for item in listed["constraints"]] == [constraint["id"]]
    lifted = client.post(f"/api/constraints/{constraint['id']}/lift")
    assert lifted.status_code == 200
    assert lifted.json()["active"] is False


def test_someone_else_is_forbidden(tmp_path: Path) -> None:
    """A person who neither owns nor writes the ownership config gets a 403."""
    response = _client(tmp_path, "someone-else").post("/api/constraints", json=FREEZE)
    assert response.status_code == 403
    assert "neither the owner" in response.json()["detail"]


def test_a_freeze_without_a_repository_is_invalid(tmp_path: Path) -> None:
    """A freeze that names no repository is refused as invalid."""
    client = _client(tmp_path, getpass.getuser())
    response = client.post("/api/constraints", json={**FREEZE, "repo": None})
    assert response.status_code == 422


def test_a_naive_until_is_invalid(tmp_path: Path) -> None:
    """An end time with no offset is refused before anything is written."""
    client = _client(tmp_path, getpass.getuser())
    response = client.post("/api/constraints", json={**FREEZE, "until": "2026-12-24T17:00:00"})
    assert response.status_code == 422


def test_lifting_an_unknown_constraint_is_not_found(tmp_path: Path) -> None:
    """Lifting an id that was never recorded answers 404."""
    response = _client(tmp_path, getpass.getuser()).post("/api/constraints/missing/lift")
    assert response.status_code == 404
    assert response.json()["detail"] == "there is no constraint missing"
