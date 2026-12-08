from __future__ import annotations

import typer

app = typer.Typer(name="omnissiah", no_args_is_help=True, add_completion=False)


def _not_implemented(command: str) -> None:
    typer.echo(f"{command}: not implemented", err=True)
    raise typer.Exit(code=2)


@app.command()
def up() -> None:
    _not_implemented("up")


@app.command()
def status() -> None:
    _not_implemented("status")


@app.command()
def wake(agent: str) -> None:
    _not_implemented(f"wake {agent}")


@app.command()
def attach(agent: str) -> None:
    _not_implemented(f"attach {agent}")


@app.command()
def logs(agent: str) -> None:
    _not_implemented(f"logs {agent}")


def main() -> None:
    app()
