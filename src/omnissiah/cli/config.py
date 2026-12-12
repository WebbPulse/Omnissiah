"""The `omnissiah config` command group."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path  # noqa: TC003
from typing import TYPE_CHECKING, Annotated

import httpx
import typer

from omnissiah.adapters.linear import LinearError
from omnissiah.adapters.standupless import StanduplessError
from omnissiah.core.events import human_identity_warning
from omnissiah.local.app import (
    UpError,
    agent_identity_problem,
    standupless_config,
    tracker_credentials,
    tracker_identity,
)
from omnissiah.local.config import (
    ConfigError,
    Keychain,
    SystemKeychain,
    TokenSource,
    TrackerKind,
    check,
    load_config,
    override_variable,
    resolve_credentials,
)
from omnissiah.local.config_service import DAILY_BUDGET_KEY, LocalConfigService
from omnissiah.local.standupless_scopes import (
    UNPROBED_WRITE_SCOPES,
    ScopeVerdict,
    missing_scope_problems,
    probe_scopes,
)

if TYPE_CHECKING:
    from omnissiah.local.config import LocalConfig, Secret

config_app = typer.Typer(name="config", no_args_is_help=True, add_completion=False)
set_app = typer.Typer(name="set", no_args_is_help=True, add_completion=False)

CHECK_HELP = (
    "Validate the local config, the manifest it names and the credentials it needs, probe "
    "every Standupless scope the tracker key needs, and warn when the tracker credential "
    "acts as a human member, or fail when `tracker.require_agent` is set."
)
CONFIG_OPTION_HELP = (
    "Config file. Defaults to $OMNISSIAH_CONFIG, then ~/.config/omnissiah/config.toml."
)
SET_HELP = "Change a setting in the config file, keeping the rest of the file as it is."
DAILY_BUDGET_HELP = (
    "Set the global daily spending cap across every SME, in US dollars, or `off` to remove "
    "it. The file is checked before it is replaced, and an invalid value leaves it untouched."
)
CAP_OFF = "off"

config_app.add_typer(set_app, help=SET_HELP)


def _fail(problems: tuple[str, ...] | list[str]) -> None:
    """Print every problem and exit.

    Args:
        problems: The problems to print, one per line.

    Raises:
        typer.Exit: Always, with exit code 1.
    """
    for problem in problems:
        typer.echo(f"error: {problem}", err=True)
    raise typer.Exit(code=1)


@config_app.command(name="check", help=CHECK_HELP)
def check_command(
    config: Annotated[Path | None, typer.Option("--config", "-c", help=CONFIG_OPTION_HELP)] = None,
) -> None:
    """Validate the local config, the manifest and the credentials, without printing secrets.

    Args:
        config: The config file, if not the default.

    Raises:
        typer.Exit: With exit code 1 if any problem is found.
    """
    try:
        loaded = load_config(config, os.environ)
    except ConfigError as error:
        _fail(error.problems)
        return
    keychain = SystemKeychain()
    try:
        credentials = resolve_credentials(loaded, os.environ, keychain)
    except ConfigError as error:
        _fail(error.problems)
        return
    problems = check(loaded, os.environ, credentials)
    if problems:
        _fail(problems)
    oauth = (
        f", token found in {credentials.claude_oauth_source}"
        if credentials.claude_oauth_source
        else ""
    )
    typer.echo(f"config ok: {loaded.source}")
    tracker_source = (
        f"${loaded.tracker.credential_env}"
        if credentials.tracker_source is TokenSource.ENVIRONMENT
        else "keychain"
    )
    tracker_mode = (
        f" via {loaded.tracker.linear_auth}" if loaded.tracker.kind is TrackerKind.LINEAR else ""
    )
    typer.echo(f"  tracker:  {loaded.tracker.kind}{tracker_mode} (token found in {tracker_source})")
    typer.echo(f"  auth:     {loaded.auth.mode}{oauth}")
    typer.echo(f"  manifest: {loaded.manifest}")
    typer.echo(f"  data_dir: {loaded.data_dir}")
    _report_identity(loaded, keychain)
    if loaded.tracker.kind is TrackerKind.STANDUPLESS and credentials.tracker_token is not None:
        _report_scopes(loaded, credentials.tracker_token)


def _report_scopes(loaded: LocalConfig, token: Secret) -> None:
    """Probe each Standupless scope the adapter reads with, and fail on any the key lacks.

    A probe that cannot tell is reported, not treated as a config problem.

    Args:
        loaded: The validated local configuration, with a Standupless tracker.
        token: The Standupless key.

    Raises:
        typer.Exit: With exit code 1 if the key lacks a scope the adapter needs.
    """
    target = standupless_config(loaded)
    results = asyncio.run(
        probe_scopes(
            target.api_url,
            target.workspace_id,
            token,
            timeout_seconds=target.timeout_seconds,
        )
    )
    granted = [r.probe.scope for r in results if r.verdict is ScopeVerdict.GRANTED]
    unchecked = [
        f"{r.probe.scope} ({r.detail})" for r in results if r.verdict is ScopeVerdict.UNCHECKED
    ]
    typer.echo(f"  scopes:   {', '.join(granted) or 'none'} granted")
    if unchecked:
        typer.echo(f"  scopes:   not checked: {', '.join(unchecked)}")
    typer.echo(f"  scopes:   {', '.join(UNPROBED_WRITE_SCOPES)} needed too, not probed (writes)")
    problems = missing_scope_problems(results)
    if problems:
        _fail(problems)


def _report_identity(loaded: LocalConfig, keychain: Keychain) -> None:
    """Print who the tracker credential acts as, and warn when it is a human member.

    A tracker that cannot be reached is reported, not treated as a config problem.

    Args:
        loaded: The validated local configuration.
        keychain: The keychain the tracker token is read from.

    Raises:
        typer.Exit: With exit code 1 if the config requires an agent and the credential
            acts as a person.
    """
    credentials = tracker_credentials(loaded, os.environ, keychain)
    try:
        me = asyncio.run(tracker_identity(loaded, credentials))
    except (UpError, StanduplessError, LinearError, httpx.HTTPError, KeyError) as error:
        typer.echo(f"  identity: not checked ({type(error).__name__})")
        return
    typer.echo(f"  identity: {me.name} ({me.kind})")
    problem = agent_identity_problem(loaded, me)
    if problem is not None:
        _fail([problem])
    warning = human_identity_warning(me, loaded.tracker.kind)
    if warning is not None:
        typer.echo(f"warning: {warning}", err=True)


@set_app.command(name="daily-budget", help=DAILY_BUDGET_HELP)
def set_daily_budget(
    usd: Annotated[str, typer.Argument(help="The cap in US dollars, or `off`.")],
    config: Annotated[Path | None, typer.Option("--config", "-c", help=CONFIG_OPTION_HELP)] = None,
) -> None:
    """Set or remove the global daily cap in the config file.

    Args:
        usd: The cap in US dollars, or `off`.
        config: The config file, if not the default.

    Raises:
        typer.Exit: With exit code 1 if the value or the resulting config is invalid.
    """
    service = LocalConfigService(config, os.environ)
    value: float | None = None
    if usd != CAP_OFF:
        try:
            value = float(usd)
        except ValueError:
            _fail([f"{DAILY_BUDGET_KEY}: must be a positive number of US dollars or {CAP_OFF}"])
    try:
        cap = service.set_global_cap(value)
    except ConfigError as error:
        _fail(error.problems)
        return
    if value is None:
        typer.echo(f"Removed {DAILY_BUDGET_KEY} from {service.config_path}.")
    else:
        typer.echo(f"{DAILY_BUDGET_KEY} = {value} in {service.config_path}.")
    if cap.source == "environment":
        typer.echo(
            f"warning: ${override_variable(DAILY_BUDGET_KEY)} overrides the file; "
            f"the cap in force is {cap.daily_budget_usd}",
            err=True,
        )
