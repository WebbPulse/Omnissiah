"""Tests for `omnissiah plan`, the read-only rehearsal of `up`, against in-memory fakes."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from omnissiah.adapters.github import AppNotInstalledError, GitHubApiError, RepoRef
from omnissiah.adapters.github.permissions import APP_PERMISSIONS, GRANT_STEPS
from omnissiah.adapters.linear.client import LinearError
from omnissiah.adapters.standupless import StanduplessAPIError
from omnissiah.cli import app
from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind, parse_manifest
from omnissiah.core.models import Actor, ActorKind, AgentId, Secret
from omnissiah.core.registry import TrackerInitiative, TrackerProject, TrackerScopeState
from omnissiah.local.app import UpError
from omnissiah.local.config import load_config
from omnissiah.local.plan import (
    AdhocPlan,
    RepoPlan,
    ScopePlan,
    UpPlan,
    check_repos,
    manifest_repos,
    resolve_scopes,
    run_plan,
)
from tests.fakes import InMemoryKeychain, InMemoryTracker

if TYPE_CHECKING:
    from collections.abc import Mapping
    from contextlib import AsyncExitStack
    from pathlib import Path

    from omnissiah.adapters.github import InstallationToken, PermissionLevel
    from omnissiah.adapters.linear import LinearClient
    from omnissiah.core import Tracker
    from omnissiah.local.app import KeychainCredentials
    from omnissiah.local.config import LocalConfig
    from omnissiah.observability import Redactor

pytestmark = [pytest.mark.anyio, pytest.mark.component]

BOT = Actor("app-1", "omnissiah", ActorKind.APP)
TOKEN = "tracker-secret-value"  # noqa: S105
MANIFEST = """\
version: 1
scopes:
  - id: local
    tracker: {kind: project, id: P-LOCAL}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["src/omnissiah/local/**"]
    checks: [all-checks-passed]
    autonomy: observe
    model: claude-opus-5-5
  - id: core
    tracker: {kind: project, id: P-CORE}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
      - repo: WebbPulse/Other
        paths: ["**"]
    checks: [all-checks-passed]
    autonomy: propose
    model: claude-opus-5-5
  - id: retired
    tracker: {kind: project, id: P-DONE}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["docs/**"]
    checks: [all-checks-passed]
    model: claude-opus-5-5
  - id: missing
    tracker: {kind: project, id: P-TYPO}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["terraform/**"]
    checks: [all-checks-passed]
    model: claude-opus-5-5
