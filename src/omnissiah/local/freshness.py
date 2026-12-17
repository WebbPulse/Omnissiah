"""Tell the operator when the running Omnissiah is older than its repository's main line.

A long-running `omnissiah up` keeps the code it started with, so fixes merged since then
do not apply until it is restarted. When the package runs from a git checkout, such as an
editable install, its HEAD is compared with the checkout's `origin/<default>` as last
fetched, and startup warns when HEAD lacks commits that branch has. Nothing is fetched,
and an install that is not a checkout, or a checkout git cannot answer for, is skipped
quietly.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess  # nosec B404
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = logging.getLogger(__name__)

PACKAGE_DIR: Final = Path(__file__).resolve().parent.parent
GIT_TIMEOUT_SECONDS: Final = 5.0

_HARDENING: Final = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")


@dataclass(frozen=True, slots=True)
class StaleInstall:
    """A checkout the running package was loaded from, behind its default branch.

    Attributes:
        checkout: The checkout's root.
        head: The checkout's HEAD commit.
        default: The remote default branch, such as `origin/main`.
        behind: How many commits `default` has that HEAD lacks.
    """

    checkout: Path
    head: str
    default: str
    behind: int


def checkout_root(package_dir: Path) -> Path | None:
    """Find the git checkout a package directory was loaded from, if any.

    Args:
        package_dir: The `omnissiah` package's directory.

    Returns:
        The checkout's root when the package sits at `<root>/src/omnissiah` and the root
        has a `.git`, otherwise None.
    """
    if package_dir.name != "omnissiah" or package_dir.parent.name != "src":
        return None
    root = package_dir.parent.parent
    return root if (root / ".git").exists() else None


def stale_install(package_dir: Path = PACKAGE_DIR) -> StaleInstall | None:
    """Compare the running package's checkout with its remote default branch.

    Args:
        package_dir: The `omnissiah` package's directory.

    Returns:
        How far behind the checkout's HEAD is, or None when it is not behind or that
        cannot be determined.
    """
    root = checkout_root(package_dir)
    git = shutil.which("git")
    if root is None or git is None:
        return None
    default = _git(git, root, ("symbolic-ref", "--short", "refs/remotes/origin/HEAD"))
    head = _git(git, root, ("rev-parse", "--verify", "HEAD"))
    if not default or not head:
        return None
    count = _git(git, root, ("rev-list", "--count", f"HEAD..{default}"))
    if count is None or not count.isdigit() or int(count) == 0:
        return None
    return StaleInstall(checkout=root, head=head, default=default, behind=int(count))


def warn_if_stale(package_dir: Path = PACKAGE_DIR) -> StaleInstall | None:
    """Log a warning when the running package's checkout is behind its default branch.

    Args:
        package_dir: The `omnissiah` package's directory.

    Returns:
        What was warned about, or None when nothing was.
    """
    stale = stale_install(package_dir)
    if stale is not None:
        logger.warning(
            "the running omnissiah is %d commit(s) behind %s (checkout %s at %s); "
            "update the checkout and restart `omnissiah up` to run current code",
            stale.behind,
            stale.default,
            stale.checkout,
            stale.head[:12],
        )
    return stale


def _git(git: str, root: Path, args: Sequence[str]) -> str | None:
    """Run a local, read-only git command in a checkout.

    Args:
        git: The git executable.
        root: The checkout.
        args: The git arguments.

    Returns:
        Its trimmed standard output, or None if it failed or timed out.
    """
    try:
        completed = subprocess.run(  # noqa: S603  # nosec B603
            [git, *_HARDENING, "-C", str(root), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()
