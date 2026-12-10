"""Tests for the system keychain's backend selection and its pre-read notice."""

from __future__ import annotations

from typing import TYPE_CHECKING

import keyring
import pytest
from keyring.backends.null import Keyring as NullKeyring

from omnissiah.local import config as local_config
from omnissiah.local.config import (
    KEYRING_BACKEND_VAR,
    MACOS_BACKEND,
    ConfigError,
    KeychainBackendError,
    SystemKeychain,
    keychain_read_notice,
    keyring_backend,
    keyring_config_path,
)

if TYPE_CHECKING:
    from keyring.backend import KeyringBackend

NULL_BACKEND = "keyring.backends.null.Keyring"


def _record_loads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stand in for loading a backend by name, recording each name instead of loading it.

    Args:
        monkeypatch: The test's monkeypatch.

    Returns:
        The names loaded, in order, filled in as the test runs.
    """
    loaded: list[str] = []

    def load(name: str) -> KeyringBackend:
        """Record the name and answer the null backend.

        Args:
            name: The backend's class name.

        Returns:
            The null backend.
        """
        loaded.append(name)
        return NullKeyring()

    monkeypatch.setattr(local_config, "load_keyring", load)
    return loaded


def _fail_global_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `keyring`'s own backend choice fail as a broken keyringrc does.

    Args:
        monkeypatch: The test's monkeypatch.
    """

    def broken() -> KeyringBackend:
        """Fail as importing a backend that is not installed does.

        Raises:
            ModuleNotFoundError: Always.
        """
        msg = "No module named 'keyrings'"
        raise ModuleNotFoundError(msg)

    monkeypatch.setattr(keyring, "get_keyring", broken)


def test_macos_pins_the_macos_keychain_whatever_keyringrc_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On macOS the Keychain backend is loaded by name, and keyringrc is never consulted."""
    loaded = _record_loads(monkeypatch)
    _fail_global_keyring(monkeypatch)
    keyring_backend({}, "Darwin")
    assert loaded == [MACOS_BACKEND]


def test_the_environment_variable_wins_over_the_pinned_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`PYTHON_KEYRING_BACKEND` names the backend on every system, macOS included."""
    loaded = _record_loads(monkeypatch)
    keyring_backend({KEYRING_BACKEND_VAR: NULL_BACKEND}, "Darwin")
    assert loaded == [NULL_BACKEND]


def test_other_systems_take_keyrings_own_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Away from macOS, with no override, the backend `keyring` picks is used."""
    chosen = NullKeyring()
    monkeypatch.setattr(keyring, "get_keyring", lambda: chosen)
    assert keyring_backend({}, "Linux") is chosen


def test_a_broken_keyringrc_is_one_line_naming_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """A keyringrc naming a backend that is not installed fails with one line naming it."""
    _fail_global_keyring(monkeypatch)
    with pytest.raises(KeychainBackendError) as raised:
        keyring_backend({}, "Linux")
    assert isinstance(raised.value, ConfigError)
    (problem,) = raised.value.problems
    assert str(keyring_config_path()) in problem
    assert "ModuleNotFoundError" in problem
    assert KEYRING_BACKEND_VAR in problem
    assert "\n" not in problem


def test_an_unloadable_override_names_the_variable() -> None:
    """A `PYTHON_KEYRING_BACKEND` that cannot be imported names the variable and the class."""
    with pytest.raises(KeychainBackendError) as raised:
        keyring_backend({KEYRING_BACKEND_VAR: "keyrings.missing.Backend"}, "Darwin")
    (problem,) = raised.value.problems
    assert f"${KEYRING_BACKEND_VAR}" in problem
    assert "keyrings.missing.Backend" in problem


def test_each_read_is_announced_before_it_happens() -> None:
    """The notice names the service and account, once per read."""
    notices: list[str] = []
    keychain = SystemKeychain({KEYRING_BACKEND_VAR: NULL_BACKEND}, "Darwin", notices.append)
    assert keychain.get_password("omnissiah", "claude-oauth-token") is None
    assert keychain.get_password("omnissiah", "standupless-api-token") is None
    assert notices == [
        keychain_read_notice("omnissiah", "claude-oauth-token"),
        keychain_read_notice("omnissiah", "standupless-api-token"),
    ]
    assert notices[0] == "reading omnissiah/claude-oauth-token from the keychain…"


def test_the_default_notice_goes_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    """Without a notify callback the notice is written to stderr, not stdout."""
    keychain = SystemKeychain({KEYRING_BACKEND_VAR: NULL_BACKEND}, "Linux")
    keychain.get_password("omnissiah", "claude-oauth-token")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "reading omnissiah/claude-oauth-token from the keychain" in captured.err


def test_the_backend_is_chosen_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Several reads through one keychain load its backend only once."""
    loaded = _record_loads(monkeypatch)
    keychain = SystemKeychain({}, "Darwin", lambda _: None)
    keychain.get_password("omnissiah", "a")
    keychain.get_password("omnissiah", "b")
    assert loaded == [MACOS_BACKEND]


def test_a_backend_failure_surfaces_before_any_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """A backend that cannot load raises the one-line error and announces no read."""
    _fail_global_keyring(monkeypatch)
    notices: list[str] = []
    keychain = SystemKeychain({}, "Linux", notices.append)
    with pytest.raises(KeychainBackendError):
        keychain.get_password("omnissiah", "claude-oauth-token")
    assert notices == []
