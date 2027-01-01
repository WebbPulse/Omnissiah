"""Tests for the `omnissiah ui` server, driven in-process through the ASGI test client."""

import asyncio
import json
import re
import socket
from dataclasses import replace
from pathlib import Path
from typing import Final

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from omnissiah.cli import app as cli
from omnissiah.cli import ui as cli_ui
from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import AgentId
from omnissiah.core.registry import ChangeKind, Sme, SmeChange, SmeStatus
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.http import (
    NotLoopbackError,
    SessionGuard,
    bind_loopback,
    create_app,
    new_token,
    openapi_json,
    session_url,
)
from omnissiah.local.registry_store import SqliteRegistryStore

pytestmark = pytest.mark.component

PORT: Final = 8765
TOKEN: Final = new_token()
ORIGIN: Final = f"http://127.0.0.1:{PORT}"
COOKIE: Final = f"omnissiah_session_{PORT}"
ALL_INTERFACES: Final = "0.0.0.0"  # noqa: S104
CORE: Final = AgentId("project-OMNI")
HTML_ACCEPT: Final = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
OPENAPI_DOCUMENT: Final = Path(__file__).parent.parent / "frontend/src/api/openapi.json"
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
  - id: site
    tracker: {kind: project, id: WEB}
    repos:
      - repo: WebbPulse/WebbPulse-Site
        paths: ["**"]
    checks: [pytest]
    autonomy: observe
    model: claude-opus-5-5
"""


def _install(tmp_path: Path, *, register: bool = True) -> Path:
    """Write a config and manifest, and register the core SME for the `omnissiah` scope.

    Args:
        tmp_path: The directory to write into.
        register: Whether to register the SME.

    Returns:
        The config file path.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    if register:
        asyncio.run(_register(tmp_path / "data"))
    return path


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


async def _status(data_dir: Path) -> SmeStatus:
    """Read the core SME's status from the registry.

    Args:
        data_dir: The data directory.

    Returns:
        The status.
    """
    store = SqliteRegistryStore(data_dir)
    try:
        smes = await store.list_smes()
    finally:
        store.close()
    return next(sme.status for sme in smes if sme.agent_id == CORE)


def _app(config: Path, bundle: Path | None = None) -> FastAPI:
    """Build the server's application over a config file.

    Args:
        config: The config file.
        bundle: The frontend bundle directory; an empty one by default.

    Returns:
        The application.
    """
    service = LocalConfigService(config, {})
    return create_app(service, token=TOKEN, port=PORT, bundle=bundle or config.parent / "no-bundle")


def _client(app: FastAPI, *, signed_in: bool = True) -> TestClient:
    """Open a test client that addresses the server as `127.0.0.1:<port>`.

    Args:
        app: The application.
        signed_in: Whether to exchange the token for a session cookie first.

    Returns:
        The client.
    """
    client = TestClient(app, base_url=ORIGIN)
    if signed_in:
        response = client.get("/session", params={"token": TOKEN}, follow_redirects=False)
        assert response.status_code == 303
    return client


def test_the_printed_token_is_exchanged_for_a_strict_http_only_cookie(tmp_path: Path) -> None:
    """The session link sets an HttpOnly, SameSite=Strict cookie and redirects to the UI."""
    client = _client(_app(_install(tmp_path)), signed_in=False)
    response = client.get("/session", params={"token": TOKEN}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE}={TOKEN};")
    assert "HttpOnly" in cookie
    assert "SameSite=strict" in cookie
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("params", [{}, {"token": "wrong"}, {"token": TOKEN[:-1]}])
def test_a_wrong_or_missing_token_starts_no_session(tmp_path: Path, params: dict[str, str]) -> None:
    """A session link without the exact token is refused and sets no cookie."""
    client = _client(_app(_install(tmp_path)), signed_in=False)
    response = client.get("/session", params=params, follow_redirects=False)
    assert response.status_code == 401
    assert "set-cookie" not in response.headers
    assert TOKEN not in response.text


