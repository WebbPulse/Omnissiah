"""The `omnissiah ui` command, which serves the local config API and UI on loopback."""

import webbrowser
from pathlib import Path
from typing import Annotated

import typer

from omnissiah.cli.config import CONFIG_OPTION_HELP
from omnissiah.cli.frontend import FrontendBuildError, ensure_ui_bundle
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.http import (
    NotLoopbackError,
    bind_loopback,
    create_app,
    new_token,
    serve,
    session_url,
)

UI_HELP = (
    "Serve the local config UI and its JSON API on 127.0.0.1 until Ctrl-C, and open it in "
    "the browser. The printed URL carries a session token that is new on every launch. Runs "
    "alongside `up` or without it: both read and write the same config and state."
)
PORT_OPTION_HELP = "The port to listen on; 0 picks a free one."
HOST_OPTION_HELP = "The loopback address to listen on: 127.0.0.1 or ::1. Nothing else is allowed."
NO_OPEN_OPTION_HELP = "Print the URL without opening a browser."
NO_BUILD_OPTION_HELP = (
    "From a source checkout, serve whatever UI bundle exists instead of building a missing "
    "or stale one first."
)


def ui_command(
    *,
    port: Annotated[int, typer.Option("--port", "-p", min=0, max=65535, help=PORT_OPTION_HELP)] = 0,
    host: Annotated[str, typer.Option("--host", help=HOST_OPTION_HELP)] = "127.0.0.1",
    no_open: Annotated[bool, typer.Option("--no-open", help=NO_OPEN_OPTION_HELP)] = False,
    no_build: Annotated[bool, typer.Option("--no-build", help=NO_BUILD_OPTION_HELP)] = False,
    config: Annotated[Path | None, typer.Option("--config", "-c", help=CONFIG_OPTION_HELP)] = None,
) -> None:
    """Serve the local UI until interrupted.

    Args:
        port: The port, or 0 for any free one.
        host: The loopback address to listen on.
        no_open: Whether to skip opening a browser.
        no_build: Whether to skip building a missing or stale bundle from source.
        config: The local config file, if not the default.

    Raises:
        BadParameter: If `host` is not a loopback address.
        Exit: With exit code 1 if the port cannot be bound or the UI cannot be built.
    """
    try:
        sock = bind_loopback(host, port)
    except NotLoopbackError as error:
        raise typer.BadParameter(str(error), param_hint="--host") from None
    except OSError as error:
        typer.echo(f"Cannot listen on {host} port {port}: {error.strerror}", err=True)
        raise typer.Exit(code=1) from None
    if not no_build:
        try:
            ensure_ui_bundle(echo=lambda line: typer.echo(line, err=True))
        except FrontendBuildError as error:
            sock.close()
            typer.echo(str(error), err=True)
            raise typer.Exit(code=1) from None
    bound_port: int = sock.getsockname()[1]
    token = new_token()
    app = create_app(LocalConfigService(config), token=token, port=bound_port)
    url = session_url(host, bound_port, token)
    typer.echo(f"Omnissiah UI: {url}")
    typer.echo("This link is the session's only credential; it changes on every launch.")
    typer.echo("Press Ctrl-C to stop.")
    if not no_open:
        webbrowser.open(url)
    try:
        serve(app, sock)
    finally:
        sock.close()
