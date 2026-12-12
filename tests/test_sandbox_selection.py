"""Tests for choosing a check sandbox, scrubbing its environment and the user-switch mode."""

from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from omnissiah.verification.sandbox import (
    CHECK_USER,
    NETWORK_BLOCK_PROGRAM,
    SandboxLayout,
    SandboxPolicy,
    UserSwitchSandbox,
    linux_sandboxes,
    scrub_environment,
    select_sandbox,
    share_with_group,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

pytestmark = [pytest.mark.anyio, pytest.mark.unit]

POLICY = SandboxPolicy(Path("/home/omnissiah"))


@dataclass
class ScriptedSandbox:
    """A sandbox whose probe answers as scripted, and that counts its probes.

    Attributes:
        name: The mechanism's name.
        reason: Why it is unavailable, or None if it works.
        probes: How many times it was probed.
    """

    name: str
    reason: str | None
    probes: int = 0

    async def unavailable(self) -> str | None:
        """Answer the probe.

        Returns:
            The scripted reason.
        """
        self.probes += 1
        return self.reason

    def environment(self) -> dict[str, str]:
        """Set nothing.

        Returns:
            An empty mapping.
        """
        return {}

    def prepare(self, worktree: Path, layout: SandboxLayout) -> None:
        """Leave the paths alone.

        Args:
            worktree: Unused.
            layout: Unused.
        """
        del worktree, layout

    def reap_command(self) -> tuple[str, ...]:
        """Reap nothing.

        Returns:
            An empty tuple.
        """
        return ()

    def wrap(
        self, command: Sequence[str], *, worktree: Path, directory: Path, layout: SandboxLayout
    ) -> tuple[str, ...]:
        """Return the command unchanged.

        Args:
            command: The command.
            worktree: Unused.
            directory: Unused.
            layout: Unused.

        Returns:
            The command.
        """
        del worktree, directory, layout
        return tuple(command)


async def test_select_prefers_the_first_working_sandbox() -> None:
    """Where bubblewrap confines, it is chosen and the fallback is never probed."""
    bwrap, fallback = ScriptedSandbox("bubblewrap", None), ScriptedSandbox("user-switch", None)

    chosen = await select_sandbox((bwrap, fallback))

    assert chosen is bwrap
    assert fallback.probes == 0


async def test_select_falls_back_when_bubblewrap_cannot_confine() -> None:
    """Without user namespaces, as on Fargate, the user-switch sandbox is chosen."""
    bwrap = ScriptedSandbox("bubblewrap", "No permissions to create a new namespace")
    fallback = ScriptedSandbox("user-switch", None)

    chosen = await select_sandbox((bwrap, fallback))

    assert chosen is fallback


async def test_select_refuses_with_every_reason_when_nothing_works() -> None:
    """With no working candidate, the chosen sandbox refuses and names each failure."""
    chosen = await select_sandbox(
        (ScriptedSandbox("bubblewrap", "no namespaces"), ScriptedSandbox("user-switch", "no sudo"))
    )

    assert chosen.name == "none"
    assert await chosen.unavailable() == "bubblewrap: no namespaces; user-switch: no sudo"


async def test_select_refuses_without_candidates() -> None:
    """An empty candidate list closes the gate rather than running checks unconfined."""
    chosen = await select_sandbox(())

    assert await chosen.unavailable() == "no check sandbox candidates"


def test_linux_tries_bubblewrap_before_the_user_switch() -> None:
    """Linux hosts try the stronger sandbox first."""
    assert [sandbox.name for sandbox in linux_sandboxes(POLICY)] == ["bubblewrap", "user-switch"]


def test_scrub_drops_the_container_credential_variables() -> None:
    """The credentials endpoint token and URIs, and every AWS or ECS variable, are dropped."""
    environment = {
        "AWS_CONTAINER_AUTHORIZATION_TOKEN": "token",
        "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE": "/token",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/credentials/x",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://169.254.170.2/x",
        "AWS_ACCESS_KEY_ID": "key",
        "ECS_CONTAINER_METADATA_URI_V4": "http://169.254.170.2/v4/x",
        "PATH": "/usr/bin",
        "HOME": "/scratch/home",
    }

    assert scrub_environment(environment) == {"PATH": "/usr/bin", "HOME": "/scratch/home"}


def test_user_switch_runs_the_check_as_the_check_user_without_network() -> None:
    """The check runs through sudo as the dedicated user, under the network block."""
    layout = SandboxLayout(Path("/l"), Path("/l/home"), Path("/l/tmp"), Path("/l/cache"))
    sandbox = UserSwitchSandbox(POLICY)

    argv = sandbox.wrap(
        ("/usr/bin/true",), worktree=Path("/w"), directory=Path("/w"), layout=layout
    )

    assert argv == (
        "sudo",
        "--non-interactive",
        "--preserve-env",
        "--user",
        CHECK_USER,
        "--",
        sys.executable,
        "-I",
        str(NETWORK_BLOCK_PROGRAM),
        "/usr/bin/true",
    )


def test_user_switch_reaps_as_the_check_user() -> None:
    """Leftover check processes are killed by a check-user process under the network block."""
    reap = UserSwitchSandbox(POLICY, user="checker", executable="/usr/bin/sudo").reap_command()

    assert reap[:5] == ("/usr/bin/sudo", "--non-interactive", "--user", "checker", "--")
    assert reap[5:8] == (sys.executable, "-I", str(NETWORK_BLOCK_PROGRAM))
    assert reap[8] == sys.executable
    assert "os.kill(-1, signal.SIGKILL)" in reap[-1]


def test_the_network_block_ships_beside_the_sandbox() -> None:
    """The program the user-switch sandbox runs checks through is part of the package."""
    assert NETWORK_BLOCK_PROGRAM.is_file()


def test_user_switch_lets_git_read_a_worktree_another_user_owns() -> None:
    """Git in the check trusts the operator's worktree, and the toolchain stays reachable."""
    policy = SandboxPolicy(Path("/home/omnissiah"), toolchain_env={"UV_PYTHON_INSTALL_DIR": "/py"})

    environment = UserSwitchSandbox(policy).environment()

    assert environment["GIT_CONFIG_KEY_0"] == "safe.directory"
    assert environment["GIT_CONFIG_VALUE_0"] == "*"
    assert environment["UV_PYTHON_INSTALL_DIR"] == "/py"


async def test_user_switch_is_unavailable_without_sudo() -> None:
    """A missing sudo fails closed."""
    sandbox = UserSwitchSandbox(POLICY, executable="omnissiah-no-such-sudo")

    assert await sandbox.unavailable() == "omnissiah-no-such-sudo not found"


def _mode(path: Path) -> int:
    """Read a path's permission bits.

    Args:
        path: The path.

    Returns:
        The bits, without the file type.
    """
    return stat.S_IMODE(path.lstat().st_mode)


def test_share_opens_the_tree_to_the_group_but_keeps_git_read_only(tmp_path: Path) -> None:
    """Files and directories become group-writable, git state only group-readable."""
    tool = tmp_path / "src" / "tool.sh"
    tool.parent.mkdir(mode=0o700)
    tool.write_text("")
    tool.chmod(0o700)
    head = tmp_path / ".git" / "HEAD"
    head.parent.mkdir(mode=0o700)
    head.write_text("")
    head.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(head)
    tmp_path.chmod(0o700)

    share_with_group(tmp_path, (tmp_path / ".git",))

    assert _mode(tmp_path) & 0o070 == 0o070
    assert _mode(tool.parent) & 0o070 == 0o070
    assert _mode(tool) & 0o070 == 0o070
    assert _mode(head.parent) & 0o070 == 0o050
    assert _mode(head) & 0o070 == 0o040


def test_share_sets_setgid_where_the_group_is_ours(tmp_path: Path) -> None:
    """Shared directories keep what the check creates in the operator's group."""
    if tmp_path.stat().st_gid not in os.getgroups():
        pytest.skip("the temporary directory's group is not one of ours")

    share_with_group(tmp_path, ())

    assert _mode(tmp_path) & stat.S_ISGID
