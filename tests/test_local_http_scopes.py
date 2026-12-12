"""Tests for the scopes section's routes: the details and ad-hoc SME the Scopes screen shows."""

import os
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnissiah.adapters.linear.client import LinearClient
from omnissiah.adapters.standupless import StanduplessError
from omnissiah.core.directive import UNTRUSTED_AUTHOR, EffectiveDirective, resolve_directive
from omnissiah.core.interfaces import Tracker
from omnissiah.core.manifest import TrackerScope, TrackerScopeKind
from omnissiah.core.models import Directive
from omnissiah.local import app as local_app
from omnissiah.local.app import CredentialCache, KeychainCredentials
from omnissiah.local.config import DEFAULT_TRACKER_CREDENTIAL_ENV, LocalConfig, TrackerKind
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.http import create_app, new_token
from omnissiah.local.http.routes import scopes
from omnissiah.local.http.routes.scopes import DirectiveUnavailableError, directive_reader
from omnissiah.observability import Redactor
from tests.fakes import InMemoryKeychain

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


EDITED: Final = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)
EDIT_URL: Final = "https://linear.app/acme/project/omni"
SECRET: Final = "stup-secret-token-value"  # noqa: S105


@dataclass(slots=True)
class FakeDirectiveReader:
    """Stands in for the tracker read, recording what each call asked for.

    Attributes:
        directive: What the tracker holds, or None if it holds no directive.
        failure: Why the tracker cannot be read, or None when it can.
        reads: The tracker scope and fallback of every call, in order.
    """

    directive: Directive | None = None
    failure: str | None = None
    reads: list[tuple[TrackerScope, str]] = field(default_factory=list[tuple[TrackerScope, str]])

    async def __call__(
        self, config: LocalConfig, scope: TrackerScope, fallback: str
    ) -> EffectiveDirective:
        """Answer one read the way `read_directive` would.

        Args:
            config: The local configuration.
            scope: The tracker project or initiative.
            fallback: The manifest's description for the scope.

        Returns:
            The effective directive.

        Raises:
            DirectiveUnavailableError: When the fake is told the tracker cannot be read.
        """
        del config
        self.reads.append((scope, fallback))
        if self.failure is not None:
            raise DirectiveUnavailableError(self.failure)
        return resolve_directive(self.directive, fallback)


def _directive(*, author_is_human: bool) -> Directive:
    """Build a tracker directive.

    Args:
        author_is_human: Whether a human member of the workspace last wrote it.

    Returns:
        The directive.
    """
    return Directive(
        text="Ship the Scopes screen first.",
        version="abc123@2026-12-10T09:30:00+00:00",
        updated_at=EDITED,
        author_ids=("user-1",) if author_is_human else (),
        author_is_human=author_is_human,
        url=EDIT_URL,
    )


def _app(tmp_path: Path, manifest: str = MANIFEST) -> FastAPI:
    """Install a config and manifest, and build the server over them.

    Args:
        tmp_path: The directory to write into.
        manifest: The manifest text.

    Returns:
        The app.
    """
    (tmp_path / "manifest.yaml").write_text(manifest)
    config = tmp_path / "config.toml"
    config.write_text(CONFIG)
    return create_app(
        LocalConfigService(config, {}), token=TOKEN, port=PORT, bundle=tmp_path / "no-bundle"
    )


def _signed_in(app: FastAPI) -> TestClient:
    """Open a signed-in client on an app.

    Args:
        app: The app.

    Returns:
        The client.
    """
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
    response = client.get("/session", params={"token": TOKEN}, follow_redirects=False)
    assert response.status_code == 303
    return client


def _client(tmp_path: Path, manifest: str = MANIFEST) -> TestClient:
    """Install a config and manifest, and open a signed-in client on the server over them.

    Args:
        tmp_path: The directory to write into.
        manifest: The manifest text.

    Returns:
        The client.
    """
    return _signed_in(_app(tmp_path, manifest))


def _directive_client(tmp_path: Path, reader: FakeDirectiveReader) -> TestClient:
    """Open a signed-in client whose directive reads go to a fake tracker.

    Args:
        tmp_path: The directory to write into.
        reader: The fake tracker read.

    Returns:
        The client.
    """
    app = _app(tmp_path)
    app.dependency_overrides[directive_reader] = lambda: reader
    return _signed_in(app)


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


def test_a_human_written_tracker_directive_is_followed_with_its_edit_link(
    tmp_path: Path,
) -> None:
    """A directive a workspace member last wrote is the one followed, and links to its edit."""
    reader = FakeDirectiveReader(directive=_directive(author_is_human=True))
    body = _directive_client(tmp_path, reader).get("/api/scopes/omnissiah/directive").json()
    assert body == {
        "scope_id": "omnissiah",
        "tracker_kind": "standupless",
        "tracker_scope": "project OMNI",
        "source": "tracker",
        "text": "Ship the Scopes screen first.",
        "version": "abc123@2026-12-10T09:30:00+00:00",
        "trusted": True,
        "rejected": "",
        "tracker_text": "Ship the Scopes screen first.",
        "tracker_version": "abc123@2026-12-10T09:30:00+00:00",
        "updated_at": "2026-12-10T09:30:00Z",
        "author_ids": ["user-1"],
        "edit_url": EDIT_URL,
        "error": "",
    }


