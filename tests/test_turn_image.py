"""Static rules on the turn-runtime `Dockerfile` that the image build cannot express.

The build proves `bwrap` runs, and the CI `image` job proves it confines a check where
namespaces are allowed, and that the user-switch fallback confines one where they are not.
These tests hold the line that the final stage installs bubblewrap and sudo at pinned
Debian versions, hides the operator's HOME, and lets the operator switch only to the
check user.
"""

import re
from pathlib import Path
from typing import Final

DOCKERFILE: Final = Path(__file__).parents[1] / "Dockerfile"
FROM: Final = re.compile(r"^FROM\s", re.MULTILINE)
PINNED_VERSION: Final = re.compile(r"^ARG BUBBLEWRAP_VERSION=(?P<version>\S+)$", re.MULTILINE)
PINNED_SUDO: Final = re.compile(r"^ARG SUDO_VERSION=(?P<version>\S+)$", re.MULTILINE)
SUDOERS_RULE: Final = "'omnissiah ALL=(omnissiah-check) NOPASSWD:SETENV: ALL'"
DEBIAN_VERSION: Final = re.compile(r"\d+(?:\.\d+)*-\S+")
SUDO_DEBIAN_VERSION: Final = re.compile(r"\d+(?:\.\d+)*p\d+-\S+")


def final_stage() -> str:
    """Read the last build stage of the turn-runtime `Dockerfile`.

    Returns:
        The stage's source, from its `FROM` line to the end of the file.
    """
    source = DOCKERFILE.read_text(encoding="utf-8")
    starts = [match.start() for match in FROM.finditer(source)]
    assert starts, "the Dockerfile has no FROM line"
    return source[starts[-1] :]


def test_final_stage_pins_the_bubblewrap_version() -> None:
    """The runtime stage pins bubblewrap to an exact Debian package version."""
    match = PINNED_VERSION.search(final_stage())
    assert match is not None
    assert DEBIAN_VERSION.fullmatch(match["version"])


def test_final_stage_installs_the_pinned_bubblewrap() -> None:
    """The runtime stage installs exactly the pinned package, without recommends."""
    stage = final_stage()
    assert '"bubblewrap=${BUBBLEWRAP_VERSION}"' in stage
    assert "--no-install-recommends" in stage


def test_final_stage_runs_bwrap_while_building() -> None:
    """The build fails if the installed `bwrap` does not run."""
    assert "bwrap --version" in final_stage()


def test_bubblewrap_is_installed_before_dropping_root() -> None:
    """The package installs as root, before the stage switches to the runtime user."""
    stage = final_stage()
    assert stage.index("bwrap --version") < stage.index("USER 10001:10001")


def test_final_stage_installs_the_pinned_sudo() -> None:
    """The runtime stage installs sudo at an exact Debian version, for the fallback sandbox."""
    stage = final_stage()
    match = PINNED_SUDO.search(stage)
    assert match is not None
    assert SUDO_DEBIAN_VERSION.fullmatch(match["version"])
    assert '"sudo=${SUDO_VERSION}"' in stage


def test_final_stage_creates_the_check_user_in_the_operator_group() -> None:
    """The check user has its own UID and shares only the operator's group."""
    stage = final_stage()
    assert "--uid 10002 --gid 10002 --groups omnissiah" in stage
    assert "--shell /usr/sbin/nologin omnissiah-check" in stage
    assert "groupadd --system --gid 10001 omnissiah" in stage


def test_final_stage_hides_the_operator_home() -> None:
    """The operator's HOME, which holds the session files, is private to the operator."""
    assert "chmod 0700 /home/omnissiah" in final_stage()


def test_sudoers_lets_the_operator_become_only_the_check_user() -> None:
    """The one sudoers rule targets the check user, and the build validates the file."""
    stage = final_stage()
    assert SUDOERS_RULE in stage
    assert stage.count("ALL=(") == 1
    assert "chmod 0440 /etc/sudoers.d/omnissiah-check" in stage
    assert "visudo --check --strict" in stage
