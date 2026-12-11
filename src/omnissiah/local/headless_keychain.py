"""Keychain readers for an unattended service: they fail fast instead of prompting.

An interactive `omnissiah up` reads secrets through `SystemKeychain`, where a macOS
keychain access prompt can wait for a click forever (OMNI-288). Under a service manager
nobody is there to click, so `omnissiah up --unattended` reads through `headless_keychain`:

- On macOS, `SecurityCliKeychain` runs `/usr/bin/security find-generic-password -w` with
  a deadline. An item created with `security add-generic-password` already trusts
  `/usr/bin/security`, so the read never depends on which Python interpreter asks. A
  locked keychain, a denied grant or a read that outlives the deadline (a prompt is
  waiting) raises `SecretReadError`, which names the item and how to grant it.
- Elsewhere, or when `PYTHON_KEYRING_BACKEND` names a backend, `DeadlineKeychain` wraps
  `SystemKeychain` and raises `SecretReadError` when a read outlives its deadline.

No reader prints, logs or puts a secret in an error.
"""

from __future__ import annotations

import os
import platform
import queue
import shlex
import subprocess  # nosec B404
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnissiah.local.config import (
    KEYRING_BACKEND_VAR,
    MACOS_SYSTEM,
    ConfigError,
    Keychain,
    SystemKeychain,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

SECURITY_BINARY = "/usr/bin/security"
DEFAULT_READ_DEADLINE = 10.0
ITEM_NOT_FOUND = 44
INTERACTION_NOT_ALLOWED = 36
AUTH_FAILED = 51
USER_CANCELED = 128


class SecretReadError(ConfigError):
    """A secret could not be read without an interactive prompt, described in one line."""

    def __init__(self, problem: str) -> None:
        """Create the error from its one-line description.

        Args:
            problem: What failed and how to fix it. Never contains the secret.
        """
        super().__init__([problem])


@dataclass(frozen=True, slots=True)
class CommandResult:
    """What a finished command reported.

    Attributes:
        returncode: The exit status.
        stdout: Its standard output.
        stderr: Its standard error.
    """

    returncode: int
    stdout: str
    stderr: str


class CommandTimeoutError(Exception):
    """The command outlived its deadline and was killed."""


type CommandRunner = Callable[[Sequence[str], float], CommandResult]


def run_command(argv: Sequence[str], timeout: float) -> CommandResult:
    """Run a command with no stdin, capturing its output, and kill it at a deadline.

    Args:
        argv: The program and its arguments.
        timeout: The deadline in seconds.

    Returns:
        What the command reported.

    Raises:
        CommandTimeoutError: If it outlived the deadline.
    """
    try:
        completed = subprocess.run(  # noqa: S603  # nosec B603
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise CommandTimeoutError from None
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


def grant_hint(service: str, account: str) -> str:
    """Describe how to store an item so `/usr/bin/security` reads it without a prompt.

    Args:
        service: The keychain service.
        account: The keychain account.

    Returns:
        The instruction, without any secret.
    """
    return (
        f"store it so {SECURITY_BINARY} may read it without a prompt: "
        f"`security add-generic-password -U -s {shlex.quote(service)} -a {shlex.quote(account)} "
        f"-T {SECURITY_BINARY} -w`, "
        "or supply it through its environment variable instead"
    )


class SecurityCliKeychain:
    """Reads macOS keychain items through `/usr/bin/security`, never waiting on a prompt."""

    def __init__(
        self, runner: CommandRunner = run_command, deadline: float = DEFAULT_READ_DEADLINE
    ) -> None:
        """Create the reader.

        Args:
            runner: Runs `security` with a deadline. Tests pass a scripted one.
            deadline: How long a read may take, in seconds, before it counts as waiting
                on a prompt.
        """
        self._runner = runner
        self._deadline = deadline

    def get_password(self, service: str, username: str) -> str | None:
        """Look up a stored secret without any interactive prompt.

        Args:
            service: The keychain service name.
            username: The account name within the service.

        Returns:
            The stored value, or None if there is no such item.

        Raises:
            SecretReadError: If reading it needs a prompt, the keychain is locked, access
                is denied or `security` fails.
        """
        item = f"{service}/{username}"
        argv = [SECURITY_BINARY, "find-generic-password", "-s", service, "-a", username, "-w"]
        try:
            result = self._runner(argv, self._deadline)
        except CommandTimeoutError:
            msg = (
                f"keychain: reading {item} did not finish within {self._deadline:g}s, so it is "
                f"waiting on an access prompt nobody can answer; {grant_hint(service, username)}"
            )
            raise SecretReadError(msg) from None
        except OSError as error:
            msg = f"keychain: cannot run {SECURITY_BINARY} to read {item} ({error.strerror})"
            raise SecretReadError(msg) from None
        if result.returncode == 0:
            return result.stdout.rstrip("\n")
        if result.returncode == ITEM_NOT_FOUND:
            return None
        raise SecretReadError(_failure(item, service, username, result.returncode))


def _failure(item: str, service: str, username: str, returncode: int) -> str:
    """Describe a failed `security` read and how to fix it.

    Args:
        item: The item, as `service/account`.
        service: The keychain service.
        username: The keychain account.
        returncode: The exit status of `security`.

    Returns:
        The one-line problem.
    """
    if returncode == INTERACTION_NOT_ALLOWED:
        return (
            f"keychain: reading {item} needs the login keychain unlocked, which a service "
            "cannot do; run the service in a logged-in session (automatic login after a "
            "reboot) or supply the secret through its environment variable"
        )
    if returncode in {AUTH_FAILED, USER_CANCELED}:
        return f"keychain: access to {item} was denied; {grant_hint(service, username)}"
    return f"keychain: {SECURITY_BINARY} failed reading {item} (exit {returncode})"


type _Outcome = tuple[str | None, BaseException | None]


class DeadlineKeychain:
    """Wraps a keychain so a read that outlives its deadline fails instead of blocking.

    A read past its deadline is left running on a daemon thread, which cannot keep the
    process alive at exit.
    """

    def __init__(self, inner: Keychain, deadline: float = DEFAULT_READ_DEADLINE) -> None:
        """Create the wrapper.

        Args:
            inner: The keychain to read.
            deadline: How long a read may take, in seconds.
        """
        self._inner = inner
        self._deadline = deadline

    def get_password(self, service: str, username: str) -> str | None:
        """Look up a stored secret, failing if the read does not finish in time.

        Args:
            service: The keychain service name.
            username: The account name within the service.

        Returns:
            The stored value, or None if there is none.

        Raises:
            SecretReadError: If the read outlived its deadline.
            BaseException: Whatever the inner read raised.
        """
        outcomes: queue.Queue[_Outcome] = queue.Queue(maxsize=1)

        def read() -> None:
            """Read through the inner keychain and hand back its value or error."""
            try:
                outcomes.put((self._inner.get_password(service, username), None))
            except BaseException as error:  # noqa: BLE001
                outcomes.put((None, error))

        threading.Thread(target=read, name="keychain-read", daemon=True).start()
        try:
            value, error = outcomes.get(timeout=self._deadline)
        except queue.Empty:
            msg = (
                f"keychain: reading {service}/{username} did not finish within "
                f"{self._deadline:g}s, so it is waiting on an unlock or access prompt nobody "
                "can answer; unlock the keyring for the service's session or supply the "
                "secret through its environment variable"
            )
            raise SecretReadError(msg) from None
        if error is not None:
            raise error
        return value


def headless_keychain(
    environ: Mapping[str, str] | None = None,
    system: str | None = None,
    deadline: float = DEFAULT_READ_DEADLINE,
) -> Keychain:
    """Choose the keychain reader an unattended service uses.

    Args:
        environ: The process environment, or None for this process's.
        system: The operating system's name as `platform.system` gives it, or None for
            this machine's.
        deadline: How long a read may take, in seconds.

    Returns:
        `SecurityCliKeychain` on macOS unless `PYTHON_KEYRING_BACKEND` names a backend;
        otherwise `SystemKeychain` behind a `DeadlineKeychain`.
    """
    env = os.environ if environ is None else environ
    name = platform.system() if system is None else system
    if name == MACOS_SYSTEM and not env.get(KEYRING_BACKEND_VAR, "").strip():
        return SecurityCliKeychain(deadline=deadline)
    return DeadlineKeychain(SystemKeychain(env, name), deadline)
