"""Tests for `omnissiah validate`, run through Typer as a repository's CI would."""

from pathlib import Path
from typing import Final

import pytest
from typer.testing import CliRunner

from omnissiah.cli import app

pytestmark = pytest.mark.component

MANIFEST: Final = """\
version: 1
scopes:
  - id: core
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["src/**", "pyproject.toml"]
    checks: [pytest]
    model: claude-opus-5-5
  - id: infra
    tracker: {kind: initiative, id: PLATFORM}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["terraform/**"]
    checks: []
    model: claude-opus-5-5
"""
SHARED: Final = MANIFEST.replace('["terraform/**"]', '["terraform/**", "src/**"]')
FILES: Final = "src/omnissiah/__init__.py\npyproject.toml\nterraform/versions.tf\n"


def _manifest(tmp_path: Path, text: str = MANIFEST) -> Path:
    """Write a manifest file.

    Args:
        tmp_path: The directory to write into.
        text: The manifest YAML.

    Returns:
        The manifest path.
    """
    path = tmp_path / "manifest.yaml"
    path.write_text(text)
    return path


def test_a_valid_manifest_passes(tmp_path: Path) -> None:
    """A well-formed manifest with no shared globs exits 0 and says so."""
    path = _manifest(tmp_path)
    result = CliRunner().invoke(app, ["validate", str(path)])
    assert result.exit_code == 0, result.output
    assert result.output == f"manifest ok: {path} (2 scopes)\n"


def test_schema_problems_fail_with_every_problem(tmp_path: Path) -> None:
    """Schema violations are each printed, prefixed with the file."""
    path = _manifest(tmp_path, MANIFEST.replace("id: core", "id: Core!").replace("OMNI", ""))
    result = CliRunner().invoke(app, ["validate", str(path)])
    assert result.exit_code == 1
    errors = [line for line in result.stderr.splitlines() if line.startswith("error: ")]
    assert len(errors) == 2
    assert all(f"{path}: scopes[0]" in line for line in errors)


def test_a_missing_manifest_fails(tmp_path: Path) -> None:
    """A path that does not exist is a problem, not a crash."""
    result = CliRunner().invoke(app, ["validate", str(tmp_path / "nope.yaml")])
    assert result.exit_code == 1
    assert "does not exist" in result.stderr


def test_a_glob_two_scopes_claim_fails_unless_allowed(tmp_path: Path) -> None:
    """Two scopes claiming the same glob is rejected; `--allow-co-owned` accepts it."""
    path = _manifest(tmp_path, SHARED)
    rejected = CliRunner().invoke(app, ["validate", str(path)])
    assert rejected.exit_code == 1
    assert "'src/**' is claimed by several scopes: core, infra" in rejected.stderr
    allowed = CliRunner().invoke(app, ["validate", str(path), "--allow-co-owned"])
    assert allowed.exit_code == 0, allowed.output


def test_every_listed_file_needs_an_owner(tmp_path: Path) -> None:
    """Files read from a list, or from standard input, must each have an owner."""
    path = _manifest(tmp_path)
    listing = tmp_path / "files.txt"
    listing.write_text(FILES)
    args = ["validate", str(path), "--repo", "WebbPulse/Omnissiah"]
    owned = CliRunner().invoke(app, [*args, "--files", str(listing)])
    assert owned.exit_code == 0, owned.output
    unowned = CliRunner().invoke(app, [*args, "--files", "-"], input=FILES + "README.md\n")
    assert unowned.exit_code == 1
    assert unowned.stderr == "error: WebbPulse/Omnissiah: README.md has no owner\n"


def test_an_unreadable_file_list_fails(tmp_path: Path) -> None:
    """A file list that cannot be read is a problem, not a crash."""
    path = _manifest(tmp_path)
    args = ["validate", str(path), "--repo", "WebbPulse/Omnissiah", "--files"]
    result = CliRunner().invoke(app, [*args, str(tmp_path / "missing.txt")])
    assert result.exit_code == 1
    assert "cannot read file list" in result.stderr


@pytest.mark.parametrize("flag", ["--repo", "--files"])
def test_repo_and_files_go_together(tmp_path: Path, flag: str) -> None:
    """Either ownership flag alone is a usage error."""
    result = CliRunner().invoke(app, ["validate", str(_manifest(tmp_path)), flag, "x"])
    assert result.exit_code == 2
    assert "--repo and --files go together" in result.stderr


def test_tracker_ids_are_checked_when_given(tmp_path: Path) -> None:
    """Scopes must report to a listed project or initiative of their kind."""
    path = _manifest(tmp_path)
    known = ["--project", "OMNI", "--initiative", "PLATFORM"]
    assert CliRunner().invoke(app, ["validate", str(path), *known]).exit_code == 0
    result = CliRunner().invoke(app, ["validate", str(path), "--project", "WEB"])
    assert result.exit_code == 1
    assert result.stderr == "error: core: tracker project 'OMNI' is not a known project\n"
