"""Tests that the checked-in dogfood and prototype configs stay loadable and complete."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Final

import pytest

from omnissiah.core.manifest import Autonomy, TrackerScopeKind, load_manifest
from omnissiah.core.manifest_checks import ownership_problems, shared_glob_problems
from omnissiah.core.merging import MergeConventions
from omnissiah.core.models import Actor, ActorKind, MergeMethod
from omnissiah.core.registry import TrackerProject
from omnissiah.local.config import LinearAuth, TrackerKind, check, load_config, resolve_credentials
from omnissiah.local.plan import resolve_scopes
from tests.fakes import InMemoryKeychain, InMemoryTracker

ROOT = Path(__file__).resolve().parents[1]
DOGFOOD = ROOT / "dogfood" / "omni"
PROTOTYPE = ROOT / "dogfood" / "prototype"
REPO = "WebbPulse/Omnissiah"
SANDBOX_REPO = "WebbPulse/omnissiah-e2e-sandbox"
ULID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
KEYCHAIN_SERVICE: Final = "omnissiah"
PROTOTYPE_KEYCHAIN_ACCOUNTS: Final = {
    "standupless": ("claude-oauth-token", "standupless-prod-agent-token"),
    "standupless-staging": ("claude-oauth-token", "standupless-staging-agent-token"),
    "linear": ("claude-oauth-token", "linear-client-id", "linear-client-secret"),
}
PROTOTYPES: Final = tuple(PROTOTYPE_KEYCHAIN_ACCOUNTS)
STAGING_API_URL: Final = "https://api.staging.standupless.dev"
STAGING_WORKSPACE_ID: Final = "01M2W4X0X0W3N82C29A3Q2AXAN"


def _repo_files() -> list[str]:
    """List every file git tracks in this repository, as `git ls-files` prints them.

    Returns:
        The repository-relative paths.
    """
    listed = subprocess.run(
        ["git", "ls-files"],  # noqa: S607
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return [line for line in listed.stdout.splitlines() if line]


def test_dogfood_config_loads_against_the_standupless_workspace() -> None:
    """The OMNI dogfood config names Standupless and resolves its manifest beside it."""
    config = load_config(DOGFOOD / "config.toml", {})
    assert config.tracker.kind is TrackerKind.STANDUPLESS
    assert config.manifest == DOGFOOD / "manifest.yaml"
    assert config.github is not None


def test_dogfood_manifest_roots_at_the_workspace_and_derives_omni_projects() -> None:
    """The manifest holds the workspace root at propose and the OMNI team hub at act."""
    manifest = load_manifest(DOGFOOD / "manifest.yaml")
    kinds = {scope.tracker.kind: scope for scope in manifest.scopes}
    assert set(kinds) == {TrackerScopeKind.WORKSPACE, TrackerScopeKind.TEAM}
    assert kinds[TrackerScopeKind.TEAM].tracker.id == "OMNI"
    assert {rule.repo for rule in kinds[TrackerScopeKind.TEAM].repos} == {REPO}
    assert kinds[TrackerScopeKind.WORKSPACE].repos == ()
    assert kinds[TrackerScopeKind.WORKSPACE].autonomy is Autonomy.PROPOSE
    assert kinds[TrackerScopeKind.TEAM].autonomy is Autonomy.ACT
    for scope in manifest.scopes:
        assert scope.checks == ("all-checks-passed",), scope.id


def test_dogfood_manifest_squashes_features_and_merges_releases() -> None:
    """Omnissiah's own repo squash-merges features, merge-commits staging and deletes heads."""
    manifest = load_manifest(DOGFOOD / "manifest.yaml")
    assert manifest.merge_conventions(REPO) == MergeConventions(
        method=MergeMethod.SQUASH,
        release_heads=frozenset({"staging"}),
        delete_branch=True,
    )


def test_dogfood_manifest_gives_every_repo_file_exactly_one_owner() -> None:
    """Every tracked file in this repository has one owning scope, and no glob is shared."""
    manifest = load_manifest(DOGFOOD / "manifest.yaml")
    assert shared_glob_problems(manifest) == []
    assert ownership_problems(manifest, REPO, _repo_files()) == []


