"""Local-mode configuration: one TOML file, overridden by `OMNISSIAH_*` environment variables.

The file holds only non-secret settings, and the loader rejects any key that looks like a
secret. Credentials are resolved separately by `resolve_credentials`: the Claude OAuth token
from `claude setup-token` comes from the OS keychain first and `CLAUDE_CODE_OAUTH_TOKEN`
second, and the tracker token comes from the keychain account `tracker.keychain_account`
first and the variable `tracker.credential_env` second. Resolved secrets are wrapped in
`Secret`, which never shows its value in `repr` or `str`.

Example, with a Standupless tracker:
    ```toml
    manifest = "manifest.yaml"
    data_dir = "~/.local/share/omnissiah"

    [tracker]
    kind = "standupless"
    workspace_id = "<workspace id>"

    [auth]
    mode = "oauth_token"
    keychain_service = "omnissiah"
    keychain_account = "claude-oauth-token"
    ```

Example, with a Linear tracker:
    ```toml
    manifest = "manifest.yaml"

    [tracker]
    kind = "linear"
    linear_auth = "oauth"
    ```

A Standupless tracker needs `tracker.workspace_id` to run, and takes `tracker.api_url` to
point at a Standupless other than the hosted one. Its token defaults to the keychain
account `standupless-api-token` and the variable `STANDUPLESS_API_TOKEN`. A Linear tracker
takes `tracker.linear_auth` to say whether its credential is a personal API key (the
default) or an OAuth access token; either way it defaults to the keychain account
`linear-api-token` and the variable `LINEAR_API_KEY`. With `linear_auth = "app"` local
mode instead mints its own app-actor token from an OAuth app's client ID, in the keychain
account `linear-client-id` or `LINEAR_CLIENT_ID`, and client secret, in the keychain
account `linear-client-secret` or `LINEAR_CLIENT_SECRET`. Only an app-actor token
receives agent sessions, so mentions and delegation wake an SME only in `oauth` mode with
such a token, or in `app` mode. `tracker.require_agent = true` refuses a tracker credential
that acts as a person rather than an app or agent, since a person's key sees that person's
own delegations and assignments as self-authored and never wakes an SME. An optional
`[github]` table with `app_id`, `app_slug` and `private_key_file` turns on the GitHub pull
request poller for the manifest's repositories. Only comments and reviews by a repository's
owner, members and collaborators wake an SME; `github.trusted_logins`, a comma-separated
list of GitHub logins, trusts others as well. An optional `daily_budget_usd` is the
global daily ceiling on what every SME together may spend in one UTC day; once it is used
up no turn starts anywhere, ad-hoc summons included, until midnight UTC. Without it there
is no ceiling. Each manifest scope may also set its own `daily_budget_usd` beneath it.
Scope budgets that add up to more than the ceiling are a warning, or a start-up error when
`strict_scope_budgets = true`. `audit_retention_days`, 30 unless set, is how many days the
local audit trail keeps each agent action.
`repair_max_attempts`, 3 unless set, is how many wakes may ask an SME to fix the failed
checks of, or rebase, one of its pull requests before its pushes and rebases there are
refused and it must escalate through the tracker instead.

Every key can be overridden by an environment variable named `OMNISSIAH_` followed by the
dotted key in upper case with dots as underscores, such as `OMNISSIAH_AUTH_MODE`.
"""

from __future__ import annotations

import configparser
import math
import os
import platform
import re
import stat
import sys
import tomllib
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import keyring
from keyring.core import load_keyring
from keyring.errors import KeyringError
from keyring.util import platform_ as keyring_platform

from omnissiah.core.manifest import ManifestError, load_manifest, scope_budget_problems
from omnissiah.core.repair import DEFAULT_MAX_ATTEMPTS

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from keyring.backend import KeyringBackend

    from omnissiah.core.manifest import Manifest

CONFIG_PATH_ENV = "OMNISSIAH_CONFIG"
ENV_PREFIX = "OMNISSIAH_"
SHARED_MODE_BITS = 0o077

API_KEY_VAR = "ANTHROPIC_API_KEY"
BEARER_VAR = "ANTHROPIC_AUTH_TOKEN"
OAUTH_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
BEDROCK_VAR = "CLAUDE_CODE_USE_BEDROCK"
VERTEX_VAR = "CLAUDE_CODE_USE_VERTEX"
REGION_VAR = "AWS_REGION"

RUNTIME_AUTH_VARIABLES = (API_KEY_VAR, BEARER_VAR, OAUTH_VAR, BEDROCK_VAR, VERTEX_VAR)

KEYRING_BACKEND_VAR = "PYTHON_KEYRING_BACKEND"
MACOS_SYSTEM = "Darwin"
MACOS_BACKEND = "keyring.backends.macOS.Keyring"
KEYRINGRC_NAME = "keyringrc.cfg"
BACKEND_LOAD_ERRORS = (
    ImportError,
    AttributeError,
    RuntimeError,
    TypeError,
    ValueError,
    configparser.Error,
)

DEFAULT_KEYCHAIN_SERVICE = "omnissiah"
DEFAULT_KEYCHAIN_ACCOUNT = "claude-oauth-token"
REDACTED = "********"

