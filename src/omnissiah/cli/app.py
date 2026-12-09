"""The Omnissiah Typer application and its commands."""

from __future__ import annotations

import typer

from omnissiah.cli.config import config_app
from omnissiah.cli.manifest import manifest_app

app = typer.Typer(name="omnissiah", no_args_is_help=True, add_completion=False)
app.add_typer(config_app, help="Inspect and validate the local configuration.")
app.add_typer(manifest_app, help="Work with the scope manifest format.")

NOT_IMPLEMENTED_HELP = "Not implemented yet."


def _not_implemented(command: str) -> None:
    """Report that a command is not implemented and exit.

    Args:
        command: The command line to name in the message.

    Raises:
        typer.Exit: Always, with exit code 2.
    """
    typer.echo(f"{command}: not implemented", err=True)
    raise typer.Exit(code=2)


@app.command(help=NOT_IMPLEMENTED_HELP)
def up() -> None:
    """Stub for the `up` command.

    Raises:
        typer.Exit: Always, with exit code 2.
    """
    _not_implemented("up")


@app.command(help=NOT_IMPLEMENTED_HELP)
def status() -> None:
    """Stub for the `status` command.

    Raises:
        typer.Exit: Always, with exit code 2.
    """
    _not_implemented("status")


@app.command(help=NOT_IMPLEMENTED_HELP)
def wake(agent: str) -> None:
    """Stub for the `wake` command.

    Args:
        agent: The agent to wake.

    Raises:
        typer.Exit: Always, with exit code 2.
    """
    _not_implemented(f"wake {agent}")


@app.command(help=NOT_IMPLEMENTED_HELP)
def attach(agent: str) -> None:
    """Stub for the `attach` command.

    Args:
        agent: The agent to attach to.

    Raises:
        typer.Exit: Always, with exit code 2.
    """
    _not_implemented(f"attach {agent}")


@app.command(help=NOT_IMPLEMENTED_HELP)
def logs(agent: str) -> None:
    """Stub for the `logs` command.

    Args:
        agent: The agent whose logs to show.

    Raises:
        typer.Exit: Always, with exit code 2.
    """
    _not_implemented(f"logs {agent}")


def main() -> None:
    """Run the Omnissiah CLI."""
    app()
