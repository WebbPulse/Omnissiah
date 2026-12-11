"""Run a command that cannot open an Internet socket: the user-switch sandbox's network block.

Fargate grants a task neither user namespaces nor NET_ADMIN, so a verification check
cannot get its own network namespace or a firewall rule for its user. Any process may
still confine itself with seccomp. This program sets no_new_privs and installs a filter
that fails every `socket` call outside the Unix and netlink families, and every
`io_uring_setup`, with EACCES, and kills any system call made through a foreign ABI. It
then proves an Internet socket is refused and replaces itself with the command. Every
process the command starts inherits the filter and none can remove it, so the check
cannot open a connection to any host, nor resolve a name.

It imports only the standard library, so the sandbox runs it by path with `python -I`, as
the check user, ahead of the check's own program. Run it as
`python -I no_network.py PROGRAM [ARGUMENT ...]`, the program an absolute path.
"""

from __future__ import annotations

import ctypes
import errno
import os
import platform
import socket
import struct
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, NoReturn

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    type Prctl = Callable[[int, int, int, int, int], int]

PR_SET_NO_NEW_PRIVS: Final = 38
PR_SET_SECCOMP: Final = 22
SECCOMP_MODE_FILTER: Final = 2
SECCOMP_RET_KILL_PROCESS: Final = 0x80000000
SECCOMP_RET_ERRNO: Final = 0x00050000
SECCOMP_RET_ALLOW: Final = 0x7FFF0000
BPF_LD_W_ABS: Final = 0x20
BPF_JEQ_K: Final = 0x15
BPF_JGE_K: Final = 0x35
BPF_RET_K: Final = 0x06
SYSCALL_OFFSET: Final = 0
ARCH_OFFSET: Final = 4
FAMILY_OFFSET: Final = 16
X32_SYSCALL_BIT: Final = 0x40000000
AF_UNIX: Final = 1
AF_NETLINK: Final = 16
REFUSED_FAMILIES: Final = (socket.AF_INET, socket.AF_INET6)
INSTRUCTION: Final = struct.Struct("=HBBI")
USAGE: Final = "usage: python -I no_network.py PROGRAM [ARGUMENT ...]"


@dataclass(frozen=True, slots=True)
class Architecture:
    """What the filter needs to know about one CPU architecture.

    Attributes:
        audit: The AUDIT_ARCH value the kernel reports for the native system call ABI.
        socket: The `socket` system call number.
        io_uring_setup: The `io_uring_setup` system call number; io_uring can open
            sockets without calling `socket`.
    """

    audit: int
    socket: int
    io_uring_setup: int


ARCHITECTURES: Final = {
    "aarch64": Architecture(audit=0xC00000B7, socket=198, io_uring_setup=425),
    "x86_64": Architecture(audit=0xC000003E, socket=41, io_uring_setup=425),
}


class ConfinementError(RuntimeError):
    """The network block could not be put in place, so the command must not run."""


class _FilterProgram(ctypes.Structure):
    """The kernel's `struct sock_fprog`: a seccomp filter's length and instructions."""

    _fields_ = (("length", ctypes.c_ushort), ("instructions", ctypes.c_void_p))


def filter_program(architecture: Architecture) -> bytes:
    """Build the seccomp filter, as the kernel's packed `struct sock_filter` array.

    Args:
        architecture: The architecture the filter runs on.

    Returns:
        The instructions: kill a foreign or x32 ABI call, refuse `io_uring_setup` and any
        `socket` outside the Unix and netlink families, and allow the rest.
    """
    refuse = SECCOMP_RET_ERRNO | errno.EACCES
    instructions = (
        (BPF_LD_W_ABS, 0, 0, ARCH_OFFSET),
        (BPF_JEQ_K, 0, 9, architecture.audit),
        (BPF_LD_W_ABS, 0, 0, SYSCALL_OFFSET),
        (BPF_JGE_K, 7, 0, X32_SYSCALL_BIT),
        (BPF_JEQ_K, 5, 0, architecture.io_uring_setup),
        (BPF_JEQ_K, 0, 3, architecture.socket),
        (BPF_LD_W_ABS, 0, 0, FAMILY_OFFSET),
        (BPF_JEQ_K, 1, 0, AF_UNIX),
        (BPF_JEQ_K, 0, 1, AF_NETLINK),
        (BPF_RET_K, 0, 0, SECCOMP_RET_ALLOW),
        (BPF_RET_K, 0, 0, refuse),
        (BPF_RET_K, 0, 0, SECCOMP_RET_KILL_PROCESS),
    )
    return b"".join(INSTRUCTION.pack(*instruction) for instruction in instructions)


def libc_prctl() -> Prctl:
    """Bind the C library's `prctl`, with every argument passed as a full machine word.

    Returns:
        The function; it returns -1 and sets `errno` on failure.
    """
    function = ctypes.CDLL(None, use_errno=True).prctl
    function.argtypes = (
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    )
    function.restype = ctypes.c_int
    return function


def confine(machine: str, prctl: Prctl) -> None:
    """Install the filter on this process, then prove an Internet socket is refused.

    Args:
        machine: The CPU architecture, as `platform.machine()` reports it.
        prctl: The `prctl` system call.

    Raises:
        ConfinementError: The architecture is unknown, the kernel refused the filter, or
            an Internet socket still opens with it in place.
    """
    architecture = ARCHITECTURES.get(machine)
    if architecture is None:
        message = f"no seccomp filter for the {machine or 'unknown'} architecture"
        raise ConfinementError(message)
    program = filter_program(architecture)
    instructions = ctypes.create_string_buffer(program, len(program))
    fprog = _FilterProgram(len(program) // INSTRUCTION.size, ctypes.addressof(instructions))
    if prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        message = f"cannot set no_new_privs: {os.strerror(ctypes.get_errno())}"
        raise ConfinementError(message)
    if prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, ctypes.addressof(fprog), 0, 0) != 0:
        message = f"cannot install the seccomp filter: {os.strerror(ctypes.get_errno())}"
        raise ConfinementError(message)
    for family in REFUSED_FAMILIES:
        try:
            probe = socket.socket(family, socket.SOCK_STREAM)
        except PermissionError:
            continue
        probe.close()
        message = f"{family.name} sockets still open with the filter in place"
        raise ConfinementError(message)


def run(command: Sequence[str], machine: str, prctl: Prctl) -> NoReturn:
    """Confine this process, then replace it with the command.

    Args:
        command: The program, as an absolute path, and its arguments.
        machine: The CPU architecture, as `platform.machine()` reports it.
        prctl: The `prctl` system call.

    Raises:
        SystemExit: No command was given, the block failed, or the program cannot run;
            the command never runs unconfined.
    """
    if not command:
        raise SystemExit(USAGE)
    try:
        confine(machine, prctl)
    except ConfinementError as error:
        message = f"network block failed: {error}"
        raise SystemExit(message) from error
    try:
        os.execv(command[0], list(command))  # noqa: S606  # nosec B606
    except OSError as error:
        message = f"cannot run {command[0]}: {error.strerror}"
        raise SystemExit(message) from error


if __name__ == "__main__":
    run(sys.argv[1:], platform.machine(), libc_prctl())
