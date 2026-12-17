"""Tests for local-mode config loading, credentials, checks and `omnissiah config check`."""

from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

import pytest
from keyring.backend import KeyringBackend
from typer.testing import CliRunner

from omnissiah.cli import app
from omnissiah.cli import config as config_cli
from omnissiah.core.manifest import load_manifest
from omnissiah.core.models import Actor, ActorKind
from omnissiah.local import config as local_config
from omnissiah.local.app import UpError
from omnissiah.local.config import (
    OAUTH_VAR,
    AuthMode,
    ConfigError,
    Credentials,
    LinearAuth,
    Secret,
    TokenSource,
    TrackerKind,
    check,
    default_config_path,
    load_config,
    manifest_problems,
    override_variable,
    resolve_credentials,
    runtime_env,
    scope_budget_warnings,
)
from omnissiah.local.standupless_scopes import (
    STANDUPLESS_SCOPE_PROBES,
    ScopeResult,
    ScopeVerdict,
)
from tests.fakes import InMemoryKeychain

VALID = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "standupless"
workspace_id = "ws-1"
"""

MANIFEST = """\
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
"""

SENTINEL = "sk-ant-oat01-SENTINEL-must-never-leak"
TRACKER_ENV = {"STANDUPLESS_API_TOKEN": "tracker-value"}
NULL_KEYRING = {"PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}


AGENT = Actor("u-omni", "Omnissiah", ActorKind.APP)
PERSON = Actor("u-tyler", "Tyler", ActorKind.HUMAN)


def _identity(actor: Actor | None) -> Callable[..., Awaitable[Actor]]:
    """Build a stand-in for the tracker identity probe.

    Args:
        actor: The actor it answers, or None to fail as an unreachable tracker would.

    Returns:
        The stand-in.
    """

    async def identity(*_: object) -> Actor:
        """Answer the fixed actor, or fail.

        Returns:
            The actor.

        Raises:
            UpError: When no actor was given.
        """
        if actor is None:
            msg = "unreachable"
            raise UpError(msg)
        return actor

    return identity


def _scopes(missing: frozenset[str] = frozenset()) -> Callable[..., Awaitable[list[ScopeResult]]]:
    """Build a stand-in for the Standupless scope probes.

    Args:
        missing: The scopes to answer as missing; every other scope is granted.

    Returns:
        The stand-in.
    """

    async def probe(*_: object, **__: object) -> list[ScopeResult]:
        """Answer each probe from the fixed set of missing scopes.

        Returns:
            One result per probe.
        """
        return [
            ScopeResult(
                probe,
                ScopeVerdict.MISSING if probe.scope in missing else ScopeVerdict.GRANTED,
            )
            for probe in STANDUPLESS_SCOPE_PROBES
        ]

    return probe


@pytest.fixture(autouse=True)
def agent_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the tracker identity and scope probes offline, so no test reaches the network."""
    monkeypatch.setattr(config_cli, "tracker_identity", _identity(AGENT))
    monkeypatch.setattr(config_cli, "probe_scopes", _scopes())


