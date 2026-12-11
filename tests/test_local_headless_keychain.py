"""Tests for the unattended keychain readers, which fail fast rather than wait on a prompt."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

import pytest

from omnissiah.local import headless_keychain as headless
from omnissiah.local.config import ConfigError, SystemKeychain
from omnissiah.local.headless_keychain import (
    AUTH_FAILED,
    INTERACTION_NOT_ALLOWED,
    ITEM_NOT_FOUND,
    SECURITY_BINARY,
    CommandResult,
    CommandTimeoutError,
    DeadlineKeychain,
    SecretReadError,
    SecurityCliKeychain,
    headless_keychain,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

STORED = "stored-item-value"


class ScriptedSecurity:
    """Stands in for `/usr/bin/security`, answering one scripted result or timing out."""

    def __init__(self, result: CommandResult | None) -> None:
        """Create the stand-in.

        Args:
            result: What every run returns, or None to time out.
        """
        self.result = result
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, argv: Sequence[str], timeout: float) -> CommandResult:
        """Record the call and answer the script.

        Args:
            argv: The command.
            timeout: The deadline.

        Returns:
            The scripted result.

        Raises:
            CommandTimeoutError: If scripted to time out.
        """
        self.calls.append((list(argv), timeout))
        if self.result is None:
            raise CommandTimeoutError
        return self.result


class BlockingKeychain:
    """A keychain whose reads wait on an event, as one waiting on a prompt does."""

    def __init__(self) -> None:
        """Create it blocked."""
        self.release = threading.Event()

    def get_password(self, service: str, username: str) -> str | None:
        """Wait for release, then answer the secret.

        Args:
            service: The keychain service.
            username: The keychain account.

        Returns:
            The stored value.
        """
        del service, username
        self.release.wait(timeout=10)
        return STORED


class DictKeychain:
    """A keychain backed by a dict, or one that raises."""

    def __init__(self, items: dict[tuple[str, str], str], error: Exception | None = None) -> None:
        """Create it.

        Args:
            items: The stored items.
            error: Raised on every read instead, if set.
        """
        self.items = items
        self.error = error

    def get_password(self, service: str, username: str) -> str | None:
        """Look up an item.

        Args:
            service: The keychain service.
            username: The keychain account.

        Returns:
            The item, or None.

        Raises:
            Exception: The configured error.
        """
        if self.error is not None:
            raise self.error
        return self.items.get((service, username))


def test_security_reads_the_item_with_a_deadline_and_no_prompt() -> None:
    """A found item comes back without its trailing newline, read through `security -w`."""
    security = ScriptedSecurity(CommandResult(0, f"{STORED}\n", ""))
    keychain = SecurityCliKeychain(security, deadline=3)
    assert keychain.get_password("omnissiah", "claude-oauth-token") == STORED
    assert security.calls == [
        (
            [
                SECURITY_BINARY,
                "find-generic-password",
                "-s",
                "omnissiah",
                "-a",
                "claude-oauth-token",
                "-w",
            ],
            3,
        )
    ]


def test_security_treats_a_missing_item_as_none() -> None:
    """Exit 44 means no such item, so the caller falls back to the environment."""
    security = ScriptedSecurity(CommandResult(ITEM_NOT_FOUND, "", "could not be found"))
    assert SecurityCliKeychain(security).get_password("omnissiah", "x") is None


def test_security_timeout_fails_fast_with_the_grant_command() -> None:
    """A read stuck on a prompt fails with the item and how to grant `security` access."""
    keychain = SecurityCliKeychain(ScriptedSecurity(None), deadline=2)
    with pytest.raises(SecretReadError) as raised:
        keychain.get_password("omnissiah", "standupless-agent-token")
    message = str(raised.value)
    assert "omnissiah/standupless-agent-token" in message
    assert "access prompt" in message
    assert (
        "security add-generic-password -U -s omnissiah -a standupless-agent-token "
        f"-T {SECURITY_BINARY} -w"
    ) in message
    assert isinstance(raised.value, ConfigError)


def test_grant_command_quotes_names_for_the_shell() -> None:
    """A service or account with spaces or quotes is shell-quoted in the grant command."""
    keychain = SecurityCliKeychain(ScriptedSecurity(None))
    with pytest.raises(SecretReadError) as raised:
        keychain.get_password("my service", "o'brien")
    assert "-s 'my service' -a 'o'\"'\"'brien'" in str(raised.value)


@pytest.mark.parametrize(
    ("returncode", "expected"),
    [
        (INTERACTION_NOT_ALLOWED, "login keychain unlocked"),
        (AUTH_FAILED, "was denied"),
        (7, "failed reading omnissiah/x (exit 7)"),
    ],
)
def test_security_failures_are_actionable_and_never_carry_output(
    returncode: int, expected: str
) -> None:
    """Each failure names its cause, and nothing `security` printed reaches the error."""
    security = ScriptedSecurity(CommandResult(returncode, STORED, STORED))
    with pytest.raises(SecretReadError) as raised:
        SecurityCliKeychain(security).get_password("omnissiah", "x")
    assert expected in str(raised.value)
    assert STORED not in str(raised.value)


def test_security_missing_binary_is_reported() -> None:
    """A host without `security` gets a one-line error rather than a traceback."""

    def missing(argv: Sequence[str], timeout: float) -> CommandResult:
        """Fail as a missing program does.

        Args:
            argv: The command.
            timeout: The deadline.

        Raises:
            FileNotFoundError: Always.
        """
        del argv, timeout
        raise FileNotFoundError(2, "No such file or directory")

    with pytest.raises(SecretReadError, match="cannot run"):
        SecurityCliKeychain(missing).get_password("omnissiah", "x")


def test_deadline_keychain_fails_fast_on_a_blocked_read() -> None:
    """A read that never returns fails at the deadline instead of hanging the caller."""
    inner = BlockingKeychain()
    try:
        with pytest.raises(SecretReadError, match=r"did not finish within 0\.05s"):
            DeadlineKeychain(inner, deadline=0.05).get_password("omnissiah", "x")
    finally:
        inner.release.set()


def test_deadline_keychain_passes_values_and_errors_through() -> None:
    """A read inside the deadline returns its value, and its error propagates."""
    found = DeadlineKeychain(DictKeychain({("s", "a"): STORED}), deadline=5)
    assert found.get_password("s", "a") == STORED
    assert found.get_password("s", "b") is None
    broken = DeadlineKeychain(DictKeychain({}, ConfigError(["broken backend"])), deadline=5)
    with pytest.raises(ConfigError, match="broken backend"):
        broken.get_password("s", "a")


def test_headless_keychain_uses_security_on_macos() -> None:
    """On macOS, reads go through `/usr/bin/security`, never the interpreter's keychain access."""
    assert isinstance(headless_keychain({}, "Darwin"), SecurityCliKeychain)


@pytest.mark.parametrize(
    ("environ", "system"),
    [
        ({}, "Linux"),
        ({"PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}, "Darwin"),
    ],
)
def test_headless_keychain_wraps_keyring_with_a_deadline_elsewhere(
    environ: dict[str, str], system: str
) -> None:
    """Other systems, or a named keyring backend, read through keyring behind a deadline."""
    chosen = headless_keychain(environ, system)
    assert isinstance(chosen, DeadlineKeychain)


def test_headless_keychain_with_a_null_backend_reads_nothing() -> None:
    """Through the deadline wrapper a working backend's answer comes back as is."""
    environ = {"PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
    inner = SystemKeychain(environ, "Linux", notify=lambda _line: None)
    assert DeadlineKeychain(inner).get_password("omnissiah", "x") is None


def test_default_runner_kills_a_command_at_its_deadline() -> None:
    """The real runner turns a timeout into `CommandTimeoutError`."""
    with pytest.raises(CommandTimeoutError):
        headless.run_command(["/bin/sleep", "5"], 0.05)
    assert headless.run_command(["/bin/echo", "hi"], 5) == CommandResult(0, "hi\n", "")
