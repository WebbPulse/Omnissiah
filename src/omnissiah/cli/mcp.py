"""The `omnissiah mcp` command, which serves the operator controls to Claude Code."""

from __future__ import annotations

from pathlib import Path  # noqa: TC003
from typing import Annotated

import typer

from omnissiah.cli.config import CONFIG_OPTION_HELP
from omnissiah.mcp import LocalBackend, build_server
from omnissiah.mcp.cloud import CloudBackend

MCP_HELP = (
    "Serve the operator controls (status, wake, pause, resume, autonomy, logs, attach, "
    "config check, plan) as an MCP server over stdio, for an interactive Claude Code. "
    "Register it with `claude mcp add omnissiah -- omnissiah mcp`. With `--cloud`, drive "
    "a cloud deployment described by a deployment file instead of the local install."
)
CLOUD_OPTION_HELP = (
    "A cloud deployment file (TOML): drive that deployment's org instead of the local install."
)


def mcp_command(
    config: Annotated[Path | None, typer.Option("--config", "-c", help=CONFIG_OPTION_HELP)] = None,
    cloud: Annotated[Path | None, typer.Option("--cloud", help=CLOUD_OPTION_HELP)] = None,
) -> None:
    """Run the MCP server over stdio until the client disconnects.

    Args:
        config: The local config file, if not the default.
        cloud: A cloud deployment file, to drive that deployment instead.

    Raises:
        BadParameter: If both a local config and a cloud deployment are given.
    """
    if cloud is not None and config is not None:
        msg = "--config and --cloud pick different deployments; give one"
        raise typer.BadParameter(msg)
    backend = LocalBackend(config) if cloud is None else CloudBackend(cloud)
    build_server(backend).run("stdio")
