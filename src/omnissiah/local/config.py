"""Local-mode configuration: one TOML file, overridden by `OMNISSIAH_*` environment variables.

The file holds only non-secret settings, and the loader rejects any key that looks like a
secret. Credentials are resolved separately by `resolve_credentials`: the Claude OAuth token
from `claude setup-token` comes from the OS keychain first and `CLAUDE_CODE_OAUTH_TOKEN`
second, and the tracker token comes from the environment. Resolved secrets are wrapped in
`Secret`, which never shows its value in `repr` or `str`.

Example:
    ```toml
    manifest = "manifest.yaml"
    data_dir = "~/.local/share/omnissiah"

    [tracker]
    kind = "standupless"
    credential_env = "STANDUPLESS_API_TOKEN"

    [auth]
    mode = "oauth_token"
    keychain_service = "omnissiah"
    keychain_account = "claude-oauth-token"
    ```

Every key can be overridden by an environment variable named `OMNISSIAH_` followed by the
dotted key in upper case with dots as underscores, such as `OMNISSIAH_AUTH_MODE`.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import keyring
from keyring.errors import KeyringError

if TYPE_CHECKING:
    from collections.abc import Mapping

CONFIG_PATH_ENV = "OMNISSIAH_CONFIG"
ENV_PREFIX = "OMNISSIAH_"

API_KEY_VAR = "ANTHROPIC_API_KEY"
BEARER_VAR = "ANTHROPIC_AUTH_TOKEN"
OAUTH_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
BEDROCK_VAR = "CLAUDE_CODE_USE_BEDROCK"
VERTEX_VAR = "CLAUDE_CODE_USE_VERTEX"
REGION_VAR = "AWS_REGION"

RUNTIME_AUTH_VARIABLES = (API_KEY_VAR, BEARER_VAR, OAUTH_VAR, BEDROCK_VAR, VERTEX_VAR)

DEFAULT_KEYCHAIN_SERVICE = "omnissiah"
DEFAULT_KEYCHAIN_ACCOUNT = "claude-oauth-token"
REDACTED = "********"

SECTIONS = frozenset({"tracker", "auth"})
KNOWN_KEYS = frozenset(
    {
        "manifest",
        "data_dir",
        "tracker.kind",
        "tracker.credential_env",
        "auth.mode",
        "auth.aws_region",
        "auth.keychain_service",
        "auth.keychain_account",
    }
)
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
    """The OS keychain, through the `keyring` package."""

    def get_password(self, service: str, username: str) -> str | None:
        """Look up a stored secret, treating an unavailable keychain as empty.

        Args:
            service: The keychain service name.
            username: The account name within the service.

        Returns:
            The stored value, or None if there is none or no keychain is available.
        """
        try:
            return keyring.get_password(service, username)
        except KeyringError:
            return None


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


@dataclass(frozen=True, slots=True)
class TrackerConfig:
    """Which tracker to use and where its credential lives.

    Attributes:
        kind: The tracker.
        credential_env: The name of the environment variable that holds the tracker's token.
    """

    kind: TrackerKind
    credential_env: str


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
    """

    source: Path
    manifest: Path
    data_dir: Path
    tracker: TrackerConfig
    auth: AuthConfig


@dataclass(frozen=True, slots=True)
class Credentials:
    """The secrets resolved for a configuration, redacted in `repr` and `str`.

    Attributes:
        claude_oauth_token: The Claude OAuth token, in OAuth mode when one was found.
        claude_oauth_source: Where the OAuth token came from.
        tracker_token: The tracker token, when its variable is set.
    """

    claude_oauth_token: Secret | None
    claude_oauth_source: TokenSource | None
    tracker_token: Secret | None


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
        elif not isinstance(value, str):
            problems.append(f"{key}: must be a string")
        else:
            settings[key] = value
    return settings


def _resolve_path(raw: str, base: Path) -> Path:
    """Expand `~` in a configured path and anchor a relative one.

    Args:
        raw: The path as configured.
        base: The directory a relative path is relative to.

    Returns:
        The absolute path.
    """
    path = Path(raw).expanduser()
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
            The absolute path, or None if it is not set.
        """
        entry = settings.get(key)
        return _resolve_path(*entry) if entry else None

    kind_value = value_of("tracker.kind")
    kind = None
    if kind_value is None:
        problems.append(f"tracker.kind: required (or set {override_variable('tracker.kind')})")
    else:
        kind = _choice(TrackerKind, "tracker.kind", kind_value, problems)
    mode = _choice(AuthMode, "auth.mode", value_of("auth.mode") or AuthMode.OAUTH, problems)
    manifest = path_of("manifest")
    if manifest is None:
        problems.append(f"manifest: required (or set {override_variable('manifest')})")

    credential_env = value_of("tracker.credential_env")
    if credential_env is not None and not ENV_NAME.fullmatch(credential_env):
        problems.append("tracker.credential_env: must be an environment variable name")

    if problems or kind is None or mode is None or manifest is None:
        raise ConfigError(problems)

    return LocalConfig(
        source=source,
        manifest=manifest,
        data_dir=path_of("data_dir") or default_data_dir(env),
        tracker=TrackerConfig(
            kind=kind, credential_env=credential_env or DEFAULT_TRACKER_CREDENTIAL_ENV[kind]
        ),
        auth=AuthConfig(
            mode=mode,
            aws_region=value_of("auth.aws_region"),
            keychain_service=value_of("auth.keychain_service") or DEFAULT_KEYCHAIN_SERVICE,
            keychain_account=value_of("auth.keychain_account") or DEFAULT_KEYCHAIN_ACCOUNT,
        ),
    )


def resolve_credentials(
    config: LocalConfig, environ: Mapping[str, str], keychain: Keychain
) -> Credentials:
    """Resolve the secrets a configuration needs.

    In OAuth mode the token comes from the OS keychain first, then from
    `CLAUDE_CODE_OAUTH_TOKEN`. The tracker token comes from its configured variable.

    Args:
        config: The loaded configuration.
        environ: The process environment.
        keychain: The keychain to read the OAuth token from.

    Returns:
        The resolved credentials, each None when not found.
    """
    tracker_value = environ.get(config.tracker.credential_env)
    tracker_token = Secret(tracker_value) if tracker_value else None
    if config.auth.mode is not AuthMode.OAUTH:
        return Credentials(None, None, tracker_token)
    stored = keychain.get_password(config.auth.keychain_service, config.auth.keychain_account)
    if stored and stored.strip():
        return Credentials(Secret(stored.strip()), TokenSource.KEYCHAIN, tracker_token)
    from_env = environ.get(OAUTH_VAR, "").strip()
    if from_env:
        return Credentials(Secret(from_env), TokenSource.ENVIRONMENT, tracker_token)
    return Credentials(None, None, tracker_token)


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
    if credentials.tracker_token is None:
        problems.append(
            f"tracker: {config.tracker.credential_env} is not set in the environment "
            f"({config.tracker.kind} token)"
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
    """Check that the scope manifest is a readable, non-empty file.

    Args:
        config: The loaded configuration.

    Returns:
        One line per problem. Empty if the manifest is usable.
    """
    manifest = config.manifest
    if not manifest.exists():
        return [f"manifest: {manifest} does not exist"]
    if not manifest.is_file():
        return [f"manifest: {manifest} is not a file"]
    try:
        content = manifest.read_bytes()
    except OSError as error:
        return [f"manifest: cannot read {manifest}: {error.strerror}"]
    if not content.strip():
        return [f"manifest: {manifest} is empty"]
    return []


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