"""
STANDUPLESS_CONFIG = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "standupless"
workspace_id = "ws-1"
"""
LINEAR_CONFIG = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "linear"
linear_auth = "api_key"
"""


def _tracker() -> InMemoryTracker:
    """Build a tracker holding two open projects, a closed one, an unlisted one and an initiative.

    Returns:
        The tracker.
    """
    tracker = InMemoryTracker(BOT)
    tracker.add_project(TrackerProject("P-LOCAL", "Local mode"))
    tracker.add_project(TrackerProject("P-CORE", "Core"))
    tracker.add_project(TrackerProject("P-DONE", "Done", TrackerScopeState.CLOSED))
    tracker.add_project(TrackerProject("P-SLACK", "Later"))
    tracker.add_initiative(
        TrackerInitiative("I-OMNI", "Omnissiah", project_ids=frozenset({"P-LOCAL"}))
    )
    return tracker


class FakeApp:
    """A GitHub App installed on some repositories, failing on others."""

    def __init__(
        self,
        installed: set[str],
        broken: set[str] | None = None,
        granted: Mapping[str, str] = APP_PERMISSIONS,
    ) -> None:
        """Create the App.

        Args:
            installed: The repositories it is installed on, as `owner/name`.
            broken: The repositories GitHub refuses to mint a token for.
            granted: The permissions its installation grants.
        """
        self.installed = installed
        self.broken = broken or set()
        self.granted = granted
        self.requests: list[tuple[str, dict[str, PermissionLevel] | None]] = []

    async def installation_permissions(self, repo: RepoRef) -> Mapping[str, str]:
        """Report what the installation grants.

        Args:
            repo: The repository.

        Returns:
            The granted permissions.
        """
        assert repo.full_name in self.installed
        return self.granted

    async def installation_token(
        self,
        repo: RepoRef,
        *,
        permissions: Mapping[str, PermissionLevel] | None = None,
    ) -> InstallationToken:
        """Mint a token, or fail the way GitHub would.

        Args:
            repo: The repository.
            permissions: The permissions asked for.

        Returns:
            The token.

        Raises:
            GitHubApiError: If GitHub refuses the repository.
            AppNotInstalledError: If the App is not installed on it.
        """
        name = f"{repo.owner}/{repo.name}"
        self.requests.append((name, None if permissions is None else dict(permissions)))
        if name in self.broken:
            msg = "bad credentials"
            raise GitHubApiError(msg, status_code=401)
        if name not in self.installed:
            msg = f"not installed on {name}"
            raise AppNotInstalledError(msg)
        from omnissiah.adapters.github import InstallationToken  # noqa: PLC0415

        return InstallationToken(Secret("x"), datetime.now(UTC) + timedelta(hours=1), repo)


def _opener(tracker: Tracker | None, error: Exception | None = None):  # noqa: ANN202
    """Build a tracker opener that hands over a tracker or raises.

    Args:
        tracker: The tracker to hand over.
        error: The error to raise instead, or None.

    Returns:
        The opener.
    """

    async def opener(
        _config: LocalConfig,
        _token: KeychainCredentials,
        _stack: AsyncExitStack,
        _redactor: Redactor,
    ) -> tuple[Tracker, LinearClient | None]:
        """Open the tracker.

        Returns:
            The tracker, and no Linear client.

        Raises:
            Exception: The configured error, if any.
        """
        if error is not None:
            raise error
        assert tracker is not None
        return tracker, None

    return opener


def _write(tmp_path: Path, config: str) -> Path:
    """Write a config and the manifest.

    Args:
        tmp_path: The directory to write into.
        config: The config text.

    Returns:
        The config file path.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(config)
    return path


async def test_resolve_scopes_attaches_open_scopes_and_flags_the_rest() -> None:
    """Open projects attach, closed or unknown ones are flagged, and unlisted ones are counted."""
    plan = await resolve_scopes(parse_manifest(MANIFEST), _tracker())
    by_id = {scope.scope_id: scope for scope in plan.scopes}
    assert [scope.scope_id for scope in plan.scopes] == ["local", "core", "retired", "missing"]
    assert by_id["local"].agent_id == AgentId("project-P-LOCAL")
    assert by_id["local"].name == "Local mode"
    assert by_id["local"].autonomy is Autonomy.OBSERVE
    assert by_id["core"].autonomy is Autonomy.PROPOSE
    assert by_id["retired"].agent_id is None
    assert by_id["missing"].agent_id is None
    assert plan.unlisted == 2
    assert plan.problems == [
        "scope retired: project P-DONE is not an open tracker scope",
        "scope missing: project P-TYPO is not an open tracker scope",
    ]


async def test_resolve_scopes_shows_opt_in_and_skips_opted_out_problems() -> None:
    """An opted-out scope is shown as such, attaches to nothing and is never a problem."""
    text = MANIFEST.replace("  - id: core\n", "  - id: core\n    enabled: false\n").replace(
        "  - id: missing\n", "  - id: missing\n    enabled: false\n"
    )
    manifest = parse_manifest(text)
    plan = await resolve_scopes(manifest, _tracker())
    by_id = {scope.scope_id: scope for scope in plan.scopes}
    assert {scope_id: scope.enabled for scope_id, scope in by_id.items()} == {
        "local": True,
        "core": False,
        "retired": True,
        "missing": False,
    }
    assert (by_id["core"].agent_id, by_id["core"].name) == (AgentId("project-P-CORE"), "Core")
    assert plan.unlisted == 3
    assert plan.problems == ["scope retired: project P-DONE is not an open tracker scope"]
    assert manifest_repos(manifest.opted_in()) == ("WebbPulse/Omnissiah",)


async def test_resolve_scopes_lists_the_adhoc_sme_with_its_autonomy() -> None:
    """The plan names the ad-hoc SME, propose by default and as the `adhoc` block sets it."""
    plan = await resolve_scopes(parse_manifest(MANIFEST), _tracker())
    assert plan.adhoc == AdhocPlan(AgentId("adhoc-summons"), Autonomy.PROPOSE, Model.OPUS)
    configured = parse_manifest(MANIFEST + "adhoc: {autonomy: observe, model: claude-fable-5-2}\n")
    plan = await resolve_scopes(configured, _tracker())
    assert plan.adhoc == AdhocPlan(AgentId("adhoc-summons"), Autonomy.OBSERVE, Model.FABLE)
    assert plan.unlisted == 2


