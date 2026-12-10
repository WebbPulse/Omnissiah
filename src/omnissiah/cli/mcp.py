"""The `omnissiah mcp` command, which serves the operator controls to Claude Code."""

from __future__ import annotations

from pathlib import Path  # noqa: TC003
from typing import Annotated

import typer

from omnissiah.cli.config import CONFIG_OPTION_HELP
from omnissiah.mcp import LocalBackend, build_server

MCP_HELP = (
    "Serve the operator controls (status, wake, pause, resume, autonomy, logs, attach, "
    "config check, plan) as an MCP server over stdio, for an interactive Claude Code. "
    "Register it with `claude mcp add omnissiah -- omnissiah mcp`."
)


def mcp_command(
    config: Annotated[Path | None, typer.Option("--config", "-c", help=CONFIG_OPTION_HELP)] = None,
) -> None:
    """Run the MCP server over stdio until the client disconnects.

    Args:
        config: The config file, if not the default.
    """
    build_server(LocalBackend(config)).run("stdio")