def test_the_api_answers_with_a_session_and_401s_without_one(tmp_path: Path) -> None:
    """Every API route needs the session cookie."""
    app = _app(_install(tmp_path))
    anonymous = _client(app, signed_in=False)
    for path in ("/api/health", "/api/scopes", "/api/global-cap", "/api/openapi.json"):
        response = anonymous.get(path)
        assert response.status_code == 401, path
        assert response.json()["detail"] == "no valid session"
    forged = TestClient(app, base_url=ORIGIN, cookies={COOKIE: "forged"})
    assert forged.get("/api/health").status_code == 401
    assert _client(app).get("/api/health").json() == {"status": "ok"}


@pytest.mark.parametrize(
    "host",
    [
        "evil.example",
        f"evil.example:{PORT}",
        "127.0.0.1",
        f"127.0.0.1:{PORT + 1}",
        f"{ALL_INTERFACES}:{PORT}",
    ],
)
def test_a_foreign_host_is_refused(tmp_path: Path, host: str) -> None:
    """A request whose Host is not this server on loopback is refused, session or not."""
    client = _client(_app(_install(tmp_path)))
    assert client.get("/api/health", headers={"host": host}).status_code == 403
    assert client.get("/", headers={"host": host}).status_code == 403


@pytest.mark.parametrize("host", [f"localhost:{PORT}", f"[::1]:{PORT}", f"LOCALHOST:{PORT}"])
def test_loopback_names_with_the_port_are_answered(tmp_path: Path, host: str) -> None:
    """The server answers every loopback name for its own port."""
    client = _client(_app(_install(tmp_path)))
    assert client.get("/api/health", headers={"host": host}).status_code == 200


def test_a_cross_origin_write_is_refused(tmp_path: Path) -> None:
    """A write from another origin is refused and changes nothing; reads are unaffected."""
    config = _install(tmp_path)
    client = _client(_app(config))
    foreign = {"origin": "http://evil.example"}
    response = client.put("/api/scopes/site/autonomy", json={"autonomy": "act"}, headers=foreign)
    assert response.status_code == 403
    assert (
        client.put("/api/global-cap", json={"daily_budget_usd": 5}, headers=foreign).status_code
        == 403
    )
    assert client.get("/api/scopes", headers=foreign).status_code == 200
    assert "daily_budget_usd" not in config.read_text()
    same_origin = client.put(
        "/api/scopes/site/autonomy", json={"autonomy": "act"}, headers={"origin": ORIGIN}
    )
    assert same_origin.status_code == 200


def test_scopes_list_every_manifest_scope(tmp_path: Path) -> None:
    """The scope list carries each scope's autonomy, source, SME and pause state."""
    scopes = _client(_app(_install(tmp_path))).get("/api/scopes").json()["scopes"]
    assert [scope["scope_id"] for scope in scopes] == ["omnissiah", "site"]
    assert scopes[0] == {
        "scope_id": "omnissiah",
        "tracker": "project OMNI",
        "enabled": True,
        "manifest_autonomy": "propose",
        "autonomy": "propose",
        "source": "manifest",
        "agent_id": CORE,
        "sme_status": "dormant",
        "paused": False,
    }
    assert (scopes[1]["agent_id"], scopes[1]["sme_status"]) == (None, None)


def test_an_api_autonomy_write_shows_in_the_cli_and_back(tmp_path: Path) -> None:
    """The API and the CLI read and write the same overrides."""
    config = _install(tmp_path)
    client = _client(_app(config))
    setting = client.put("/api/scopes/site/autonomy", json={"autonomy": "act"}).json()
    assert setting == {"scope_id": "site", "autonomy": "act", "source": "override"}
    listed = CliRunner().invoke(cli, ["scopes", "--config", str(config)])
    site_line = next(line for line in listed.output.splitlines() if line.startswith("site"))
    assert site_line.split()[2:4] == ["act", "override"]

    cleared = CliRunner().invoke(cli, ["autonomy", "site", "manifest", "--config", str(config)])
    assert cleared.exit_code == 0
    site = client.get("/api/scopes").json()["scopes"][1]
    assert (site["autonomy"], site["source"]) == ("observe", "manifest")


