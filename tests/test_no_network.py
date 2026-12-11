"""Tests for the seccomp network block the user-switch sandbox runs every check under."""

from __future__ import annotations

import errno
import platform
import socket
import subprocess  # nosec B404
import sys
import textwrap
from typing import Final

import pytest

from omnissiah.verification.no_network import (
    AF_NETLINK,
    AF_UNIX,
    ARCHITECTURES,
    BPF_RET_K,
    INSTRUCTION,
    PR_SET_NO_NEW_PRIVS,
    PR_SET_SECCOMP,
    SECCOMP_RET_ALLOW,
    SECCOMP_RET_ERRNO,
    SECCOMP_RET_KILL_PROCESS,
    USAGE,
    Architecture,
    filter_program,
    run,
)
from omnissiah.verification.sandbox import NETWORK_BLOCK_PROGRAM

pytestmark = pytest.mark.unit

SECCOMP_LINUX: Final = sys.platform == "linux" and platform.machine() in ARCHITECTURES
BLOCKED_PROGRAM: Final = textwrap.dedent(
    """
    import socket, subprocess, sys
    port = int(sys.argv[1])
    problems = []
    targets = ((socket.AF_INET, ("127.0.0.1", port)), (socket.AF_INET6, ("::1", port)))
    for family, address in targets:
        try:
            socket.create_connection(address, timeout=5).close()
        except PermissionError:
            continue
        except OSError as error:
            problems.append(f"{family.name} failed for another reason: {error!r}")
            continue
        problems.append(f"{family.name} connected")
    child = subprocess.run(
        [sys.executable, "-c", "import socket; socket.socket()"], capture_output=True, check=False
    )
    if child.returncode == 0:
        problems.append("a child process opened an Internet socket")
    left, right = socket.socketpair(socket.AF_UNIX)
    left.sendall(b"ok")
    if right.recv(2) != b"ok":
        problems.append("Unix sockets do not work")
    sys.exit("; ".join(problems) or None)
    """
)


class FakePrctl:
    """Records `prctl` calls and answers each with a fixed result.

    Attributes:
        result: What every call returns.
        calls: The option of each call, in order.
    """

    def __init__(self, result: int) -> None:
        """Create the fake.

        Args:
            result: What every call returns.
        """
        self.result = result
        self.calls: list[int] = []

    def __call__(self, option: int, arg2: int, arg3: int, arg4: int, arg5: int) -> int:
        """Record the call.

        Args:
            option: The `prctl` option.
            arg2: Its first argument.
            arg3: Its second argument.
            arg4: Unused.
            arg5: Unused.

        Returns:
            The fixed result.
        """
        del arg2, arg3, arg4, arg5
        self.calls.append(option)
        return self.result


def instructions(architecture: Architecture) -> list[tuple[int, int, int, int]]:
    """Unpack the filter into its instructions.

    Args:
        architecture: The architecture to build it for.

    Returns:
        Each instruction's code, true jump, false jump and constant.
    """
    return list(INSTRUCTION.iter_unpack(filter_program(architecture)))


@pytest.mark.parametrize("machine", sorted(ARCHITECTURES))
def test_filter_compares_the_native_abi_and_the_socket_family(machine: str) -> None:
    """The filter checks the native ABI and names socket, io_uring and the allowed families."""
    architecture = ARCHITECTURES[machine]
    constants = [constant for _, _, _, constant in instructions(architecture)]

    assert architecture.audit in constants
    assert architecture.socket in constants
    assert architecture.io_uring_setup in constants
    assert AF_UNIX in constants
    assert AF_NETLINK in constants


@pytest.mark.parametrize("machine", sorted(ARCHITECTURES))
def test_filter_jumps_stay_inside_the_program(machine: str) -> None:
    """Every jump lands on an instruction, and the program ends in a return."""
    program = instructions(ARCHITECTURES[machine])

    for index, (code, true_jump, false_jump, _) in enumerate(program):
        if code == BPF_RET_K:
            continue
        assert index + 1 + true_jump < len(program)
        assert index + 1 + false_jump < len(program)
    assert program[-1][0] == BPF_RET_K


def test_filter_returns_allow_eacces_and_kill() -> None:
    """The filter's only outcomes are allow, refuse with EACCES, and kill."""
    returns = {
        constant
        for code, _, _, constant in instructions(ARCHITECTURES["x86_64"])
        if code == BPF_RET_K
    }

    assert returns == {
        SECCOMP_RET_ALLOW,
        SECCOMP_RET_ERRNO | errno.EACCES,
        SECCOMP_RET_KILL_PROCESS,
    }


def test_run_without_a_command_prints_usage() -> None:
    """With nothing to run, the program exits with its usage."""
    prctl = FakePrctl(0)

    with pytest.raises(SystemExit, match="usage") as raised:
        run((), "x86_64", prctl)

    assert raised.value.code == USAGE
    assert prctl.calls == []


def test_run_refuses_an_unknown_architecture() -> None:
    """An architecture without a filter never runs the command."""
    with pytest.raises(SystemExit, match="no seccomp filter for the sparc64"):
        run(("/bin/true",), "sparc64", FakePrctl(0))


def test_run_refuses_when_the_kernel_rejects_no_new_privs() -> None:
    """A failed prctl stops before the command runs."""
    prctl = FakePrctl(-1)

    with pytest.raises(SystemExit, match="cannot set no_new_privs"):
        run(("/bin/true",), "x86_64", prctl)

    assert prctl.calls == [PR_SET_NO_NEW_PRIVS]


def test_run_refuses_when_sockets_still_open() -> None:
    """A filter that did not take, here a prctl that does nothing, fails closed."""
    prctl = FakePrctl(0)

    with pytest.raises(SystemExit, match="AF_INET sockets still open"):
        run(("/bin/true",), "x86_64", prctl)

    assert prctl.calls == [PR_SET_NO_NEW_PRIVS, PR_SET_SECCOMP]


@pytest.mark.skipif(not SECCOMP_LINUX, reason="the seccomp filter runs only on Linux")
def test_a_blocked_check_cannot_connect_to_a_listening_host() -> None:
    """Under the block a check and its children cannot open a TCP connection; Unix sockets work."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        result = subprocess.run(  # noqa: S603  # nosec B603
            (
                sys.executable,
                "-I",
                str(NETWORK_BLOCK_PROGRAM),
                sys.executable,
                "-c",
                BLOCKED_PROGRAM,
                str(port),
            ),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not SECCOMP_LINUX, reason="the seccomp filter runs only on Linux")
def test_the_block_reports_a_program_it_cannot_run() -> None:
    """A missing program fails with a message, after the block is in place."""
    result = subprocess.run(  # noqa: S603  # nosec B603
        (sys.executable, "-I", str(NETWORK_BLOCK_PROGRAM), "/nonexistent/check"),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 1
    assert "cannot run /nonexistent/check" in result.stderr


@pytest.mark.skipif(not SECCOMP_LINUX, reason="the seccomp filter runs only on Linux")
def test_the_operator_keeps_its_network() -> None:
    """Running a blocked check leaves the calling process able to open Internet sockets."""
    subprocess.run(  # noqa: S603  # nosec B603
        (sys.executable, "-I", str(NETWORK_BLOCK_PROGRAM), "/bin/true"),
        check=True,
        timeout=60,
    )

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        assert probe.family == socket.AF_INET