class StoredBackend(KeyringBackend):
    """A keyring backend that answers from a fixed mapping, standing in for the OS keychain."""

    def __init__(self, stored: dict[tuple[str, str], str]) -> None:
        """Hold the stored secrets.

        Args:
            stored: The secrets, keyed by service and account.
        """
        super().__init__()
        self._stored = stored

    def get_password(self, service: str, username: str) -> str | None:
        """Look up a stored secret.

        Args:
            service: The keychain service.
            username: The keychain account.

        Returns:
            The secret, or None.
        """
        return self._stored.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        """Store a secret.

        Args:
            service: The keychain service.
            username: The keychain account.
            password: The secret.
        """
        self._stored[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        """Forget a secret.

        Args:
            service: The keychain service.
            username: The keychain account.
        """
        self._stored.pop((service, username), None)


def _use_backend(monkeypatch: pytest.MonkeyPatch, backend: KeyringBackend) -> None:
    """Make every system keychain read through the given backend.

    Args:
        monkeypatch: The test's monkeypatch.
        backend: The backend to read through.
    """

    def choose(*_: object) -> KeyringBackend:
        """Answer the fixed backend.

        Returns:
            The backend.
        """
        return backend

    monkeypatch.setattr(local_config, "keyring_backend", choose)


STORED = InMemoryKeychain({("omnissiah", "claude-oauth-token"): SENTINEL})


def _write(tmp_path: Path, text: str = VALID, *, manifest: bool = True) -> Path:
    """Write a config file, and optionally a manifest beside it.

    Args:
        tmp_path: The directory to write into.
        text: The config file content.
        manifest: Whether to write a valid `manifest.yaml`.

    Returns:
        The config file path.
    """
    if manifest:
        (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def _problems(path: Path, environ: dict[str, str] | None = None) -> tuple[str, ...]:
    """Load a config that is expected to fail and return its problems.

    Args:
        path: The config file.
        environ: The environment to load with.

    Returns:
        The problems the loader reported.
    """
    with pytest.raises(ConfigError) as raised:
        load_config(path, environ or {})
    return raised.value.problems


def _mode(mode: str) -> dict[str, str]:
    """Build an environment that overrides the auth mode.

    Args:
        mode: The auth mode.

    Returns:
        The override environment.
    """
    return {override_variable("auth.mode"): mode}


def test_loads_valid_config_relative_to_file(tmp_path: Path) -> None:
    """A valid file loads, relative paths anchor at its directory, and auth defaults to OAuth."""
    config = load_config(_write(tmp_path), {})
    assert config.tracker.kind is TrackerKind.STANDUPLESS
    assert config.tracker.credential_env == "STANDUPLESS_API_TOKEN"
    assert config.auth.mode is AuthMode.OAUTH
    assert config.manifest == tmp_path / "manifest.yaml"
    assert config.data_dir == tmp_path / "data"


def test_environment_overrides_file(tmp_path: Path) -> None:
    """`OMNISSIAH_*` variables override values from the file."""
    environ = {
        **_mode("bedrock"),
        override_variable("tracker.kind"): "linear",
        override_variable("data_dir"): str(tmp_path / "elsewhere"),
    }
    config = load_config(_write(tmp_path), environ)
    assert config.auth.mode is AuthMode.BEDROCK
    assert config.tracker.kind is TrackerKind.LINEAR
    assert config.tracker.credential_env == "LINEAR_API_KEY"
    assert config.data_dir == tmp_path / "elsewhere"


def test_default_path_honours_environment(tmp_path: Path) -> None:
    """The default config path comes from `OMNISSIAH_CONFIG`, then `XDG_CONFIG_HOME`."""
    assert default_config_path({"OMNISSIAH_CONFIG": str(tmp_path / "c.toml")}) == (
        tmp_path / "c.toml"
    )
    assert default_config_path({"XDG_CONFIG_HOME": str(tmp_path)}) == (
        tmp_path / "omnissiah" / "config.toml"
    )


@pytest.mark.parametrize(
    "key",
    ["api_key", "claude_oauth_token", "password", "aws_secret_access_key", "auth.token"],
)
def test_rejects_secrets_in_file_without_echoing_them(tmp_path: Path, key: str) -> None:
    """A secret-looking key is rejected, and the error never repeats its value."""
    if key.startswith("auth."):
        text = f'{VALID}\n[auth]\n{key.removeprefix("auth.")} = "{SENTINEL}"\n'
    else:
        text = f'{key} = "{SENTINEL}"\n{VALID}'
    with pytest.raises(ConfigError) as raised:
        load_config(_write(tmp_path, text), {})
    assert any("must not be in the config file" in problem for problem in raised.value.problems)
    assert SENTINEL not in str(raised.value)


def test_reports_every_problem(tmp_path: Path) -> None:
    """Unknown keys, bad values and missing required keys are all reported at once."""
    text = 'colour = "red"\n[tracker]\nkind = "github"\n[auth]\nmode = 3\n'
    problems = _problems(_write(tmp_path, text))
    assert any(problem.startswith("colour:") for problem in problems)
    assert any(problem.startswith("tracker.kind:") for problem in problems)
    assert any(problem.startswith("auth.mode:") for problem in problems)
    assert any(problem.startswith("manifest:") for problem in problems)


def test_daily_budget_is_off_unless_set(tmp_path: Path) -> None:
    """Without `daily_budget_usd` there is no daily cap."""
    assert load_config(_write(tmp_path), {}).daily_budget_usd is None


@pytest.mark.parametrize("value", ["25", "12.5", '"40"'])
def test_daily_budget_accepts_numbers_and_numeric_strings(tmp_path: Path, value: str) -> None:
    """The daily budget may be a TOML number or a numeric string."""
    config = load_config(_write(tmp_path, f"daily_budget_usd = {value}\n" + VALID), {})
    assert config.daily_budget_usd == float(value.strip('"'))


def test_daily_budget_can_be_overridden_from_the_environment(tmp_path: Path) -> None:
    """`OMNISSIAH_DAILY_BUDGET_USD` overrides the file."""
    environ = {override_variable("daily_budget_usd"): "7.5"}
    config = load_config(_write(tmp_path, "daily_budget_usd = 25\n" + VALID), environ)
    assert config.daily_budget_usd == 7.5


@pytest.mark.parametrize("value", ["0", "-3", '"lots"', '"nan"', '"inf"', "true"])
def test_rejects_a_daily_budget_that_is_not_a_positive_number(tmp_path: Path, value: str) -> None:
    """Zero, negative, non-numeric and non-finite budgets are reported."""
    problems = _problems(_write(tmp_path, f"daily_budget_usd = {value}\n" + VALID))
    assert any(problem.startswith("daily_budget_usd:") for problem in problems)


@pytest.mark.parametrize(
    ("key", "value", "problem"),
    [
        (
            "manifest",
            "~no-such-user-omnissiah/m.yaml",
            "names a home directory that cannot be found",
        ),
        ("data_dir", "~no-such-user-omnissiah", "names a home directory that cannot be found"),
        ("manifest", "a\\u0000b.yaml", "must not contain a NUL character"),
    ],
)
def test_rejects_a_path_that_cannot_be_used(
    tmp_path: Path, key: str, value: str, problem: str
) -> None:
    """An unknown `~user` or a NUL byte in a path is a problem, not a crash."""
    settings = {"manifest": "manifest.yaml", "data_dir": "data", key: value}
    head = "".join(f'{name} = "{setting}"\n' for name, setting in settings.items())
    text = head + '[tracker]\nkind = "standupless"\n'
    assert _problems(_write(tmp_path, text)) == (f"{key}: {problem}",)


def test_rejects_bad_credential_env_name(tmp_path: Path) -> None:
    """`tracker.credential_env` must be a variable name, not a token value."""
    text = VALID + f'credential_env = "{SENTINEL}"\n'
    problems = _problems(_write(tmp_path, text))
    assert any(problem.startswith("tracker.credential_env:") for problem in problems)
    assert all(SENTINEL not in problem for problem in problems)


def test_missing_and_malformed_files(tmp_path: Path) -> None:
    """A missing file and invalid TOML are both reported as config errors."""
    assert "not found" in _problems(tmp_path / "absent.toml")[0]
    assert "not valid TOML" in _problems(_write(tmp_path, "manifest = ["))[0]


def test_oauth_token_prefers_keychain(tmp_path: Path) -> None:
    """The OAuth token comes from the keychain before the environment."""
    config = load_config(_write(tmp_path), {})
    credentials = resolve_credentials(config, {OAUTH_VAR: "from-env"}, STORED)
    assert credentials.claude_oauth_source is TokenSource.KEYCHAIN
    assert credentials.claude_oauth_token is not None
    assert credentials.claude_oauth_token.reveal() == SENTINEL


def test_oauth_token_falls_back_to_environment(tmp_path: Path) -> None:
    """Without a keychain entry the OAuth token comes from the environment."""
    config = load_config(_write(tmp_path), {})
    credentials = resolve_credentials(config, {OAUTH_VAR: SENTINEL}, InMemoryKeychain())
    assert credentials.claude_oauth_source is TokenSource.ENVIRONMENT
    assert credentials.claude_oauth_token is not None
    assert credentials.claude_oauth_token.reveal() == SENTINEL


def test_secrets_are_redacted(tmp_path: Path) -> None:
    """Neither the secret nor the credentials holding it show the value in repr or str."""
    config = load_config(_write(tmp_path), {})
    credentials = resolve_credentials(config, TRACKER_ENV, STORED)
    secret = Secret(SENTINEL)
    renderings = [repr(secret), str(secret), f"{secret}", f"{secret!r}"]
    renderings += [repr(credentials), str(credentials), repr(config), str(config)]
    assert all(SENTINEL not in rendering for rendering in renderings)
    assert all("tracker-value" not in rendering for rendering in renderings)


def test_check_reports_missing_manifest_and_credentials(tmp_path: Path) -> None:
    """The checks flag a missing manifest and each missing credential."""
    config = load_config(_write(tmp_path, manifest=False), {})
    problems = check(config, {}, resolve_credentials(config, {}, InMemoryKeychain()))
    assert any("does not exist" in problem for problem in problems)
    assert any("STANDUPLESS_API_TOKEN" in problem for problem in problems)
    assert any("claude setup-token" in problem for problem in problems)


def test_check_rejects_empty_manifest(tmp_path: Path) -> None:
    """An empty manifest file fails the check."""
    path = _write(tmp_path, manifest=False)
    (tmp_path / "manifest.yaml").write_text("  \n")
    config = load_config(path, {})
    problems = check(config, TRACKER_ENV, resolve_credentials(config, TRACKER_ENV, STORED))
    assert problems == [f"manifest: {tmp_path / 'manifest.yaml'}: manifest: the document is empty"]


def test_check_reports_every_manifest_problem(tmp_path: Path) -> None:
    """An invalid manifest is fully validated and every problem is reported."""
    path = _write(tmp_path, manifest=False)
    text = MANIFEST.replace("claude-opus-5-5", "gpt-5").replace("propose", "yolo")
    (tmp_path / "manifest.yaml").write_text(text.replace("version: 1", "version: 2"))
    config = load_config(path, {})
    problems = check(config, TRACKER_ENV, resolve_credentials(config, TRACKER_ENV, STORED))
    assert len(problems) == 3
    assert all(problem.startswith("manifest: ") for problem in problems)
    assert any("scopes[0].model" in problem for problem in problems)
    assert any("scopes[0].autonomy" in problem for problem in problems)
    assert any(": version: " in problem for problem in problems)


def test_cli_config_check_lists_manifest_problems(tmp_path: Path) -> None:
    """`omnissiah config check` prints every manifest problem and exits non-zero."""
    path = _write(tmp_path, manifest=False)
    (tmp_path / "manifest.yaml").write_text(MANIFEST.replace("claude-opus-5-5", "gpt-5"))
    env = {**NULL_KEYRING, **TRACKER_ENV, OAUTH_VAR: SENTINEL}
    result = CliRunner().invoke(app, ["config", "check", "--config", str(path)], env=env)
    assert result.exit_code == 1
    assert "scopes[0].model" in result.output


@pytest.mark.parametrize(
    ("mode", "missing"),
    [("api_key", "ANTHROPIC_API_KEY"), ("bedrock", "AWS_REGION")],
)
def test_check_names_credential_per_mode(tmp_path: Path, mode: str, missing: str) -> None:
    """The alternative auth modes each ask for their own credential."""
    config = load_config(_write(tmp_path), _mode(mode))
    problems = check(config, TRACKER_ENV, resolve_credentials(config, TRACKER_ENV, STORED))
    assert len(problems) == 1
    assert missing in problems[0]


def test_runtime_env_carries_oauth_token_and_blanks_the_rest(tmp_path: Path) -> None:
    """In OAuth mode the runtime gets the token, and a stray API key is blanked."""
    config = load_config(_write(tmp_path), {})
    environ = {"ANTHROPIC_API_KEY": "stray"}
    env = runtime_env(config, environ, resolve_credentials(config, environ, STORED))
    assert env[OAUTH_VAR] == SENTINEL
    assert env["ANTHROPIC_API_KEY"] == ""
    assert env["CLAUDE_CODE_USE_BEDROCK"] == ""


def test_runtime_env_for_bedrock(tmp_path: Path) -> None:
    """Bedrock mode turns Bedrock on, takes the region from the config and blanks the token."""
    text = VALID + '[auth]\nmode = "bedrock"\naws_region = "us-west-2"\n'
    config = load_config(_write(tmp_path, text), {})
    environ = {OAUTH_VAR: SENTINEL}
    env = runtime_env(config, environ, resolve_credentials(config, environ, STORED))
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert env["AWS_REGION"] == "us-west-2"
    assert env[OAUTH_VAR] == ""


def test_cli_config_check_reports_token_without_printing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`omnissiah config check` passes, says where the token was found and never prints it."""
    _use_backend(monkeypatch, StoredBackend({("omnissiah", "claude-oauth-token"): SENTINEL}))
    path = _write(tmp_path)
    result = CliRunner().invoke(
        app, ["config", "check", "--config", str(path)], env={**TRACKER_ENV, OAUTH_VAR: ""}
    )
    assert result.exit_code == 0, result.output
    assert "config ok" in result.output
    assert "token found in keychain" in result.output
    assert SENTINEL not in result.output
    assert "tracker-value" not in result.output


def test_cli_config_check_uses_environment_token(tmp_path: Path) -> None:
    """With no keychain the CLI finds the token in the environment and does not print it."""
    path = _write(tmp_path)
    env = {**NULL_KEYRING, **TRACKER_ENV, OAUTH_VAR: SENTINEL}
    result = CliRunner().invoke(app, ["config", "check", "--config", str(path)], env=env)
    assert result.exit_code == 0, result.output
    assert "token found in environment" in result.output
    assert SENTINEL not in result.output


def test_cli_config_check_reports_linear_app_mode(tmp_path: Path) -> None:
    """The CLI names Linear's app mode and never prints the client secret."""
    path = _write(tmp_path, LINEAR_APP)
    env = {
        **NULL_KEYRING,
        OAUTH_VAR: "oauth-value",
        "LINEAR_CLIENT_ID": "client-1",
        "LINEAR_CLIENT_SECRET": SENTINEL,
    }
    result = CliRunner().invoke(app, ["config", "check", "--config", str(path)], env=env)
    assert result.exit_code == 0, result.output
    assert "tracker:  linear via app (token found in $LINEAR_CLIENT_SECRET)" in result.output
    assert SENTINEL not in result.output


def test_cli_config_check_reports_an_agent_identity_without_warning(tmp_path: Path) -> None:
    """An agent tracker identity is named and draws no warning."""
    path = _write(tmp_path)
    env = {**NULL_KEYRING, **TRACKER_ENV, OAUTH_VAR: SENTINEL}
    result = CliRunner().invoke(app, ["config", "check", "--config", str(path)], env=env)
    assert result.exit_code == 0, result.output
    assert "identity: Omnissiah (app)" in result.output
    assert "warning" not in result.output


def test_cli_config_check_flags_a_human_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tracker credential that acts as a human member is flagged, without failing the check."""
    monkeypatch.setattr(config_cli, "tracker_identity", _identity(PERSON))
    path = _write(tmp_path)
    env = {**NULL_KEYRING, **TRACKER_ENV, OAUTH_VAR: SENTINEL}
    result = CliRunner().invoke(app, ["config", "check", "--config", str(path)], env=env)
    assert result.exit_code == 0, result.output
    assert "identity: Tyler (human)" in result.output
    assert "warning: the standupless credential acts as 'Tyler' (u-tyler)" in result.output
    assert "human member" in result.output
    assert "tracker-value" not in result.output


def test_cli_config_check_fails_a_person_key_when_an_agent_is_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `tracker.require_agent`, a person's key fails the check and names its entry."""
    monkeypatch.setattr(config_cli, "tracker_identity", _identity(PERSON))
    path = _write(tmp_path, VALID + "require_agent = true\n")
    env = {**NULL_KEYRING, **TRACKER_ENV, OAUTH_VAR: SENTINEL}
    result = CliRunner().invoke(app, ["config", "check", "--config", str(path)], env=env)
    assert result.exit_code == 1, result.output
    assert "identity: Tyler (human)" in result.output
    assert "error: tracker.require_agent:" in result.output
    assert "omnissiah/standupless-api-token" in result.output
    assert "tracker-value" not in result.output


def test_cli_config_check_passes_an_agent_key_when_an_agent_is_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `tracker.require_agent`, an agent key passes the check."""
    monkeypatch.setattr(config_cli, "tracker_identity", _identity(AGENT))
    path = _write(tmp_path, VALID + "require_agent = true\n")
    env = {**NULL_KEYRING, **TRACKER_ENV, OAUTH_VAR: SENTINEL}
    result = CliRunner().invoke(app, ["config", "check", "--config", str(path)], env=env)
    assert result.exit_code == 0, result.output
    assert "identity: Omnissiah (app)" in result.output


def test_require_agent_defaults_off_and_parses_a_flag(tmp_path: Path) -> None:
    """`tracker.require_agent` is false unless set, and takes a TOML or override boolean."""
    assert load_config(_write(tmp_path), {}).tracker.require_agent is False
    config = load_config(_write(tmp_path, VALID + "require_agent = true\n"), {})
    assert config.tracker.require_agent is True
    override = {override_variable("tracker.require_agent"): "true"}
    assert load_config(_write(tmp_path), override).tracker.require_agent is True


def test_require_agent_rejects_a_non_boolean(tmp_path: Path) -> None:
    """`tracker.require_agent` must be true or false."""
    with pytest.raises(ConfigError) as raised:
        load_config(_write(tmp_path, VALID + "require_agent = 1\n"), {})
    assert "tracker.require_agent: must be true or false" in raised.value.problems


def test_cli_config_check_reports_an_unreachable_tracker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tracker that cannot be asked is reported, not treated as a config problem."""
    monkeypatch.setattr(config_cli, "tracker_identity", _identity(None))
    path = _write(tmp_path)
    env = {**NULL_KEYRING, **TRACKER_ENV, OAUTH_VAR: SENTINEL}
    result = CliRunner().invoke(app, ["config", "check", "--config", str(path)], env=env)
    assert result.exit_code == 0, result.output
    assert "identity: not checked (UpError)" in result.output


def test_cli_config_check_fails(tmp_path: Path) -> None:
    """`omnissiah config check` exits non-zero and lists problems."""
    path = _write(tmp_path, manifest=False)
    env = {**NULL_KEYRING, "STANDUPLESS_API_TOKEN": "", OAUTH_VAR: ""}
    result = CliRunner().invoke(app, ["config", "check", "--config", str(path)], env=env)
    assert result.exit_code == 1
    assert "does not exist" in result.output
    assert "claude setup-token" in result.output


def test_credentials_type_has_no_plain_fields() -> None:
    """Every credential field on `Credentials` holds a `Secret`, not a plain string."""
    credentials = Credentials(Secret(SENTINEL), TokenSource.ENVIRONMENT, Secret(SENTINEL))
    assert isinstance(credentials.claude_oauth_token, Secret)
    assert isinstance(credentials.tracker_token, Secret)


def test_load_reads_tracker_connection_and_github(tmp_path: Path) -> None:
    """The tracker connection and the GitHub table load, with the key file resolved."""
    text = VALID + 'api_url = "https://api.example"\nlinear_auth = "oauth"\n'
    text += '\n[github]\napp_id = "42"\napp_slug = "omni-bot"\nprivate_key_file = "app.pem"\n'
    config = load_config(_write(tmp_path, text), {})
    assert config.tracker.workspace_id == "ws-1"
    assert config.tracker.api_url == "https://api.example"
    assert config.tracker.linear_auth == "oauth"
    assert config.github is not None
    assert config.github.app_slug == "omni-bot"
    assert config.github.private_key_file == tmp_path / "app.pem"


LINEAR_APP = VALID.replace('kind = "standupless"', 'kind = "linear"') + 'linear_auth = "app"\n'


def test_linear_app_mode_reads_the_client_secret_by_default(tmp_path: Path) -> None:
    """App mode looks for the client secret, not an API key, unless told otherwise."""
    config = load_config(_write(tmp_path, LINEAR_APP), {})
    assert config.tracker.linear_auth is LinearAuth.APP
    assert config.tracker.credential_env == "LINEAR_CLIENT_SECRET"
    assert config.tracker.keychain_account == "linear-client-secret"


def test_linear_app_mode_resolves_the_client_id_and_secret(tmp_path: Path) -> None:
    """App mode finds the client ID beside the client secret and reports no problem."""
    config = load_config(_write(tmp_path, LINEAR_APP), {})
    environ = {"LINEAR_CLIENT_ID": "client-1", "LINEAR_CLIENT_SECRET": SENTINEL}
    credentials = resolve_credentials(config, environ, InMemoryKeychain())
    assert credentials.linear_client_id is not None
    assert credentials.linear_client_id.reveal() == "client-1"
    assert credentials.tracker_token is not None
    assert credentials.tracker_token.reveal() == SENTINEL
    assert not [problem for problem in check(config, environ, credentials) if "Linear" in problem]


def test_linear_app_mode_reports_a_missing_client_id_and_secret(tmp_path: Path) -> None:
    """Without either credential app mode names both, and where it looked."""
    config = load_config(_write(tmp_path, LINEAR_APP), {})
    problems = check(config, {}, resolve_credentials(config, {}, InMemoryKeychain()))
    assert any(
        "no Linear client ID" in problem and "LINEAR_CLIENT_ID" in problem for problem in problems
    )
    assert any(
        "no Linear client secret" in problem and "LINEAR_CLIENT_SECRET" in problem
        for problem in problems
    )


GITHUB = '\n[github]\napp_id = "42"\napp_slug = "omni-bot"\nprivate_key_file = "app.pem"\n'


def test_github_workspace_defaults_under_the_cache_directory(tmp_path: Path) -> None:
    """Without `github.workspace_dir`, clones go under `$XDG_CACHE_HOME/omnissiah/repos`."""
    environ = {"XDG_CACHE_HOME": str(tmp_path / "cache")}
    config = load_config(_write(tmp_path, VALID + GITHUB), environ)
    assert config.github is not None
    assert config.github.workspace_dir == tmp_path / "cache" / "omnissiah" / "repos"


def test_github_workspace_is_configurable(tmp_path: Path) -> None:
    """`github.workspace_dir` resolves against the config file's directory."""
    config = load_config(_write(tmp_path, VALID + GITHUB + 'workspace_dir = "repos"\n'), {})
    assert config.github is not None
    assert config.github.workspace_dir == tmp_path / "repos"


def test_github_trusts_no_extra_logins_by_default(tmp_path: Path) -> None:
    """Without `github.trusted_logins`, only the repo's owner, members and collaborators wake."""
    config = load_config(_write(tmp_path, VALID + GITHUB), {})
    assert config.github is not None
    assert config.github.trusted_logins == frozenset()


def test_github_trusted_logins_are_a_comma_separated_list(tmp_path: Path) -> None:
    """`github.trusted_logins` and its environment override split on commas."""
    text = VALID + GITHUB + 'trusted_logins = "ada, grace,,"\n'
    config = load_config(_write(tmp_path, text), {})
    assert config.github is not None
    assert config.github.trusted_logins == frozenset({"ada", "grace"})
    overridden = load_config(_write(tmp_path, text), {"OMNISSIAH_GITHUB_TRUSTED_LOGINS": "linus"})
    assert overridden.github is not None
    assert overridden.github.trusted_logins == frozenset({"linus"})


def test_github_workspace_must_lie_outside_the_data_directory(tmp_path: Path) -> None:
    """Verification checks cannot read the data directory, so worktrees may not live there."""
    text = VALID + GITHUB + 'workspace_dir = "data/repos"\n'
    with pytest.raises(ConfigError) as caught:
        load_config(_write(tmp_path, text), {})
    assert any(problem.startswith("github.workspace_dir") for problem in caught.value.problems)


def test_load_rejects_partial_github_table(tmp_path: Path) -> None:
    """A GitHub table missing a key names every missing key."""
    text = VALID + '\n[github]\napp_id = "42"\n'
    with pytest.raises(ConfigError) as caught:
        load_config(_write(tmp_path, text), {})
    assert any("github.app_slug" in problem for problem in caught.value.problems)
    assert any("github.private_key_file" in problem for problem in caught.value.problems)


def test_check_needs_workspace_and_key_file(tmp_path: Path) -> None:
    """A Standupless tracker needs a workspace, and the GitHub key file must exist."""
    text = VALID.replace('workspace_id = "ws-1"\n', "")
    text += '\n[github]\napp_id = "42"\napp_slug = "omni-bot"\nprivate_key_file = "app.pem"\n'
    config = load_config(_write(tmp_path, text), {})
    credentials = resolve_credentials(config, TRACKER_ENV, STORED)
    problems = check(config, TRACKER_ENV, credentials)
    assert any(problem.startswith("tracker.workspace_id") for problem in problems)
    assert any(problem.startswith("github.private_key_file") for problem in problems)


def test_tracker_token_prefers_keychain(tmp_path: Path) -> None:
    """The tracker token comes from the keychain before the environment."""
    config = load_config(_write(tmp_path), {})
    keychain = InMemoryKeychain({("omnissiah", "standupless-api-token"): "from-keychain"})
    credentials = resolve_credentials(config, TRACKER_ENV, keychain)
    assert credentials.tracker_token is not None
    assert credentials.tracker_token.reveal() == "from-keychain"
    assert credentials.tracker_source is TokenSource.KEYCHAIN


def test_tracker_token_falls_back_to_environment(tmp_path: Path) -> None:
    """With no keychain entry the tracker token comes from its variable."""
    config = load_config(_write(tmp_path), {})
    credentials = resolve_credentials(config, TRACKER_ENV, InMemoryKeychain())
    assert credentials.tracker_token is not None
    assert credentials.tracker_token.reveal() == "tracker-value"
    assert credentials.tracker_source is TokenSource.ENVIRONMENT


def test_tracker_keychain_account_is_configurable(tmp_path: Path) -> None:
    """`tracker.keychain_account` names the keychain entry, with a per-tracker default."""
    linear = VALID.replace('kind = "standupless"', 'kind = "linear"')
    assert load_config(_write(tmp_path, linear), {}).tracker.keychain_account == (
        "linear-api-token"
    )
    custom = VALID + 'keychain_account = "other"\n'
    config = load_config(_write(tmp_path, custom), {})
    keychain = InMemoryKeychain({("omnissiah", "other"): "custom-value"})
    credentials = resolve_credentials(config, {}, keychain)
    assert credentials.tracker_token is not None
    assert credentials.tracker_token.reveal() == "custom-value"


def test_check_refuses_a_key_file_others_can_read(tmp_path: Path) -> None:
    """A GitHub key file its group or other users can read fails the start-up check."""
    text = (
        VALID + '\n[github]\napp_id = "42"\napp_slug = "omni-bot"\nprivate_key_file = "app.pem"\n'
    )
    config = load_config(_write(tmp_path, text), {})
    key_file = tmp_path / "app.pem"
    key_file.write_text("key")
    key_file.chmod(0o644)
    credentials = resolve_credentials(config, TRACKER_ENV, STORED)
    problems = check(config, TRACKER_ENV, credentials)
    expected = (
        f"github.private_key_file: {key_file} is accessible by group or others "
        f"(mode 0644); run `chmod 600 {key_file}`"
    )
    assert expected in problems
    key_file.chmod(0o600)
    assert not any(
        problem.startswith("github.private_key_file")
        for problem in check(config, TRACKER_ENV, credentials)
    )


BUDGETED_MANIFEST = MANIFEST.replace(
    "    autonomy: propose\n", "    autonomy: propose\n    daily_budget_usd: 20\n"
)


def test_strict_scope_budgets_is_off_unless_set_true(tmp_path: Path) -> None:
    """`strict_scope_budgets` defaults to off and reads a TOML boolean."""
    assert load_config(_write(tmp_path), {}).strict_scope_budgets is False
    path = _write(tmp_path, "strict_scope_budgets = true\n" + VALID)
    assert load_config(path, {}).strict_scope_budgets is True


@pytest.mark.parametrize("value", ['"yes"', "1"])
def test_rejects_a_strict_scope_budgets_that_is_not_a_boolean(tmp_path: Path, value: str) -> None:
    """`strict_scope_budgets` must be true or false."""
    path = _write(tmp_path, f"strict_scope_budgets = {value}\n" + VALID)
    assert "strict_scope_budgets: must be true or false" in _problems(path)


def test_scope_budgets_over_the_ceiling_warn_unless_strict(tmp_path: Path) -> None:
    """Scope budgets past the ceiling are a warning by default and a check error when strict."""
    path = _write(tmp_path, "daily_budget_usd = 10\n" + VALID, manifest=False)
    (tmp_path / "manifest.yaml").write_text(BUDGETED_MANIFEST)
    config = load_config(path, {})
    manifest = load_manifest(config.manifest)
    assert manifest_problems(config) == []
    warning = (
        "scope daily budgets add up to $20.00, more than the global daily ceiling "
        "daily_budget_usd $10.00"
    )
    assert scope_budget_warnings(config, manifest) == [warning]
    path.write_text("strict_scope_budgets = true\ndaily_budget_usd = 10\n" + VALID)
    strict = load_config(path, {})
    assert scope_budget_warnings(strict, manifest) == []
    problems = manifest_problems(strict)
    assert len(problems) == 1
    assert problems[0].startswith("manifest: scope daily budgets add up to $20.00")


def _lines(output: str, needle: str) -> Sequence[str]:
    """Pick the output lines that contain a needle.

    Args:
        output: The command's output.
        needle: The text to look for.

    Returns:
        Every matching line.
    """
    return [line for line in output.splitlines() if needle in line]


def test_cli_config_check_names_each_missing_standupless_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key that lacks scopes the adapter reads with fails the check, naming each one."""
    missing = frozenset({"projects:read", "notifications:read"})
    monkeypatch.setattr(config_cli, "probe_scopes", _scopes(missing))
    path = _write(tmp_path)
    env = {**NULL_KEYRING, **TRACKER_ENV, OAUTH_VAR: SENTINEL}
    result = CliRunner().invoke(app, ["config", "check", "--config", str(path)], env=env)
    assert result.exit_code == 1
    for scope in missing:
        assert (
            len(_lines(result.output, f"error: tracker: the Standupless key lacks the {scope}"))
            == 1
        )
    assert "lacks the teams:read" not in result.output
    assert "tracker-value" not in result.output


def test_cli_config_check_lists_granted_and_unprobed_scopes(tmp_path: Path) -> None:
    """A key with every read scope passes, and the write scopes are named as not probed."""
    path = _write(tmp_path)
    env = {**NULL_KEYRING, **TRACKER_ENV, OAUTH_VAR: SENTINEL}
    result = CliRunner().invoke(app, ["config", "check", "--config", str(path)], env=env)
    assert result.exit_code == 0, result.output
    assert "issues:read, projects:read, teams:read, members:read, notifications:read granted" in (
        result.output
    )
    assert "issues:write, comments:write, projects:write needed too, not probed" in result.output


def test_cli_config_check_announces_each_keychain_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every keychain read is announced on stderr before it happens, naming the item."""
    _use_backend(monkeypatch, StoredBackend({("omnissiah", "claude-oauth-token"): SENTINEL}))
    path = _write(tmp_path)
    result = CliRunner().invoke(
        app, ["config", "check", "--config", str(path)], env={**TRACKER_ENV, OAUTH_VAR: ""}
    )
    assert result.exit_code == 0, result.output
    assert "reading omnissiah/claude-oauth-token from the keychain\u2026" in result.stderr
    assert "reading omnissiah/standupless-api-token from the keychain\u2026" in result.stderr
    assert SENTINEL not in result.output


def test_cli_config_check_reports_an_unloadable_keyring_backend_in_one_line(
    tmp_path: Path,
) -> None:
    """A backend that cannot be imported fails the check with one line naming where it came from."""
    path = _write(tmp_path)
    env = {
        "PYTHON_KEYRING_BACKEND": "keyrings.missing.Backend",
        **TRACKER_ENV,
        OAUTH_VAR: SENTINEL,
    }
    result = CliRunner().invoke(app, ["config", "check", "--config", str(path)], env=env)
    assert result.exit_code == 1
    errors = _lines(result.output, "error:")
    assert len(errors) == 1
    assert "$PYTHON_KEYRING_BACKEND backend keyrings.missing.Backend cannot be loaded" in errors[0]
    assert "Traceback" not in result.output


def test_cli_config_check_reports_unchecked_scopes_without_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe that cannot tell is reported as not checked, and does not fail the check."""

    async def unreachable(*_: object, **__: object) -> list[ScopeResult]:
        """Answer every probe as unchecked.

        Returns:
            One unchecked result per probe.
        """
        return [
            ScopeResult(probe, ScopeVerdict.UNCHECKED, "ConnectError")
            for probe in STANDUPLESS_SCOPE_PROBES
        ]

    monkeypatch.setattr(config_cli, "probe_scopes", unreachable)
    path = _write(tmp_path)
    env = {**NULL_KEYRING, **TRACKER_ENV, OAUTH_VAR: SENTINEL}
    result = CliRunner().invoke(app, ["config", "check", "--config", str(path)], env=env)
    assert result.exit_code == 0, result.output
    assert "scopes:   none granted" in result.output
    assert "not checked: issues:read (ConnectError)" in result.output
