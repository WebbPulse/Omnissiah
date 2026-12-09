"""The `omnissiah config` command group."""

from __future__ import annotations

import os
from pathlib import Path  # noqa: TC003
from typing import Annotated

import typer

from omnissiah.local.config import (
    ConfigError,
    SystemKeychain,
    TokenSource,
    TrackerKind,
    check,
    load_config,
    resolve_credentials,
)

config_app = typer.Typer(name="config", no_args_is_help=True, add_completion=False)

CHECK_HELP = "Validate the local config, the manifest it names and the credentials it needs."
CONFIG_OPTION_HELP = (
    "Config file. Defaults to $OMNISSIAH_CONFIG, then ~/.config/omnissiah/config.toml."
)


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
    credentials = resolve_credentials(loaded, os.environ, SystemKeychain())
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