async def test_resolve_scopes_writes_nothing_to_the_tracker() -> None:
    """A rehearsal reads projects and initiatives and changes no tracker state."""
    tracker = _tracker()
    await resolve_scopes(parse_manifest(MANIFEST), tracker)
    assert tracker.comments == {}
    assert tracker.issues == {}
    assert tracker.drafts == []


def test_manifest_repos_lists_each_repository_once() -> None:
    """Every repository a manifest names is listed once, sorted."""
    assert manifest_repos(parse_manifest(MANIFEST)) == ("WebbPulse/Omnissiah", "WebbPulse/Other")


async def test_check_repos_reports_reach_with_metadata_only_tokens() -> None:
    """Installed repositories pass, others say why, and every token asks for metadata only."""
    fake = FakeApp({"WebbPulse/Omnissiah"}, broken={"WebbPulse/Broken"})
    results = await check_repos(
        ["WebbPulse/Omnissiah", "WebbPulse/Other", "WebbPulse/Broken"], fake
    )
    assert results[0] == RepoPlan("WebbPulse/Omnissiah")
    assert results[1].problem == "the GitHub App is not installed on it"
    assert results[2].problem.startswith("the GitHub App cannot mint a token")
    assert {permissions == {"metadata": "read"} for _, permissions in fake.requests} == {True}


async def test_check_repos_names_each_permission_the_installation_lacks() -> None:
    """A reachable repository whose installation lacks permissions names each, and how to grant."""
    granted = {**APP_PERMISSIONS, "contents": "read"}
    del granted["administration"]
    fake = FakeApp({"WebbPulse/Omnissiah"}, granted=granted)
    (result,) = await check_repos(["WebbPulse/Omnissiah"], fake)
    assert "`administration: read` (not granted)" in result.problem
    assert "`contents: write` (granted only `read`)" in result.problem
    assert result.problem.count(GRANT_STEPS) == 2
    plan = UpPlan(scopes=(), unlisted=0, repos=(result,))
    assert plan.problems == [f"repo WebbPulse/Omnissiah: {result.problem}"]


def test_plan_problems_cover_orphans_and_unreachable_repos() -> None:
    """A plan's problems name each orphaned scope and each repository out of reach."""
    tracker = TrackerScope(TrackerScopeKind.PROJECT, "P-1")
    plan = UpPlan(
        scopes=(ScopePlan("a", tracker, Autonomy.OBSERVE, None, ""),),
        unlisted=0,
        repos=(RepoPlan("o/r", "the GitHub App is not installed on it"), RepoPlan("o/ok")),
    )
    assert plan.problems == [
        "scope a: project P-1 is not an open tracker scope",
        "repo o/r: the GitHub App is not installed on it",
    ]


@pytest.mark.parametrize(
    "config", [STANDUPLESS_CONFIG, LINEAR_CONFIG], ids=["standupless", "linear"]
)
async def test_run_plan_resolves_scopes_for_either_tracker(tmp_path: Path, config: str) -> None:
    """`run_plan` rehearses `up` the same way for a Standupless and a Linear tracker."""
    loaded = load_config(_write(tmp_path, config), {})
    plan = await run_plan(loaded, {}, InMemoryKeychain(), tracker_opener=_opener(_tracker()))
    assert [scope.agent_id is not None for scope in plan.scopes] == [True, True, False, False]
    assert plan.repos == ()
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize(
    "error",
    [StanduplessAPIError(401, None, f"401 for {TOKEN}"), LinearError(f"rejected {TOKEN}")],
    ids=["standupless", "linear"],
)
async def test_run_plan_reports_an_unreadable_tracker_without_its_secret(
    tmp_path: Path, error: Exception
) -> None:
    """A tracker that refuses the rehearsal becomes an `UpError` with the token masked."""
    loaded = load_config(_write(tmp_path, STANDUPLESS_CONFIG), {})
    environ = {"STANDUPLESS_API_TOKEN": TOKEN}
    with pytest.raises(UpError, match="cannot read the tracker") as raised:
        await run_plan(loaded, environ, InMemoryKeychain(), tracker_opener=_opener(None, error))
    assert TOKEN not in str(raised.value)


