"""Static rules on the turn-runtime `Dockerfile` that the image build cannot express.

The build proves `bwrap` runs, and the CI `image` job proves it confines a check. These
tests hold the line that the final stage installs bubblewrap at a pinned Debian version
and verifies the binary as it builds.
"""

import re
from pathlib import Path
from typing import Final

DOCKERFILE: Final = Path(__file__).parents[1] / "Dockerfile"
FROM: Final = re.compile(r"^FROM\s", re.MULTILINE)
PINNED_VERSION: Final = re.compile(r"^ARG BUBBLEWRAP_VERSION=(?P<version>\S+)$", re.MULTILINE)
DEBIAN_VERSION: Final = re.compile(r"\d+(?:\.\d+)*-\S+")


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
