"""The `omnissiah manifest` command group."""

from __future__ import annotations

from pathlib import Path  # noqa: TC003
from typing import Annotated

import typer

from omnissiah.core.manifest import schema_text

manifest_app = typer.Typer(name="manifest", no_args_is_help=True, add_completion=False)

SCHEMA_HELP = "Print the manifest's JSON Schema, or write it to a file."
OUTPUT_OPTION_HELP = "Write the schema to this file instead of standard output."


@manifest_app.command(name="schema", help=SCHEMA_HELP)
def schema_command(
    output: Annotated[Path | None, typer.Option("--output", "-o", help=OUTPUT_OPTION_HELP)] = None,
) -> None:
    """Export the published JSON Schema for the scope manifest.

    Args:
        output: The file to write, if not standard output.
    """
    text = schema_text()
    if output is None:
        typer.echo(text, nl=False)
    else:
        output.write_text(text, encoding="utf-8")