def _prototype_environ(tmp_path: Path) -> dict[str, str]:
    """Point a prototype config's GitHub App key at a private stand-in file.

    Args:
        tmp_path: A directory the test owns.

    Returns:
        The override variables, so the check reads no file in the real home directory.
    """
    key = tmp_path / "github-app.pem"
    key.write_text("stand-in key")
    key.chmod(0o600)
    return {"OMNISSIAH_GITHUB_PRIVATE_KEY_FILE": str(key)}


def _keychain(accounts: tuple[str, ...]) -> InMemoryKeychain:
    """Build a keychain holding a placeholder under each account in the Omnissiah service.

    Args:
        accounts: The keychain accounts to fill.

    Returns:
        The in-memory keychain.
    """
    return InMemoryKeychain({(KEYCHAIN_SERVICE, account): "placeholder" for account in accounts})


def test_standupless_prototype_config_targets_the_omni_workspace() -> None:
    """The Standupless prototype names the workspace and reads its agent key, not a personal one."""
    config = load_config(PROTOTYPE / "standupless.toml", {})
    assert config.tracker.kind is TrackerKind.STANDUPLESS
    assert config.tracker.workspace_id is not None
    assert ULID.match(config.tracker.workspace_id)
    assert config.tracker.keychain_account == "standupless-prod-agent-token"
    assert config.tracker.credential_env == "STANDUPLESS_PROD_API_TOKEN"
    assert config.manifest == PROTOTYPE / "manifest-standupless.yaml"


def test_standupless_prototype_api_url_can_point_at_staging() -> None:
    """The Standupless prototype takes the tracker URL from the environment."""
    staging = "https://api.standupless.dev"
    config = load_config(PROTOTYPE / "standupless.toml", {"OMNISSIAH_TRACKER_API_URL": staging})
    assert config.tracker.api_url == staging


def test_standupless_staging_prototype_targets_the_staging_test_workspace() -> None:
    """The staging prototype names the staging API, the "test" workspace and its own manifest."""
    config = load_config(PROTOTYPE / "standupless-staging.toml", {})
    assert config.tracker.kind is TrackerKind.STANDUPLESS
    assert config.tracker.api_url == STAGING_API_URL
    assert config.tracker.workspace_id == STAGING_WORKSPACE_ID
    assert config.tracker.keychain_account == "standupless-staging-agent-token"
    assert config.tracker.credential_env == "STANDUPLESS_STAGING_API_TOKEN"
    assert config.manifest == PROTOTYPE / "manifest-standupless-staging.yaml"


def test_standupless_staging_prototype_keeps_apart_from_the_production_prototype() -> None:
    """The staging and production prototypes share no token, workspace, project or state."""
    production = load_config(PROTOTYPE / "standupless.toml", {})
    staging = load_config(PROTOTYPE / "standupless-staging.toml", {})
    assert production.github is not None
    assert staging.github is not None
    assert staging.tracker.keychain_account != production.tracker.keychain_account
    assert staging.tracker.credential_env != production.tracker.credential_env
    assert staging.tracker.workspace_id != production.tracker.workspace_id
    assert staging.data_dir != production.data_dir
    assert staging.github.workspace_dir != production.github.workspace_dir
    staging_projects = {scope.tracker.id for scope in load_manifest(staging.manifest).scopes}
    production_projects = {scope.tracker.id for scope in load_manifest(production.manifest).scopes}
    assert staging_projects.isdisjoint(production_projects)


def test_standupless_staging_prototype_ignores_the_production_token(tmp_path: Path) -> None:
    """The production Standupless token, in the keychain or the environment, is never used."""
    environ = {**_prototype_environ(tmp_path), "STANDUPLESS_API_TOKEN": "production"}
    config = load_config(PROTOTYPE / "standupless-staging.toml", environ)
    keychain = _keychain(("claude-oauth-token", "standupless-api-token"))
    problems = check(config, environ, resolve_credentials(config, environ, keychain))
    assert any(repr("standupless-staging-agent-token") in problem for problem in problems)