def test_clearing_an_override_goes_back_to_the_manifest(tmp_path: Path) -> None:
    """Deleting a scope's autonomy override restores its manifest level."""
    client = _client(_app(_install(tmp_path)))
    client.put("/api/scopes/omnissiah/autonomy", json={"autonomy": "shadow"})
    cleared = client.delete("/api/scopes/omnissiah/autonomy").json()
    assert cleared == {"scope_id": "omnissiah", "autonomy": "propose", "source": "manifest"}


def test_an_unknown_scope_or_level_is_reported(tmp_path: Path) -> None:
    """An unknown scope is a 404 and an unknown level a 422, both as problems."""
    client = _client(_app(_install(tmp_path)))
    missing = client.put("/api/scopes/nope/autonomy", json={"autonomy": "act"})
    assert missing.status_code == 404
    assert missing.json() == {"detail": "no scope 'nope' in the manifest", "problems": []}
    assert client.post("/api/scopes/nope/pause").status_code == 404
    invalid = client.put("/api/scopes/site/autonomy", json={"autonomy": "yolo"})
    assert invalid.status_code == 422
    assert invalid.json()["problems"][0].startswith("body.autonomy:")


def test_an_api_opt_out_shows_in_the_cli_and_back(tmp_path: Path) -> None:
    """The API writes the manifest's `enabled` flag that the CLI reads and writes."""
    config = _install(tmp_path)
    client = _client(_app(config))
    response = client.put("/api/scopes/site/enabled", json={"enabled": False})
    assert response.json() == {"scope_id": "site", "enabled": False, "changed": True}
    assert "    enabled: false\n" in (tmp_path / "manifest.yaml").read_text()
    assert client.get("/api/scopes").json()["scopes"][1]["enabled"] is False
    listed = CliRunner().invoke(cli, ["scopes", "--config", str(config)])
    site_line = next(line for line in listed.output.splitlines() if line.startswith("site"))
    assert site_line.split()[1] == "no"

    enabled = CliRunner().invoke(cli, ["scope", "enable", "site", "--config", str(config)])
    assert enabled.exit_code == 0
    assert client.get("/api/scopes").json()["scopes"][1]["enabled"] is True
    again = client.put("/api/scopes/site/enabled", json={"enabled": True}).json()
    assert again == {"scope_id": "site", "enabled": True, "changed": False}


def test_an_opt_in_for_an_unknown_scope_or_bad_flag_is_reported(tmp_path: Path) -> None:
    """An unknown scope is a 404 and a flag that is not a boolean a 422."""
    client = _client(_app(_install(tmp_path)))
    missing = client.put("/api/scopes/nope/enabled", json={"enabled": False})
    assert missing.status_code == 404
    assert missing.json() == {"detail": "no scope 'nope' in the manifest", "problems": []}
    invalid = client.put("/api/scopes/site/enabled", json={"enabled": "sometimes"})
    assert invalid.status_code == 422
    assert invalid.json()["problems"][0].startswith("body.enabled:")
    assert (tmp_path / "manifest.yaml").read_text() == MANIFEST


def test_an_opt_out_the_manifest_cannot_take_safely_is_refused(tmp_path: Path) -> None:
    """A manifest the editor cannot change safely is a 422 and stays as it was."""
    config = _install(tmp_path)
    flow = (
        "version: 1\n"
        "scopes:\n"
        "  - {id: site, tracker: {kind: project, id: WEB},"
        " repos: [{repo: WebbPulse/WebbPulse-Site, paths: ['**']}], checks: [pytest],"
        " autonomy: observe, model: claude-opus-5-5}\n"
    )
    (tmp_path / "manifest.yaml").write_text(flow)
    response = _client(_app(config)).put("/api/scopes/site/enabled", json={"enabled": False})
    assert response.status_code == 422
    assert response.json()["detail"] == "the write was refused"
    assert (tmp_path / "manifest.yaml").read_text() == flow


