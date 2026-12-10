"""Tests that the checked-in dogfood config for the OMNI team stays loadable and complete."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from omnissiah.core.manifest import TrackerScopeKind, load_manifest
from omnissiah.core.manifest_checks import ownership_problems, shared_glob_problems
from omnissiah.local.config import TrackerKind, load_config

ROOT = Path(__file__).resolve().parents[1]
DOGFOOD = ROOT / "dogfood" / "omni"
REPO = "WebbPulse/Omnissiah"
ULID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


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


def test_dogfood_manifest_maps_omni_projects_at_propose() -> None:
    """Every scope is a Standupless project ULID, starts at propose, and gates on CI."""
    manifest = load_manifest(DOGFOOD / "manifest.yaml")
    assert len(manifest.scopes) >= 1
    ids = [scope.tracker.id for scope in manifest.scopes]
    assert len(ids) == len(set(ids))
    for scope in manifest.scopes:
        assert scope.tracker.kind is TrackerScopeKind.PROJECT
        assert ULID.match(scope.tracker.id), scope.id
        assert scope.autonomy.value == "propose", scope.id
        assert scope.checks == ("all-checks-passed",), scope.id
        assert {rule.repo for rule in scope.repos} == {REPO}, scope.id


def test_dogfood_manifest_gives_every_repo_file_exactly_one_owner() -> None:
    """Every tracked file in this repository has one owning scope, and no glob is shared."""
    manifest = load_manifest(DOGFOOD / "manifest.yaml")
    assert shared_glob_problems(manifest) == []
    assert ownership_problems(manifest, REPO, _repo_files()) == []