SECTIONS = frozenset({"tracker", "auth", "github"})
KNOWN_KEYS = frozenset(
    {
        "manifest",
        "data_dir",
        "daily_budget_usd",
        "strict_scope_budgets",
        "audit_retention_days",
        "repair_max_attempts",
        "tracker.kind",
        "tracker.credential_env",
        "tracker.workspace_id",
        "tracker.api_url",
        "tracker.linear_auth",
        "tracker.keychain_account",
        "tracker.require_agent",
        "auth.mode",
        "auth.aws_region",
        "auth.keychain_service",
        "auth.keychain_account",
        "github.app_id",
        "github.app_slug",
        "github.private_key_file",
        "github.workspace_dir",
        "github.trusted_logins",
    }
)
NUMERIC_KEYS = frozenset({"daily_budget_usd", "audit_retention_days", "repair_max_attempts"})
DEFAULT_AUDIT_RETENTION_DAYS = 30
BOOLEAN_KEYS = frozenset({"strict_scope_budgets", "tracker.require_agent"})
BOOLEAN_TEXT = {"true": True, "false": False}
GITHUB_KEYS = ("github.app_id", "github.app_slug", "github.private_key_file")
SECRET_WORDS = ("secret", "password", "passwd", "token", "api_key", "apikey", "credential")
SECRET_KEY_ALLOWLIST = frozenset({"tracker.credential_env"})
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class TrackerKind(StrEnum):
    """The issue trackers local mode can be pointed at: Linear, or Standupless for dogfooding."""

    LINEAR = "linear"
    STANDUPLESS = "standupless"


DEFAULT_TRACKER_CREDENTIAL_ENV = {
    TrackerKind.LINEAR: "LINEAR_API_KEY",
    TrackerKind.STANDUPLESS: "STANDUPLESS_API_TOKEN",
}
DEFAULT_TRACKER_KEYCHAIN_ACCOUNT = {
    TrackerKind.LINEAR: "linear-api-token",
    TrackerKind.STANDUPLESS: "standupless-api-token",
}
LINEAR_CLIENT_SECRET_VAR = "LINEAR_CLIENT_SECRET"  # noqa: S105  # nosec B105
LINEAR_CLIENT_SECRET_ACCOUNT = "linear-client-secret"  # noqa: S105  # nosec B105
LINEAR_CLIENT_ID_VAR = "LINEAR_CLIENT_ID"
LINEAR_CLIENT_ID_ACCOUNT = "linear-client-id"


class LinearAuth(StrEnum):
    """How local mode authenticates to Linear.

    Attributes:
        API_KEY: A personal API key, sent bare.
        OAUTH: A pre-minted OAuth access token, sent as a bearer token.
        APP: An OAuth app's client ID and secret, from which local mode mints its own
            app-actor token on start and again before it expires or once it is rejected.
    """

    API_KEY = "api_key"
    OAUTH = "oauth"
    APP = "app"


class AuthMode(StrEnum):
    """How the agent runtime authenticates to Claude.

    Attributes:
        OAUTH: A long-lived subscription token from `claude setup-token`, read from the OS
            keychain or `CLAUDE_CODE_OAUTH_TOKEN`. The local-mode default.
        API_KEY: An Anthropic API key, read from `ANTHROPIC_API_KEY`.
        BEDROCK: Amazon Bedrock through the standard AWS credential chain.
    """

    OAUTH = "oauth_token"
    API_KEY = "api_key"
    BEDROCK = "bedrock"


class TokenSource(StrEnum):
    """Where a resolved credential came from."""

    KEYCHAIN = "keychain"
    ENVIRONMENT = "environment"