def test_pause_and_resume_change_the_scope_sme(tmp_path: Path) -> None:
    """Pausing a scope pauses its SME in the registry, and resuming releases it."""
    config = _install(tmp_path)
    client = _client(_app(config))
    paused = client.post("/api/scopes/omnissiah/pause").json()
    assert paused == {"paused": True, "changed": [CORE]}
    assert asyncio.run(_status(tmp_path / "data")) is SmeStatus.PAUSED
    assert client.get("/api/scopes").json()["scopes"][0]["paused"] is True
    resumed = client.post("/api/scopes/omnissiah/resume").json()
    assert resumed == {"paused": False, "changed": [CORE]}
    assert asyncio.run(_status(tmp_path / "data")) is SmeStatus.DORMANT


def test_pausing_a_scope_without_an_sme_is_a_conflict(tmp_path: Path) -> None:
    """A scope whose SME `omnissiah up` has not created yet cannot be paused."""
    client = _client(_app(_install(tmp_path)))
    response = client.post("/api/scopes/site/pause")
    assert response.status_code == 409
    assert "omnissiah up" in response.json()["detail"]


def test_pausing_a_retired_sme_is_a_conflict(tmp_path: Path) -> None:
    """A retired SME cannot be paused or resumed."""
    config = _install(tmp_path)
    asyncio.run(_retire(tmp_path / "data"))
    response = _client(_app(config)).post("/api/scopes/omnissiah/pause")
    assert response.status_code == 409


async def _retire(data_dir: Path) -> None:
    """Retire the core SME.

    Args:
        data_dir: The data directory.
    """
    store = SqliteRegistryStore(data_dir)
    try:
        before = next(sme for sme in await store.list_smes() if sme.agent_id == CORE)
        after = replace(before, status=SmeStatus.RETIRED)
        await store.apply([SmeChange(kind=ChangeKind.RETIRED, before=before, after=after)])
    finally:
        store.close()


def test_the_global_cap_is_read_set_and_removed(tmp_path: Path) -> None:
    """The cap round-trips through the config file and shows its source."""
    config = _install(tmp_path)
    client = _client(_app(config))
    assert client.get("/api/global-cap").json() == {"daily_budget_usd": None, "source": "unset"}
    set_cap = client.put("/api/global-cap", json={"daily_budget_usd": 12.5})
    assert set_cap.json() == {"daily_budget_usd": 12.5, "source": "file"}
    assert "daily_budget_usd = 12.5" in config.read_text()
    assert LocalConfigService(config, {}).global_cap().daily_budget_usd == 12.5
    removed = client.put("/api/global-cap", json={"daily_budget_usd": None}).json()
    assert removed == {"daily_budget_usd": None, "source": "unset"}
    assert config.read_text() == CONFIG


@pytest.mark.parametrize("value", [0, -3, "lots"])
def test_an_invalid_cap_is_refused(tmp_path: Path, value: object) -> None:
    """A cap that is not a positive number is a 422 and leaves the file alone."""
    config = _install(tmp_path)
    response = _client(_app(config)).put("/api/global-cap", json={"daily_budget_usd": value})
    assert response.status_code == 422
    assert response.json()["detail"] == "the request is invalid"
    assert config.read_text() == CONFIG


def test_a_refused_config_write_reports_its_problems(tmp_path: Path) -> None:
    """A write the service refuses is a 422 with the service's problems."""
    config = _install(tmp_path)
    client = _client(_app(config))
    config.unlink()
    response = client.put("/api/global-cap", json={"daily_budget_usd": 3})
    assert response.status_code == 422
    assert response.json()["detail"] == "the write was refused"
    assert response.json()["problems"] == [f"config file not found: {config}"]


def test_an_invalid_config_is_reported_with_its_problems(tmp_path: Path) -> None:
    """A broken config answers 500 with every problem, not a bare error."""
    config = _install(tmp_path)
    config.write_text(CONFIG.replace('kind = "standupless"', 'kind = "nope"'))
    response = _client(_app(config)).get("/api/scopes")
    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == "the config or manifest is invalid"
    assert body["problems"]


