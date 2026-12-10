"""Tests for the scopes section's routes: the details and ad-hoc SME the Scopes screen shows."""

from pathlib import Path
from typing import Final

import pytest
from fastapi.testclient import TestClient

from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.http import create_app, new_token

pytestmark = pytest.mark.component

PORT: Final = 8766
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
    description: The orchestrator itself.
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
      - repo: WebbPulse/terraform-provider-webbpulse
        paths: ["**"]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
  - id: launch
    tracker: {kind: initiative, id: INIT-1}
    repos:
      - repo: WebbPulse/WebbPulse-Site
        paths: ["**"]
    checks: [pytest]
    autonomy: observe
    model: claude-opus-5-5
"""


def _client(tmp_path: Path, manifest: str = MANIFEST) -> TestClient:
    """Install a config and manifest, and open a signed-in client on the server over them.

    Args:
        tmp_path: The directory to write into.
        manifest: The manifest text.

    Returns:
        The client.
    """
    (tmp_path / "manifest.yaml").write_text(manifest)
    config = tmp_path / "config.toml"
    config.write_text(CONFIG)
    app = create_app(
        LocalConfigService(config, {}), token=TOKEN, port=PORT, bundle=tmp_path / "no-bundle"
    )
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
    response = client.get("/session", params={"token": TOKEN}, follow_redirects=False)
    assert response.status_code == 303
    return client


def test_the_list_carries_each_scope_description_and_repos(tmp_path: Path) -> None:
    """Each scope's details follow the manifest, in manifest order."""
    body = _client(tmp_path).get("/api/scopes").json()
    assert [scope["tracker"] for scope in body["scopes"]] == ["project OMNI", "initiative INIT-1"]
    assert body["details"] == [
        {
            "scope_id": "omnissiah",
            "description": "The orchestrator itself.",
            "repos": ["WebbPulse/Omnissiah", "WebbPulse/terraform-provider-webbpulse"],
        },
        {"scope_id": "launch", "description": "", "repos": ["WebbPulse/WebbPulse-Site"]},
    ]


def test_the_adhoc_sme_defaults_to_propose(tmp_path: Path) -> None:
    """A manifest without an `adhoc` block lists the ad-hoc SME at propose."""
    assert _client(tmp_path).get("/api/scopes").json()["adhoc"] == {"autonomy": "propose"}


def test_the_adhoc_sme_shows_the_manifest_autonomy(tmp_path: Path) -> None:
    """The ad-hoc SME's autonomy comes from the manifest's `adhoc` block."""
    client = _client(tmp_path, MANIFEST + "adhoc:\n  autonomy: shadow\n")
    assert client.get("/api/scopes").json()["adhoc"] == {"autonomy": "shadow"}


def test_an_opt_out_shows_in_the_details_list_unchanged(tmp_path: Path) -> None:
    """Opting a scope out changes its flag but keeps its details in the list."""
    client = _client(tmp_path)
    assert client.put("/api/scopes/launch/enabled", json={"enabled": False}).status_code == 200
    body = client.get("/api/scopes").json()
    assert [scope["enabled"] for scope in body["scopes"]] == [True, False]
    assert [detail["scope_id"] for detail in body["details"]] == ["omnissiah", "launch"]