class Secret:
    """A credential value that never shows itself in `repr`, `str` or formatting."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        """Wrap a credential value.

        Args:
            value: The credential.
        """
        self._value = value

    def reveal(self) -> str:
        """Return the credential, for handing to the runtime and nothing else.

        Returns:
            The unredacted credential.
        """
        return self._value

    def __repr__(self) -> str:
        """Represent the secret without its value.

        Returns:
            A redacted placeholder.
        """
        return f"Secret({REDACTED!r})"

    def __str__(self) -> str:
        """Render the secret without its value.

        Returns:
            A redacted placeholder.
        """
        return REDACTED


class Keychain(Protocol):
    """Read access to an OS keychain."""

    def get_password(self, service: str, username: str) -> str | None:
        """Look up a stored secret.

        Args:
            service: The keychain service name.
            username: The account name within the service.

        Returns:
            The stored value, or None if there is none.
        """
        ...


class SystemKeychain:
    """The OS keychain, through the `keyring` package.

    The backend is chosen once, on the first read, by `keyring_backend`. Before every read
    a notice naming the item goes to stderr, so an operator whose terminal sits waiting on
    a macOS keychain access prompt can see what it is waiting for.
    """

    def __init__(
        self,
        environ: Mapping[str, str] | None = None,
        system: str | None = None,
        notify: Callable[[str], None] | None = None,
    ) -> None:
        """Create a reader of the OS keychain.

        Args:
            environ: The environment `PYTHON_KEYRING_BACKEND` is read from, or None for the
                process environment at the first read.
            system: The operating system's name as `platform.system` gives it, or None for
                this machine's.
            notify: Where each pre-read notice goes, or None for stderr.
        """
        self._environ = environ
        self._system = system
        self._notify = notify or _notify_stderr
        self._backend: KeyringBackend | None = None

    def get_password(self, service: str, username: str) -> str | None:
        """Look up a stored secret, treating an unavailable keychain as empty.

        Args:
            service: The keychain service name.
            username: The account name within the service.

        Returns:
            The stored value, or None if there is none or no keychain is available.
        """
        if self._backend is None:
            self._backend = keyring_backend(
                os.environ if self._environ is None else self._environ,
                platform.system() if self._system is None else self._system,
            )
        self._notify(keychain_read_notice(service, username))
        try:
            return self._backend.get_password(service, username)
        except KeyringError:
            return None


def keychain_read_notice(service: str, username: str) -> str:
    """Describe a keychain read about to happen, without any secret.

    Args:
        service: The keychain service name.
        username: The account name within the service.

    Returns:
        The one-line notice.
    """
    return f"reading {service}/{username} from the keychain\u2026"


def _notify_stderr(line: str) -> None:
    """Write one line to stderr at once, ahead of a read that may block on a prompt.

    Args:
        line: The line to write.
    """
    sys.stderr.write(f"{line}\n")
    sys.stderr.flush()


def keyring_config_path() -> Path:
    """Locate the user's global keyring configuration file.

    Returns:
        The `keyringrc.cfg` path `keyring` reads its default backend from.
    """
    return Path(keyring_platform.config_root()) / KEYRINGRC_NAME


def keyring_backend(environ: Mapping[str, str], system: str) -> KeyringBackend:
    """Choose the keyring backend without letting a broken global setting crash the CLI.

    `PYTHON_KEYRING_BACKEND` wins when set. Otherwise macOS always gets its own Keychain,
    whatever the user's global `keyringrc.cfg` names, and any other system takes the
    backend `keyring` would choose itself.

    Args:
        environ: The process environment.
        system: The operating system's name, as `platform.system` gives it.

    Returns:
        The backend to read secrets through.

    Raises:
        KeychainBackendError: If the chosen backend cannot be loaded.
    """
    named = environ.get(KEYRING_BACKEND_VAR, "").strip()
    if named:
        return _load_backend(named, f"${KEYRING_BACKEND_VAR}")
    if system == MACOS_SYSTEM:
        return _load_backend(MACOS_BACKEND, "the macOS Keychain")
    try:
        return keyring.get_keyring()
    except BACKEND_LOAD_ERRORS as error:
        msg = (
            f"keychain: the keyring backend named in {keyring_config_path()} cannot be loaded "
            f"({type(error).__name__}: {error}); fix that file or set {KEYRING_BACKEND_VAR}"
        )
        raise KeychainBackendError(msg) from None


def _load_backend(name: str, origin: str) -> KeyringBackend:
    """Load one keyring backend by its dotted class name.

    Args:
        name: The backend's fully qualified class name.
        origin: Where the name came from, for the error.

    Returns:
        The loaded backend.

    Raises:
        KeychainBackendError: If the backend cannot be imported or is not viable here.
    """
    try:
        return load_keyring(name)
    except BACKEND_LOAD_ERRORS as error:
        msg = (
            f"keychain: {origin} backend {name} cannot be loaded ({type(error).__name__}: {error})"
        )
        raise KeychainBackendError(msg) from None


class ConfigError(Exception):
    """The configuration could not be loaded or is invalid.

    Attributes:
        problems: Every problem found, one human-readable line each.
    """

    def __init__(self, problems: list[str]) -> None:
        """Create the error from the problems found.

        Args:
            problems: Every problem found, one human-readable line each.
        """
        super().__init__("; ".join(problems))
        self.problems = tuple(problems)


class KeychainBackendError(ConfigError):
    """The keyring backend could not be loaded, described in one line."""

    def __init__(self, problem: str) -> None:
        """Create the error from its one-line description.

        Args:
            problem: What failed to load, and where its name came from.
        """
        super().__init__([problem])


@dataclass(frozen=True, slots=True)
class TrackerConfig:
    """Which tracker to use and where its credential lives.

    Attributes:
        kind: The tracker.
        credential_env: The name of the environment variable that holds the tracker's token,
            read when the keychain has none.
        keychain_account: The keychain account holding the tracker's token, under
            `auth.keychain_service`.
        workspace_id: The Standupless workspace, which `up` needs for a Standupless tracker.
        api_url: The tracker API's base URL, or None for the tracker's default.
        linear_auth: How a Linear credential is presented.
        require_agent: Whether the credential must act as an app or agent, never a person,
            so `up` refuses to start and `config check` fails on a person's key.
    """

    kind: TrackerKind
    credential_env: str
    keychain_account: str = ""
    workspace_id: str | None = None
    api_url: str | None = None
    linear_auth: LinearAuth = LinearAuth.API_KEY
    require_agent: bool = False


@dataclass(frozen=True, slots=True)
class GitHubConfig:
    """The GitHub App the pull request poller authenticates as. Holds no secrets.

    Attributes:
        app_id: The App's ID or client ID.
        app_slug: The App's slug, so its own changes wake no one.
        private_key_file: The PEM file holding the App's private key, readable only by its
            owner.
        workspace_dir: Where repository clones and SME worktrees live. It lies outside
            the data directory, which verification checks may not read.
        trusted_logins: GitHub logins whose comments and reviews wake an SME beside the
            repository's owner, members and collaborators.
    """

    app_id: str
    app_slug: str
    private_key_file: Path
    workspace_dir: Path
    trusted_logins: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class AuthConfig:
    """How the agent runtime authenticates to Claude.

    Attributes:
        mode: The authentication mode.
        aws_region: The AWS region for Bedrock, used when `AWS_REGION` is not set.
        keychain_service: The keychain service holding the OAuth token.
        keychain_account: The keychain account holding the OAuth token.
    """

    mode: AuthMode
    aws_region: str | None
    keychain_service: str
    keychain_account: str


@dataclass(frozen=True, slots=True)
class LocalConfig:
    """The validated local-mode configuration, which holds no secrets.

    Attributes:
        source: The config file it was loaded from.
        manifest: The scope manifest.
        data_dir: Where local state such as sessions and logs is kept.
        tracker: The tracker settings.
        auth: The Claude authentication settings.
        github: The GitHub App for the pull request poller, or None to poll no forge.
        daily_budget_usd: The global daily spending cap across every SME, in US dollars,
            or None for no daily cap.
        strict_scope_budgets: Whether scope budgets that add up to more than the global
            ceiling fail start-up, rather than only warn.
        audit_retention_days: How many days the local audit trail keeps each action.
        repair_max_attempts: How many wakes may ask an SME to fix the checks of, or
            rebase, one pull request before it must escalate instead.
    """

    source: Path
    manifest: Path
    data_dir: Path
    tracker: TrackerConfig
    auth: AuthConfig
    github: GitHubConfig | None = None
    daily_budget_usd: float | None = None
    strict_scope_budgets: bool = False
    audit_retention_days: int = DEFAULT_AUDIT_RETENTION_DAYS
    repair_max_attempts: int = DEFAULT_MAX_ATTEMPTS


@dataclass(frozen=True, slots=True)
class Credentials:
    """The secrets resolved for a configuration, redacted in `repr` and `str`.

    Attributes:
        claude_oauth_token: The Claude OAuth token, in OAuth mode when one was found.
        claude_oauth_source: Where the OAuth token came from.
        tracker_token: The tracker token, or with `linear_auth = "app"` the Linear client
            secret, when one was found.
        tracker_source: Where the tracker token came from.
        linear_client_id: With `linear_auth = "app"`, the Linear client ID when found.
    """

    claude_oauth_token: Secret | None
    claude_oauth_source: TokenSource | None
    tracker_token: Secret | None
    tracker_source: TokenSource | None = None
    linear_client_id: Secret | None = None


def default_config_path(environ: Mapping[str, str]) -> Path:
    """Find the config file to use when none is given explicitly.

    Args:
        environ: The process environment.

    Returns:
        `$OMNISSIAH_CONFIG` if set, otherwise `omnissiah/config.toml` under
        `$XDG_CONFIG_HOME`, which defaults to `~/.config`.
    """
    explicit = environ.get(CONFIG_PATH_ENV)
    if explicit:
        return Path(explicit).expanduser()
    base = environ.get("XDG_CONFIG_HOME") or str(Path("~/.config").expanduser())
    return Path(base) / "omnissiah" / "config.toml"


def default_data_dir(environ: Mapping[str, str]) -> Path:
    """Find the data directory to use when the config names none.

    Args:
        environ: The process environment.

    Returns:
        `omnissiah` under `$XDG_DATA_HOME`, which defaults to `~/.local/share`.
    """
    base = environ.get("XDG_DATA_HOME") or str(Path("~/.local/share").expanduser())
    return Path(base) / "omnissiah"


def default_workspace_dir(environ: Mapping[str, str]) -> Path:
    """Find the directory for repository clones and worktrees when the config names none.

    Args:
        environ: The process environment.

    Returns:
        `omnissiah/repos` under `$XDG_CACHE_HOME`, which defaults to `~/.cache`.
    """
    base = environ.get("XDG_CACHE_HOME") or str(Path("~/.cache").expanduser())
    return Path(base) / "omnissiah" / "repos"


def override_variable(key: str) -> str:
    """Name the environment variable that overrides a config key.

    Args:
        key: The dotted config key, such as `auth.mode`.

    Returns:
        The variable name, such as `OMNISSIAH_AUTH_MODE`.
    """
    return ENV_PREFIX + key.replace(".", "_").upper()


def _looks_secret(key: str) -> bool:
    """Tell whether a config key name suggests it holds a secret.

    Args:
        key: The dotted config key.

    Returns:
        True if the key is not allowlisted and its name contains a secret-like word.
    """
    if key in SECRET_KEY_ALLOWLIST:
        return False
    lowered = key.lower()
    return any(word in lowered for word in SECRET_WORDS)


def _flatten(document: Mapping[str, object], problems: list[str]) -> dict[str, str]:
    """Flatten a parsed config file into dotted keys, recording any shape problems.

    Problems name the offending key and never echo its value.

    Args:
        document: The parsed TOML document.
        problems: The list to append problems to.

    Returns:
        The string settings, keyed by dotted key.
    """
    flat: dict[str, object] = {}
    for name, value in document.items():
        if name in SECTIONS:
            if not isinstance(value, dict):
                problems.append(f"[{name}] must be a table")
                continue
            table: dict[str, object] = value  # type: ignore[assignment]
            flat.update({f"{name}.{key}": item for key, item in table.items()})
        else:
            flat[name] = value

    settings: dict[str, str] = {}
    for key, value in flat.items():
        if _looks_secret(key):
            problems.append(
                f"{key}: secrets must not be in the config file; set them in the environment "
                "or the OS keychain"
            )
        elif key not in KNOWN_KEYS:
            problems.append(f"{key}: unknown setting")
        elif key in NUMERIC_KEYS and isinstance(value, int | float) and not isinstance(value, bool):
            settings[key] = str(value)
        elif key in BOOLEAN_KEYS and isinstance(value, bool):
            settings[key] = str(value).lower()
        elif key in BOOLEAN_KEYS and not isinstance(value, str):
            problems.append(f"{key}: must be true or false")
        elif not isinstance(value, str):
            problems.append(f"{key}: must be a string")
        else:
            settings[key] = value
    return settings


def _resolve_path(key: str, raw: str, base: Path, problems: list[str]) -> Path | None:
    """Expand `~` in a configured path and anchor a relative one.

    Args:
        key: The dotted key the path is set under, to name in a problem.
        raw: The path as configured.
        base: The directory a relative path is relative to.
        problems: Collects a problem if the path cannot be used.

    Returns:
        The absolute path, or None if it holds a NUL byte or names an unknown home.
    """
    if "\0" in raw:
        problems.append(f"{key}: must not contain a NUL character")
        return None
    try:
        path = Path(raw).expanduser()
    except RuntimeError:
        problems.append(f"{key}: names a home directory that cannot be found")
        return None
    return path if path.is_absolute() else (base / path).absolute()


def _choice[E: StrEnum](enum: type[E], key: str, value: str, problems: list[str]) -> E | None:
    """Parse an enumerated setting.

    Args:
        enum: The allowed values.
        key: The dotted key, for messages.
        value: The configured value.
        problems: The list to append problems to.

    Returns:
        The parsed value, or None if it is not allowed.
    """
    try:
        return enum(value)
    except ValueError:
        allowed = ", ".join(member.value for member in enum)
        problems.append(f"{key}: {value!r} is not one of {allowed}")
        return None


def _tracker_kind(value: str | None, problems: list[str]) -> TrackerKind | None:
    """Validate the required tracker kind.

    Args:
        value: The configured `tracker.kind`, or None if it is not set.
        problems: Collects a message when it is missing or invalid.

    Returns:
        The tracker kind, or None if it is missing or invalid.
    """
    if value is None:
        problems.append(f"tracker.kind: required (or set {override_variable('tracker.kind')})")
        return None
    return _choice(TrackerKind, "tracker.kind", value, problems)


def load_config(path: Path | None = None, environ: Mapping[str, str] | None = None) -> LocalConfig:
    """Load the config file and apply environment overrides.

    Relative paths in the file are relative to the file's directory. Relative paths from
    an environment override are relative to the working directory. `auth.mode` defaults to
    `oauth_token`.

    Args:
        path: The config file. Defaults to `default_config_path(environ)`.
        environ: The process environment. Defaults to `os.environ`.

    Returns:
        The validated configuration.

    Raises:
        ConfigError: If the file is missing or unreadable, or any setting is invalid.
    """
    env = os.environ if environ is None else environ
    source = (path or default_config_path(env)).expanduser().absolute()
    try:
        with source.open("rb") as handle:
            document = tomllib.load(handle)
    except FileNotFoundError:
        raise ConfigError([f"config file not found: {source}"]) from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError([f"config file {source} is not valid TOML: {error}"]) from None
    except OSError as error:
        raise ConfigError([f"cannot read config file {source}: {error.strerror}"]) from None

    problems: list[str] = []
    file_settings = _flatten(document, problems)
    settings = {key: (value, source.parent) for key, value in file_settings.items()}
    for key in KNOWN_KEYS:
        override = env.get(override_variable(key))
        if override:
            settings[key] = (override, Path.cwd())

    def value_of(key: str) -> str | None:
        """Look up a merged setting.

        Args:
            key: The dotted key.

        Returns:
            The value, or None if it is not set.
        """
        entry = settings.get(key)
        return entry[0] if entry else None

    def path_of(key: str) -> Path | None:
        """Look up a merged path setting and resolve it.

        Args:
            key: The dotted key.

        Returns:
            The absolute path, or None if it is not set or cannot be used.
        """
        entry = settings.get(key)
        return _resolve_path(key, *entry, problems) if entry else None

    kind = _tracker_kind(value_of("tracker.kind"), problems)
    mode = _choice(AuthMode, "auth.mode", value_of("auth.mode") or AuthMode.OAUTH, problems)
    manifest = path_of("manifest")
    if value_of("manifest") is None:
        problems.append(f"manifest: required (or set {override_variable('manifest')})")

    credential_env = value_of("tracker.credential_env")
    if credential_env is not None and not ENV_NAME.fullmatch(credential_env):
        problems.append("tracker.credential_env: must be an environment variable name")

    linear_auth = _choice(
        LinearAuth, "tracker.linear_auth", value_of("tracker.linear_auth") or "api_key", problems
    )
    data_dir = path_of("data_dir") or default_data_dir(env)
    github = _github_config(value_of, path_of, problems, default_workspace_dir(env))
    if github is not None and github.workspace_dir.is_relative_to(data_dir):
        problems.append(
            "github.workspace_dir: must lie outside data_dir, which verification checks "
            "may not read"
        )
    daily_budget_usd = _daily_budget(value_of("daily_budget_usd"), problems)
    strict_scope_budgets = _flag("strict_scope_budgets", value_of("strict_scope_budgets"), problems)
    audit_retention_days = _retention_days(value_of("audit_retention_days"), problems)
    repair_max_attempts = _repair_max_attempts(value_of("repair_max_attempts"), problems)
    require_agent = _flag("tracker.require_agent", value_of("tracker.require_agent"), problems)

    if problems or kind is None or mode is None or manifest is None or linear_auth is None:
        raise ConfigError(problems)
    app = kind is TrackerKind.LINEAR and linear_auth is LinearAuth.APP

    return LocalConfig(
        source=source,
        manifest=manifest,
        data_dir=data_dir,
        tracker=TrackerConfig(
            kind=kind,
            credential_env=credential_env
            or (LINEAR_CLIENT_SECRET_VAR if app else DEFAULT_TRACKER_CREDENTIAL_ENV[kind]),
            keychain_account=value_of("tracker.keychain_account")
            or (LINEAR_CLIENT_SECRET_ACCOUNT if app else DEFAULT_TRACKER_KEYCHAIN_ACCOUNT[kind]),
            workspace_id=value_of("tracker.workspace_id"),
            api_url=value_of("tracker.api_url"),
            linear_auth=linear_auth,
            require_agent=require_agent,
        ),
        auth=AuthConfig(
            mode=mode,
            aws_region=value_of("auth.aws_region"),
            keychain_service=value_of("auth.keychain_service") or DEFAULT_KEYCHAIN_SERVICE,
            keychain_account=value_of("auth.keychain_account") or DEFAULT_KEYCHAIN_ACCOUNT,
        ),
        github=github,
        daily_budget_usd=daily_budget_usd,
        strict_scope_budgets=strict_scope_budgets,
        audit_retention_days=audit_retention_days,
        repair_max_attempts=repair_max_attempts,
    )


def _repair_max_attempts(raw: str | None, problems: list[str]) -> int:
    """Parse the repair attempt cap.

    Args:
        raw: The setting as text, or None if it is not set.
        problems: Collects a problem if the setting is not a positive whole number.

    Returns:
        The cap, or the default if it is not set or invalid.
    """
    if raw is None:
        return DEFAULT_MAX_ATTEMPTS
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0:
        problems.append("repair_max_attempts: must be a positive whole number")
        return DEFAULT_MAX_ATTEMPTS
    return value


def _retention_days(raw: str | None, problems: list[str]) -> int:
    """Parse the audit retention setting.

    Args:
        raw: The setting as text, or None if it is not set.
        problems: Collects a problem if the setting is not a positive whole number.

    Returns:
        The days to keep, or the default if it is not set or invalid.
    """
    if raw is None:
        return DEFAULT_AUDIT_RETENTION_DAYS
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0:
        problems.append("audit_retention_days: must be a positive whole number of days")
        return DEFAULT_AUDIT_RETENTION_DAYS
    return value


def _daily_budget(raw: str | None, problems: list[str]) -> float | None:
    """Parse the daily budget setting.

    Args:
        raw: The setting as text, or None if it is not set.
        problems: Collects a problem if the setting is invalid.

    Returns:
        The cap in US dollars, or None if it is not set or invalid.
    """
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        problems.append("daily_budget_usd: must be a positive number of US dollars")
        return None
    return value


def _flag(key: str, raw: str | None, problems: list[str]) -> bool:
    """Parse a true-or-false setting, which defaults to false.

    Args:
        key: The dotted key, to name in a problem.
        raw: The setting as text, or None if it is not set.
        problems: Collects a problem if the setting is not `true` or `false`.

    Returns:
        The flag, or False if it is not set or invalid.
    """
    if raw is None:
        return False
    value = BOOLEAN_TEXT.get(raw.strip().lower())
    if value is None:
        problems.append(f"{key}: must be true or false")
        return False
    return value


def _github_config(
    value_of: Callable[[str], str | None],
    path_of: Callable[[str], Path | None],
    problems: list[str],
    default_workspace: Path,
) -> GitHubConfig | None:
    """Read the optional `[github]` table, which is all or nothing.

    Args:
        value_of: Looks up a merged setting.
        path_of: Looks up a merged path setting, resolved.
        problems: The list to append problems to.
        default_workspace: The workspace directory when `github.workspace_dir` is unset.

    Returns:
        The GitHub settings, or None if none of them is set or some are missing.
    """
    app_id = value_of("github.app_id")
    app_slug = value_of("github.app_slug")
    key_file = path_of("github.private_key_file")
    if app_id is None and app_slug is None and key_file is None:
        return None
    if app_id is None or app_slug is None or key_file is None:
        missing = [key for key in GITHUB_KEYS if value_of(key) is None]
        problems.extend(f"{key}: required when [github] is configured" for key in missing)
        return None
    return GitHubConfig(
        app_id=app_id,
        app_slug=app_slug,
        private_key_file=key_file,
        workspace_dir=path_of("github.workspace_dir") or default_workspace,
        trusted_logins=_logins(value_of("github.trusted_logins")),
    )


def _logins(raw: str | None) -> frozenset[str]:
    """Split a comma-separated list of GitHub logins.

    Args:
        raw: The setting, or None when unset.

    Returns:
        The non-empty logins, stripped.
    """
    if raw is None:
        return frozenset()
    return frozenset(login for part in raw.split(",") if (login := part.strip()))


def resolve_credentials(
    config: LocalConfig, environ: Mapping[str, str], keychain: Keychain
) -> Credentials:
    """Resolve the secrets a configuration needs.

    In OAuth mode the token comes from the OS keychain first, then from
    `CLAUDE_CODE_OAUTH_TOKEN`. The tracker token likewise comes from the keychain account
    `tracker.keychain_account` first, then from its configured variable.

    Args:
        config: The loaded configuration.
        environ: The process environment.
        keychain: The keychain to read the OAuth token from.

    Returns:
        The resolved credentials, each None when not found.
    """
    service = config.auth.keychain_service
    tracker_token, tracker_source = lookup_secret(
        keychain, service, config.tracker.keychain_account, environ, config.tracker.credential_env
    )
    client_id = None
    if linear_app(config):
        client_id, _ = lookup_secret(
            keychain, service, LINEAR_CLIENT_ID_ACCOUNT, environ, LINEAR_CLIENT_ID_VAR
        )
    if config.auth.mode is not AuthMode.OAUTH:
        return Credentials(None, None, tracker_token, tracker_source, client_id)
    oauth, oauth_source = lookup_secret(
        keychain, service, config.auth.keychain_account, environ, OAUTH_VAR
    )
    return Credentials(oauth, oauth_source, tracker_token, tracker_source, client_id)


def linear_app(config: LocalConfig) -> bool:
    """Report whether local mode mints its own Linear app-actor token.

    Args:
        config: The loaded configuration.

    Returns:
        True for a Linear tracker with `linear_auth = "app"`.
    """
    return (
        config.tracker.kind is TrackerKind.LINEAR and config.tracker.linear_auth is LinearAuth.APP
    )


def lookup_secret(
    keychain: Keychain, service: str, account: str, environ: Mapping[str, str], variable: str
) -> tuple[Secret | None, TokenSource | None]:
    """Find one secret in the keychain, falling back to an environment variable.

    Args:
        keychain: The keychain to read first.
        service: The keychain service.
        account: The keychain account.
        environ: The process environment.
        variable: The environment variable to read when the keychain has nothing.

    Returns:
        The secret and where it came from, or None and None if neither has it.
    """
    stored = (keychain.get_password(service, account) or "").strip()
    if stored:
        return Secret(stored), TokenSource.KEYCHAIN
    from_env = environ.get(variable, "").strip()
    if from_env:
        return Secret(from_env), TokenSource.ENVIRONMENT
    return None, None


def _aws_region(config: LocalConfig, environ: Mapping[str, str]) -> str | None:
    """Pick the AWS region for Bedrock.

    Args:
        config: The loaded configuration.
        environ: The process environment.

    Returns:
        `AWS_REGION` from the environment, else the configured region, else None.
    """
    return environ.get(REGION_VAR) or config.auth.aws_region


def credential_problems(
    config: LocalConfig, environ: Mapping[str, str], credentials: Credentials
) -> list[str]:
    """Check that the credentials the configuration needs were found.

    Only presence is checked, and no message includes a credential's value. Bedrock's AWS
    credentials come from the standard credential chain, so only its region is checked.

    Args:
        config: The loaded configuration.
        environ: The process environment.
        credentials: The resolved credentials.

    Returns:
        One line per missing credential, naming where to put it. Empty if all were found.
    """
    problems: list[str] = []
    if linear_app(config):
        if credentials.linear_client_id is None:
            problems.append(
                "tracker: no Linear client ID in the keychain "
                f"(service {config.auth.keychain_service!r}, "
                f"account {LINEAR_CLIENT_ID_ACCOUNT!r}) or in {LINEAR_CLIENT_ID_VAR}"
            )
        if credentials.tracker_token is None:
            problems.append(
                "tracker: no Linear client secret in the keychain "
                f"(service {config.auth.keychain_service!r}, "
                f"account {config.tracker.keychain_account!r}) or in "
                f"{config.tracker.credential_env}"
            )
    elif credentials.tracker_token is None:
        problems.append(
            f"tracker: no {config.tracker.kind} token in the keychain "
            f"(service {config.auth.keychain_service!r}, "
            f"account {config.tracker.keychain_account!r}) or in "
            f"{config.tracker.credential_env}"
        )
    match config.auth.mode:
        case AuthMode.OAUTH:
            if credentials.claude_oauth_token is None:
                problems.append(
                    "auth: no Claude OAuth token in the keychain "
                    f"(service {config.auth.keychain_service!r}, "
                    f"account {config.auth.keychain_account!r}) or in {OAUTH_VAR}; "
                    "create one with `claude setup-token`"
                )
        case AuthMode.API_KEY:
            if not environ.get(API_KEY_VAR):
                problems.append(f"auth: {API_KEY_VAR} is not set in the environment")
        case AuthMode.BEDROCK:
            if not _aws_region(config, environ):
                problems.append(f"auth: bedrock needs {REGION_VAR} or auth.aws_region")
    return problems


def manifest_problems(config: LocalConfig) -> list[str]:
    """Load the scope manifest and validate it fully.

    Args:
        config: The loaded configuration.

    Returns:
        One line per problem, covering every schema and rule violation at once. Empty if
        the manifest is valid.
    """
    try:
        manifest = load_manifest(config.manifest)
    except ManifestError as error:
        return [f"manifest: {problem}" for problem in error.problems]
    if config.strict_scope_budgets:
        return [
            f"manifest: {problem}"
            for problem in scope_budget_problems(manifest, config.daily_budget_usd)
        ]
    return []


def scope_budget_warnings(config: LocalConfig, manifest: Manifest) -> list[str]:
    """Find scope budgets the global ceiling cannot cover, when they only warn.

    Args:
        config: The loaded configuration.
        manifest: Its loaded manifest.

    Returns:
        The problems `scope_budget_problems` finds, unless `strict_scope_budgets` makes
        them start-up errors, in which case `manifest_problems` reports them instead.
    """
    if config.strict_scope_budgets:
        return []
    return scope_budget_problems(manifest, config.daily_budget_usd)


def data_dir_problems(config: LocalConfig) -> list[str]:
    """Check that the data directory is usable, or can be created.

    Args:
        config: The loaded configuration.

    Returns:
        One line per problem. Empty if the directory exists or does not exist yet.
    """
    if config.data_dir.exists() and not config.data_dir.is_dir():
        return [f"data_dir: {config.data_dir} exists and is not a directory"]
    return []


def connection_problems(config: LocalConfig) -> list[str]:
    """Check the settings the tracker and forge connections need beyond the credentials.

    Args:
        config: The loaded configuration.

    Returns:
        One line per problem. Empty if the tracker and, when configured, GitHub can be
        reached with a private key file no group or other user can access.
    """
    problems: list[str] = []
    if config.tracker.kind is TrackerKind.STANDUPLESS and not config.tracker.workspace_id:
        problems.append(
            "tracker.workspace_id: required for a Standupless tracker "
            f"(or set {override_variable('tracker.workspace_id')})"
        )
    if config.github is not None:
        key_file = config.github.private_key_file
        if not key_file.is_file():
            problems.append(f"github.private_key_file: {key_file} is not a readable file")
        elif (mode := stat.S_IMODE(key_file.stat().st_mode)) & SHARED_MODE_BITS:
            problems.append(
                f"github.private_key_file: {key_file} is accessible by group or others "
                f"(mode {mode:04o}); run `chmod 600 {key_file}`"
            )
    return problems


def check(config: LocalConfig, environ: Mapping[str, str], credentials: Credentials) -> list[str]:
    """Run every check a loaded configuration can fail at start-up.

    Args:
        config: The loaded configuration.
        environ: The process environment.
        credentials: The resolved credentials.

    Returns:
        Every problem found. Empty if the configuration is ready to run.
    """
    return [
        *manifest_problems(config),
        *data_dir_problems(config),
        *connection_problems(config),
        *credential_problems(config, environ, credentials),
    ]


def runtime_env(
    config: LocalConfig, environ: Mapping[str, str], credentials: Credentials
) -> dict[str, str]:
    """Build the explicit auth environment for the agent runtime.

    Every Claude auth variable the chosen mode does not use is set to an empty string, so
    that a stray `ANTHROPIC_API_KEY` in the parent environment cannot silently take
    precedence over the configured mode. The result holds the revealed OAuth token, so it
    must go only to the runtime's `env` and never to a log.

    Args:
        config: The loaded configuration.
        environ: The process environment.
        credentials: The resolved credentials.

    Returns:
        Variables to pass as the runtime's `env`, overlaid on the parent environment.
    """
    env: dict[str, str] = dict.fromkeys(RUNTIME_AUTH_VARIABLES, "")
    match config.auth.mode:
        case AuthMode.OAUTH:
            if credentials.claude_oauth_token is not None:
                env[OAUTH_VAR] = credentials.claude_oauth_token.reveal()
        case AuthMode.API_KEY:
            env[API_KEY_VAR] = environ.get(API_KEY_VAR, "")
        case AuthMode.BEDROCK:
            env[BEDROCK_VAR] = "1"
            region = _aws_region(config, environ)
            if region:
                env[REGION_VAR] = region
    return env