def test_linear_prototype_config_mints_app_tokens() -> None:
    """The Linear prototype mints its own app-actor token from the keychain client secret."""
    config = load_config(PROTOTYPE / "linear.toml", {})
    assert config.tracker.kind is TrackerKind.LINEAR
    assert config.tracker.linear_auth is LinearAuth.APP
    assert config.tracker.keychain_account == "linear-client-secret"
    assert config.manifest == PROTOTYPE / "manifest-linear.yaml"


@pytest.mark.parametrize("name", PROTOTYPES)
def test_prototype_config_runs_one_propose_sme_on_the_sandbox(name: str) -> None:
    """Each prototype runs one scope, at propose, on the whole sandbox repository."""
    config = load_config(PROTOTYPE / f"{name}.toml", {})
    manifest = load_manifest(config.manifest)
    assert len(manifest.scopes) == 1
    (scope,) = manifest.scopes
    assert scope.tracker.kind is TrackerScopeKind.PROJECT
    assert scope.autonomy is Autonomy.PROPOSE
    assert scope.checks == ("all-checks-passed",)
    assert [(rule.repo, rule.paths) for rule in scope.repos] == [(SANDBOX_REPO, ("**",))]
    assert config.github is not None
    assert config.auth.keychain_service == KEYCHAIN_SERVICE
    assert config.auth.keychain_account == "claude-oauth-token"


@pytest.mark.parametrize("name", PROTOTYPES)
def test_prototype_config_keeps_its_state_apart_from_the_dogfood(name: str) -> None:
    """Each prototype keeps its own data and clones, away from the OMNI dogfood and each other."""
    dogfood = load_config(DOGFOOD / "config.toml", {})
    config = load_config(PROTOTYPE / f"{name}.toml", {})
    assert config.github is not None
    assert dogfood.github is not None
    assert config.data_dir != dogfood.data_dir
    assert config.github.workspace_dir != dogfood.github.workspace_dir
    assert name in config.data_dir.parts
    assert name in config.github.workspace_dir.parts


@pytest.mark.parametrize("name", PROTOTYPES)
def test_prototype_config_check_passes_with_its_keychain_accounts(
    name: str, tmp_path: Path
) -> None:
    """`config check` finds nothing wrong once the named keychain accounts are filled."""
    environ = _prototype_environ(tmp_path)
    config = load_config(PROTOTYPE / f"{name}.toml", environ)
    keychain = _keychain(PROTOTYPE_KEYCHAIN_ACCOUNTS[name])
    assert check(config, environ, resolve_credentials(config, environ, keychain)) == []


@pytest.mark.parametrize("name", PROTOTYPES)
def test_prototype_config_check_names_each_missing_keychain_account(
    name: str, tmp_path: Path
) -> None:
    """With an empty keychain, `config check` names every account the config needs."""
    environ = _prototype_environ(tmp_path)
    config = load_config(PROTOTYPE / f"{name}.toml", environ)
    problems = check(config, environ, resolve_credentials(config, environ, InMemoryKeychain()))
    for account in PROTOTYPE_KEYCHAIN_ACCOUNTS[name]:
        assert any(repr(account) in problem for problem in problems), account


@pytest.mark.parametrize(
    "path",
    [
        DOGFOOD / "config.toml",
        PROTOTYPE / "standupless.toml",
        PROTOTYPE / "standupless-staging.toml",
    ],
)
def test_standupless_dogfood_configs_require_an_agent_key(path: Path) -> None:
    """Every Standupless dogfood config refuses a person's key, whose handovers wake no SME."""
    config = load_config(path, {})
    assert config.tracker.kind is TrackerKind.STANDUPLESS
    assert config.tracker.require_agent is True


@pytest.mark.anyio
@pytest.mark.parametrize("name", PROTOTYPES)
async def test_prototype_plan_reports_one_sme(name: str) -> None:
    """`plan` attaches the one scope to one SME once its tracker project is open."""
    manifest = load_manifest(load_config(PROTOTYPE / f"{name}.toml", {}).manifest)
    tracker = InMemoryTracker(Actor("app-1", "omnissiah", ActorKind.APP))
    tracker.add_project(TrackerProject(manifest.scopes[0].tracker.id, "Prototype sandbox"))
    plan = await resolve_scopes(manifest, tracker)
    assert [scope.agent_id is not None for scope in plan.scopes] == [True]
    assert plan.unlisted == 0
    assert plan.problems == []
