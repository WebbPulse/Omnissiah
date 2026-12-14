"""Tests for the startup warning that the running Omnissiah is behind its main line."""

import logging
import shutil
import subprocess  # nosec B404
from pathlib import Path

import pytest

from omnissiah.local.freshness import checkout_root, stale_install, warn_if_stale

pytestmark = pytest.mark.component

GIT = shutil.which("git") or "git"


def _git(cwd: Path, *args: str) -> str:
    """Run git as a test-only identity.

    Args:
        cwd: The directory to run in.
        *args: The git arguments.

    Returns:
        Standard output, trimmed.
    """
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    result = subprocess.run(  # noqa: S603
        [GIT, *identity, "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _commit(repo: Path, name: str) -> str:
    """Commit a new file.

    Args:
        repo: The repository.
        name: The file to add.

    Returns:
        The new commit.
    """
    (repo / name).write_text(f"{name}\n")
    _git(repo, "add", name)
    _git(repo, "commit", "--quiet", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


def _checkout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Make a bare origin, a checkout of it holding `src/omnissiah`, and a second clone.

    Args:
        tmp_path: The test's temporary directory.

    Returns:
        The checkout, its package directory, and the clone that lands new commits.
    """
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--quiet", "--bare", "--initial-branch=main")
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "--quiet", "--initial-branch=main")
    package = seed / "src" / "omnissiah"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    _git(seed, "add", "src")
    _git(seed, "commit", "--quiet", "-m", "seed")
    _git(seed, "push", "--quiet", str(origin), "main")
    checkout = tmp_path / "checkout"
    _git(tmp_path, "clone", "--quiet", str(origin), str(checkout))
    lander = tmp_path / "lander"
    _git(tmp_path, "clone", "--quiet", str(origin), str(lander))
    return checkout, checkout / "src" / "omnissiah", lander


def test_checkout_root_needs_a_src_layout_with_git(tmp_path: Path) -> None:
    """Only `<root>/src/omnissiah` under a git root counts as a checkout."""
    package = tmp_path / "src" / "omnissiah"
    package.mkdir(parents=True)
    assert checkout_root(package) is None
    (tmp_path / ".git").mkdir()
    assert checkout_root(package) == tmp_path
    assert checkout_root(tmp_path / "site-packages" / "omnissiah") is None


def test_an_up_to_date_checkout_is_not_stale(tmp_path: Path) -> None:
    """A checkout at its remote default branch's head warns about nothing."""
    _, package, _ = _checkout(tmp_path)
    assert stale_install(package) is None


def test_a_checkout_behind_its_default_branch_is_stale(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Commits on `origin/main` that HEAD lacks are counted and warned about."""
    checkout, package, lander = _checkout(tmp_path)
    _commit(lander, "one.txt")
    _commit(lander, "two.txt")
    _git(lander, "push", "--quiet", "origin", "main")
    _git(checkout, "fetch", "--quiet", "origin")
    with caplog.at_level(logging.WARNING, logger="omnissiah.local.freshness"):
        stale = warn_if_stale(package)
    assert stale is not None
    assert (stale.checkout, stale.default, stale.behind) == (checkout, "origin/main", 2)
    assert stale.head == _git(checkout, "rev-parse", "HEAD")
    assert "2 commit(s) behind origin/main" in caplog.text


def test_a_checkout_ahead_of_its_default_branch_is_not_stale(tmp_path: Path) -> None:
    """Local commits beyond `origin/main` are not a reason to warn."""
    checkout, package, _ = _checkout(tmp_path)
    _commit(checkout, "local.txt")
    assert stale_install(package) is None


def test_an_install_outside_a_checkout_is_skipped_quietly(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A package that is not in a git checkout logs nothing."""
    package = tmp_path / "site-packages" / "omnissiah"
    package.mkdir(parents=True)
    with caplog.at_level(logging.WARNING):
        assert warn_if_stale(package) is None
    assert not caplog.records


def test_a_checkout_without_a_remote_default_is_skipped(tmp_path: Path) -> None:
    """A checkout whose remote default branch is unknown cannot be compared."""
    checkout, package, _ = _checkout(tmp_path)
    _git(checkout, "remote", "set-head", "origin", "--delete")
    assert stale_install(package) is None