def test_an_invalid_manifest_is_reported_with_its_problems(tmp_path: Path) -> None:
    """A broken manifest answers 500 with every problem."""
    config = _install(tmp_path)
    (tmp_path / "manifest.yaml").write_text("version: 1\nscopes: nope\n")
    response = _client(_app(config)).get("/api/scopes")
    assert response.status_code == 500
    assert response.json()["problems"]


def test_an_unknown_route_answers_a_problem(tmp_path: Path) -> None:
    """A route the API does not have is a 404 problem."""
    response = _client(_app(_install(tmp_path))).get("/api/nope")
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found", "problems": []}


def test_the_built_bundle_is_served(tmp_path: Path) -> None:
    """With a bundle, the root serves its index page and its assets."""
    bundle = tmp_path / "bundle"
    (bundle / "assets").mkdir(parents=True)
    (bundle / "index.html").write_text("<!DOCTYPE html><title>Omnissiah UI</title>")
    (bundle / "assets" / "app.js").write_text("console.log('ui');")
    client = _client(_app(_install(tmp_path), bundle))
    assert "Omnissiah UI" in client.get("/").text
    assert client.get("/assets/app.js").text == "console.log('ui');"
    assert client.get("/api/health").json() == {"status": "ok"}


@pytest.mark.parametrize("section", ["/scopes", "/budgets", "/agents"])
def test_a_section_path_is_answered_with_the_index_page(tmp_path: Path, section: str) -> None:
    """A full page load of a UI section gets the bundle's index page, not a 404."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "index.html").write_text("<!DOCTYPE html><title>Omnissiah UI</title>")
    client = _client(_app(_install(tmp_path), bundle))
    page = client.get(section)
    assert page.status_code == 200
    assert "Omnissiah UI" in page.text
    assert client.get("/assets/missing.js").status_code == 404


def _bundled_client(tmp_path: Path) -> TestClient:
    """Open a signed-in client over an install with a one-page bundle.

    Args:
        tmp_path: The directory to write into.

    Returns:
        The client.
    """
    bundle = tmp_path / "bundle"
    (bundle / "assets").mkdir(parents=True)
    (bundle / "index.html").write_text("<!DOCTYPE html><title>Omnissiah UI</title>")
    (bundle / "assets" / "app.js").write_text("console.log('ui');")
    return _client(_app(_install(tmp_path), bundle))


@pytest.mark.parametrize("page", ["/scopes/omni.core", "/chat/project-OMNI/v1.2", "/a.b"])
def test_a_dotted_page_path_is_answered_with_the_index_page(tmp_path: Path, page: str) -> None:
    """A full page load of a path whose last segment has a dot still gets the index page."""
    response = _bundled_client(tmp_path).get(page, headers={"Accept": HTML_ACCEPT})
    assert response.status_code == 200
    assert "Omnissiah UI" in response.text


def test_a_missing_file_is_404_when_html_is_not_asked_for(tmp_path: Path) -> None:
    """A dotted path fetched as a script or stylesheet stays a 404."""
    client = _bundled_client(tmp_path)
    assert client.get("/scopes/omni.core", headers={"Accept": "*/*"}).status_code == 404
    assert client.get("/styles/site.css", headers={"Accept": "text/css"}).status_code == 404
    assert client.get("/assets/app.js").text == "console.log('ui');"


@pytest.mark.parametrize("path", ["/assets/missing.js", "/assets/chunk", "/assets/x/y.css"])
def test_a_missing_asset_is_404_even_for_a_browser_page_load(tmp_path: Path, path: str) -> None:
    """Nothing under `/assets` falls back to the index page."""
    response = _bundled_client(tmp_path).get(path, headers={"Accept": HTML_ACCEPT})
    assert response.status_code == 404
    assert "Omnissiah UI" not in response.text


@pytest.mark.parametrize("path", ["/api/nope", "/api/nope.json"])
def test_an_unknown_api_path_is_a_problem_even_with_a_bundle(tmp_path: Path, path: str) -> None:
    """An unknown API route is never answered with the index page."""
    response = _bundled_client(tmp_path).get(path, headers={"Accept": HTML_ACCEPT})
    assert response.status_code == 404
    assert "Omnissiah UI" not in response.text


@pytest.mark.parametrize("target", ["/chat/abc?turn=1", "/scopes/omni.core", "/agents"])
def test_the_session_link_returns_to_a_same_origin_next_path(tmp_path: Path, target: str) -> None:
    """A `next` that is a path on this server is where the session exchange redirects."""
    client = _client(_app(_install(tmp_path)), signed_in=False)
    params = {"token": TOKEN, "next": target}
    response = client.get("/session", params=params, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == target
    assert response.headers["set-cookie"].startswith(f"{COOKIE}={TOKEN};")


@pytest.mark.parametrize(
    "target",
    [
        "//evil.com",
        "/\\evil.com",
        "\\\\evil.com",
        "https://evil.com",
        "http:/evil.com",
        "/%2F%2Fevil",
        "/%2f%2fevil.com",
        "/%5Cevil.com",
        "javascript:alert(1)",
        "evil.com",
        "/\tevil.com",
        "/\nLocation: https://evil.com",
        "/%0d%0aSet-Cookie:x=1",
        "/a/..//evil.com",
        "",
    ],
)
def test_a_hostile_next_redirects_to_the_root(tmp_path: Path, target: str) -> None:
    """A `next` that could leave this server is ignored, and the session still starts."""
    client = _client(_app(_install(tmp_path)), signed_in=False)
    params = {"token": TOKEN, "next": target}
    response = client.get("/session", params=params, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert response.headers["set-cookie"].startswith(f"{COOKIE}={TOKEN};")


def test_a_wrong_token_ignores_next(tmp_path: Path) -> None:
    """Without the token, `next` leads nowhere: the exchange is refused."""
    client = _client(_app(_install(tmp_path)), signed_in=False)
    params = {"token": "wrong", "next": "/agents"}
    response = client.get("/session", params=params, follow_redirects=False)
    assert response.status_code == 401
    assert "location" not in response.headers


def test_without_a_bundle_the_root_says_so_and_the_api_works(tmp_path: Path) -> None:
    """With no bundle, the root explains the UI was not built and the API still answers."""
    client = _client(_app(_install(tmp_path)))
    page = client.get("/")
    assert page.status_code == 200
    assert "The UI was not built" in page.text
    assert client.get("/api/health").status_code == 200


def test_the_openapi_document_is_served_and_matches_the_frontend_copy(tmp_path: Path) -> None:
    """The served document describes every route, and the frontend's copy is current."""
    served = _client(_app(_install(tmp_path))).get("/api/openapi.json").json()
    assert set(served["paths"]) == {
        "/api/health",
        "/api/scopes",
        "/api/scopes/{scope_id}/autonomy",
        "/api/scopes/{scope_id}/directive",
        "/api/scopes/{scope_id}/enabled",
        "/api/scopes/{scope_id}/pause",
        "/api/scopes/{scope_id}/resume",
        "/api/budgets",
        "/api/budgets/scopes/{scope_id}",
        "/api/global-cap",
        "/api/agents",
        "/api/agents/{agent_id}/wake",
        "/api/agents/{agent_id}/pause",
        "/api/agents/{agent_id}/resume",
        "/api/spend",
        "/api/audit",
        "/api/audit/latest",
        "/api/constraints",
        "/api/constraints/{constraint_id}/lift",
        "/api/merge-halts",
        "/api/merge-halts/{owner}/{name}/clear",
        "/api/chat/threads",
        "/api/chat/threads/{thread_id}",
        "/api/chat/threads/{thread_id}/events",
        "/api/chat/threads/{thread_id}/messages",
        "/api/chat/threads/{thread_id}/queue/{queued_id}",
        "/api/chat/threads/{thread_id}/stop",
        "/api/chat/tree",
    }
    assert json.loads(openapi_json()) == served
    assert OPENAPI_DOCUMENT.read_text(encoding="utf-8") == openapi_json(), (
        "frontend/src/api/openapi.json is stale: run `uv run python -m scripts.export_openapi`"
    )