def test_plan_command_prints_each_scope_and_fails_on_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`omnissiah plan` lists every scope and repository, and exits 1 when any is not ready."""
    config = _write(tmp_path, STANDUPLESS_CONFIG)
    tracker = TrackerScope(TrackerScopeKind.PROJECT, "P-TYPO")
    result_plan = UpPlan(
        scopes=(
            ScopePlan(
                "local",
                TrackerScope(TrackerScopeKind.PROJECT, "P-LOCAL"),
                Autonomy.OBSERVE,
                AgentId("project-P-LOCAL"),
                "Local mode",
            ),
            ScopePlan("missing", tracker, Autonomy.OBSERVE, None, ""),
        ),
        unlisted=3,
        repos=(RepoPlan("WebbPulse/Omnissiah"),),
        adhoc=AdhocPlan(autonomy=Autonomy.ACT),
    )

    async def fake_run_plan(*_args: object, **_kwargs: object) -> UpPlan:
        """Return the canned plan.

        Returns:
            The plan.
        """
        return result_plan

    monkeypatch.setattr(importlib.import_module("omnissiah.cli.app"), "run_plan", fake_run_plan)
    environ = {
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        "CLAUDE_CODE_OAUTH_TOKEN": "c",
        "STANDUPLESS_API_TOKEN": "s",
    }
    result = CliRunner().invoke(app, ["plan", "-c", str(config)], env=environ)
    assert result.exit_code == 1
    assert "scope local: project-P-LOCAL 'Local mode' (observe)" in result.output
    assert "scope missing: project P-TYPO NOT OPEN on the tracker" in result.output
    assert "repo WebbPulse/Omnissiah: GitHub App installed" in result.output
    assert "3 other tracker scopes start paused (unlisted)" in result.output
    assert (
        "ad-hoc SME adhoc-summons: summoned outside every scope (act, claude-opus-5-5)"
        in result.output
    )
    assert "error: scope missing" in result.output


def test_plan_command_marks_an_opted_out_scope_and_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An opted-out scope prints as opted out, not as missing, and is not a problem."""
    config = _write(tmp_path, STANDUPLESS_CONFIG)
    result_plan = UpPlan(
        scopes=(
            ScopePlan(
                "local",
                TrackerScope(TrackerScopeKind.PROJECT, "P-LOCAL"),
                Autonomy.OBSERVE,
                AgentId("project-P-LOCAL"),
                "Local mode",
            ),
            ScopePlan(
                "parked",
                TrackerScope(TrackerScopeKind.PROJECT, "P-PARKED"),
                Autonomy.OBSERVE,
                None,
                "",
                enabled=False,
            ),
        ),
        unlisted=0,
    )

    async def fake_run_plan(*_args: object, **_kwargs: object) -> UpPlan:
        """Return the canned plan.

        Returns:
            The plan.
        """
        return result_plan

    monkeypatch.setattr(importlib.import_module("omnissiah.cli.app"), "run_plan", fake_run_plan)
    environ = {
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        "CLAUDE_CODE_OAUTH_TOKEN": "c",
        "STANDUPLESS_API_TOKEN": "s",
    }
    result = CliRunner().invoke(app, ["plan", "-c", str(config)], env=environ)
    assert result.exit_code == 0
    assert "scope local: project-P-LOCAL 'Local mode' (observe)" in result.output
    assert (
        "scope parked: project P-PARKED OPTED OUT, no SME "
        "(`omnissiah scope enable parked` opts it in)" in result.output
    )
    assert "NOT OPEN" not in result.output
    assert "error:" not in result.output


def test_plan_command_refuses_a_config_without_credentials(tmp_path: Path) -> None:
    """`plan` runs the same start-up checks as `up` and never reaches the tracker without them."""
    config = _write(tmp_path, STANDUPLESS_CONFIG)
    environ = {
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        "CLAUDE_CODE_OAUTH_TOKEN": "",
        "STANDUPLESS_API_TOKEN": "",
    }
    result = CliRunner().invoke(app, ["plan", "-c", str(config)], env=environ)
    assert result.exit_code == 1
    assert "error:" in result.output