def test_the_read_uses_the_scope_tracker_and_manifest_description(tmp_path: Path) -> None:
    """Before an SME exists, the scope's own tracker object and description are read."""
    reader = FakeDirectiveReader()
    _directive_client(tmp_path, reader).get("/api/scopes/launch/directive")
    _directive_client(tmp_path, reader).get("/api/scopes/omnissiah/directive")
    assert reader.reads == [
        (TrackerScope(TrackerScopeKind.INITIATIVE, "INIT-1"), ""),
        (TrackerScope(TrackerScopeKind.PROJECT, "OMNI"), "The orchestrator itself."),
    ]


def test_an_untrusted_directive_falls_back_to_the_manifest_and_says_why(
    tmp_path: Path,
) -> None:
    """A directive with no known human author is shown but not followed, with the reason."""
    reader = FakeDirectiveReader(directive=_directive(author_is_human=False))
    body = _directive_client(tmp_path, reader).get("/api/scopes/omnissiah/directive").json()
    assert body["source"] == "manifest"
    assert body["text"] == "The orchestrator itself."
    assert body["trusted"] is False
    assert body["rejected"] == UNTRUSTED_AUTHOR
    assert body["tracker_text"] == "Ship the Scopes screen first."
    assert body["author_ids"] == []
    assert body["edit_url"] == EDIT_URL


def test_a_scope_with_no_directive_and_no_description_has_none(tmp_path: Path) -> None:
    """With nothing in the tracker or the manifest, the SME runs with no directive."""
    body = (
        _directive_client(tmp_path, FakeDirectiveReader())
        .get("/api/scopes/launch/directive")
        .json()
    )
    assert body["source"] == "none"
    assert body["text"] == ""
    assert body["tracker_text"] is None
    assert body["edit_url"] == ""


def test_an_unreadable_tracker_reports_the_error_and_the_fallback(tmp_path: Path) -> None:
    """A failed tracker read is reported, alongside the manifest description it falls to."""
    reader = FakeDirectiveReader(failure="no Standupless token")
    response = _directive_client(tmp_path, reader).get("/api/scopes/omnissiah/directive")
    assert response.status_code == 200
    body = response.json()
    assert body["error"] == "no Standupless token"
    assert body["source"] == "manifest"
    assert body["text"] == "The orchestrator itself."
    assert body["trusted"] is False


def test_an_unknown_scope_directive_is_404(tmp_path: Path) -> None:
    """Asking for a scope the manifest does not have is not found, and reads nothing."""
    reader = FakeDirectiveReader()
    response = _directive_client(tmp_path, reader).get("/api/scopes/nope/directive")
    assert response.status_code == 404
    assert reader.reads == []


def test_a_tracker_failure_never_shows_the_tracker_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real reader redacts the tracker token from a failure before it is shown."""

    async def failing_opener(
        config: LocalConfig,
        credentials: KeychainCredentials,
        stack: AsyncExitStack,
        redactor: Redactor,
    ) -> tuple[Tracker, LinearClient | None]:
        """Fail the way a tracker that echoes its credential would.

        Args:
            config: The local configuration.
            credentials: The tracker token's provider.
            stack: Unused.
            redactor: Unused.

        Raises:
            StanduplessError: Always, quoting the token.
        """
        del config, stack, redactor
        secret = credentials.lookup()
        token = "" if secret is None else secret.reveal()
        msg = f"401 for bearer {token}"
        raise StanduplessError(msg)

    monkeypatch.setenv(DEFAULT_TRACKER_CREDENTIAL_ENV[TrackerKind.STANDUPLESS], SECRET)
    monkeypatch.setattr(local_app, "SystemKeychain", InMemoryKeychain)
    monkeypatch.setattr(local_app, "PROCESS_CREDENTIALS", CredentialCache())
    monkeypatch.setattr(scopes, "open_tracker", failing_opener)
    body = _client(tmp_path).get("/api/scopes/omnissiah/directive").json()
    assert body["error"].startswith("401 for bearer ")
    assert SECRET not in body["error"]
    assert body["source"] == "manifest"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_manifest_the_server_cannot_write_is_a_422_naming_the_file(tmp_path: Path) -> None:
    """A filesystem that refuses the write is a refusal with a reason, not a bare 500."""
    client = _client(tmp_path)
    tmp_path.chmod(0o555)
    try:
        response = client.put("/api/scopes/launch/enabled", json={"enabled": False})
    finally:
        tmp_path.chmod(0o755)
    assert response.status_code == 422
    body = response.json()
    assert body["detail"] == "the write was refused"
    assert body["problems"] == [
        f"cannot write {tmp_path / 'manifest.yaml'}: Permission denied; check its permissions"
    ]
    assert (tmp_path / "manifest.yaml").read_text() == MANIFEST