def test_the_guard_compares_tokens_and_hides_its_own() -> None:
    """Only the exact token matches, and the guard's repr never shows it."""
    guard = SessionGuard(token=TOKEN, port=PORT)
    assert guard.token_matches(TOKEN)
    assert not guard.token_matches(None)
    assert not guard.token_matches("")
    assert not guard.token_matches(f"{TOKEN}x")
    assert not guard.token_matches("tést")
    assert TOKEN not in repr(guard)


def test_the_session_url_carries_the_token_on_loopback() -> None:
    """The printed URL names the loopback host, the port and the token."""
    assert session_url("127.0.0.1", PORT, "abc") == f"http://127.0.0.1:{PORT}/session?token=abc"
    assert session_url("::1", PORT, "abc") == f"http://[::1]:{PORT}/session?token=abc"


@pytest.mark.parametrize("host", [ALL_INTERFACES, "::", "192.168.1.10", "localhost", "example.com"])
def test_only_loopback_addresses_are_bound(host: str) -> None:
    """Any host other than 127.0.0.1 or ::1 is refused before a socket is opened."""
    with pytest.raises(NotLoopbackError, match=re.escape("binds only 127.0.0.1 or ::1")):
        bind_loopback(host, 0)


def test_the_ui_command_refuses_a_non_loopback_host(tmp_path: Path) -> None:
    """`omnissiah ui --host 0.0.0.0` exits with a usage error and serves nothing."""
    result = CliRunner().invoke(
        cli, ["ui", "--host", ALL_INTERFACES, "--config", str(_install(tmp_path))]
    )
    assert result.exit_code == 2
    assert "binds only" in result.output


def test_the_ui_command_prints_a_tokenised_url_and_serves_the_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`omnissiah ui --no-open` prints a session URL that the served app accepts."""
    config = _install(tmp_path)
    served: list[FastAPI] = []
    opened: list[str] = []

    def record(app: FastAPI, _sock: socket.socket) -> None:
        """Keep the app instead of serving it."""
        served.append(app)

    monkeypatch.setattr(cli_ui, "serve", record)
    monkeypatch.setattr(cli_ui.webbrowser, "open", opened.append)
    result = CliRunner().invoke(
        cli, ["ui", "--no-open", "--no-build", "--port", "0", "--config", str(config)]
    )
    assert result.exit_code == 0, result.output
    url = next(word for word in result.output.split() if word.startswith("http://127.0.0.1:"))
    assert "/session?token=" in url
    assert opened == []
    client = TestClient(served[0], base_url=url.split("/session")[0])
    assert client.get("/api/health").status_code == 401
    assert client.get(url.removeprefix(str(client.base_url))).status_code == 200
    assert client.get("/api/health").json() == {"status": "ok"}


def test_the_ui_command_opens_the_browser_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without `--no-open`, the session URL is opened in the browser."""
    opened: list[str] = []

    def ignore(_app: FastAPI, _sock: socket.socket) -> None:
        """Serve nothing."""

    monkeypatch.setattr(cli_ui, "serve", ignore)
    monkeypatch.setattr(cli_ui.webbrowser, "open", opened.append)
    result = CliRunner().invoke(cli, ["ui", "--no-build", "--config", str(_install(tmp_path))])
    assert result.exit_code == 0, result.output
    assert len(opened) == 1
    assert opened[0] in result.output


def test_the_ui_command_reports_a_port_in_use(tmp_path: Path) -> None:
    """A port another listener holds is reported, with exit code 1."""
    holder = bind_loopback("127.0.0.1", 0)
    try:
        holder.listen()
        port = str(holder.getsockname()[1])
        result = CliRunner().invoke(
            cli, ["ui", "--no-open", "--port", port, "--config", str(_install(tmp_path))]
        )
    finally:
        holder.close()
    assert result.exit_code == 1
    assert f"Cannot listen on 127.0.0.1 port {port}" in result.output
