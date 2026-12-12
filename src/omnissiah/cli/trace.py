"""The `omnissiah trace` command: a timeline of what the local deployment did, or its errors."""

from __future__ import annotations

import asyncio
import os
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path  # noqa: TC003
from typing import Annotated, NoReturn

import typer

from omnissiah.cli.config import CONFIG_OPTION_HELP
from omnissiah.local.audit_store import AuditReader
from omnissiah.local.chat_store import SqliteChatStore
from omnissiah.local.config import ConfigError, load_config
from omnissiah.local.delegation_store import SqliteDelegationStore
from omnissiah.local.journal_store import JournalReader
from omnissiah.local.trace import (
    TraceSources,
    errors,
    format_errors,
    format_trace,
    parse_since,
    trace,
)

TRACE_HELP = (
    "Print one time-ordered timeline for a chat thread ID, a tracker issue key (OMNI-123) "
    "or an SME's agent ID: chat messages, delegations opened and answered, wakes queued and "
    "claimed, turns started and settled with outcome and cost, tool calls with failures "
    "marked !!, subagents and pull requests. A thread's trace follows its delegations into "
    "the downstream SMEs' turns. With --errors, group the failed tool calls instead."
)
TARGET_HELP = "A chat thread ID, an issue key such as OMNI-123, or an SME's agent ID."
ERRORS_HELP = "Group failed tool calls by tool and error message instead of tracing a target."
SINCE_HELP = "Only steps within this window, such as 30m, 1h or 2d. --errors defaults to 1h."
JSON_HELP = "Print JSON instead of text."
ERRORS_WINDOW = "1h"


def _fail(message: str) -> NoReturn:
    """Print an error and exit.

    Args:
        message: The error.

    Raises:
        typer.Exit: Always, with exit code 1.
    """
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(code=1)


def _data_dir(config: Path | None) -> Path:
    """Find the local data directory the config names.

    Args:
        config: The config file, if not the default.

    Returns:
        The data directory.

    Raises:
        typer.Exit: With exit code 1 if the config is invalid.
    """
    try:
        return load_config(config, os.environ).data_dir
    except ConfigError as error:
        for problem in error.problems:
            typer.echo(f"error: {problem}", err=True)
        raise typer.Exit(code=1) from None


def _window(text: str) -> timedelta:
    """Read a window such as `1h`, exiting if it cannot be read.

    Args:
        text: The window.

    Returns:
        The window.
    """
    try:
        return parse_since(text)
    except ValueError as error:
        _fail(str(error))


def _print_errors(data_dir: Path, since: datetime, *, as_json: bool) -> None:
    """Print the grouped failed tool calls.

    Args:
        data_dir: The local data directory.
        since: The start of the window.
        as_json: Print JSON instead of text.
    """
    report = asyncio.run(errors(AuditReader(data_dir), since))
    if as_json:
        typer.echo(report.model_dump_json(indent=2))
        return
    for line in format_errors(report):
        typer.echo(line)


def _print_trace(data_dir: Path, target: str, since: datetime | None, *, as_json: bool) -> None:
    """Print a target's timeline.

    Args:
        data_dir: The local data directory.
        target: A chat thread ID, an issue key or an SME's agent ID.
        since: Keep only steps at or after this time, if given.
        as_json: Print JSON instead of text.
    """
    with ExitStack() as stack:
        chat = SqliteChatStore(data_dir, read_only=True)
        stack.callback(chat.close)
        delegations = SqliteDelegationStore(data_dir, read_only=True)
        stack.callback(delegations.close)
        sources = TraceSources(
            chat=chat,
            delegations=delegations,
            journal=JournalReader(data_dir),
            audit=AuditReader(data_dir),
        )
        result = asyncio.run(trace(sources, target, since=since))
    if as_json:
        typer.echo(result.model_dump_json(indent=2))
        return
    for line in format_trace(result):
        typer.echo(line)


def trace_command(
    target: Annotated[str | None, typer.Argument(help=TARGET_HELP)] = None,
    config: Annotated[Path | None, typer.Option("--config", "-c", help=CONFIG_OPTION_HELP)] = None,
    *,
    errors_only: Annotated[bool, typer.Option("--errors", help=ERRORS_HELP)] = False,
    since: Annotated[str | None, typer.Option("--since", help=SINCE_HELP)] = None,
    as_json: Annotated[bool, typer.Option("--json", help=JSON_HELP)] = False,
) -> None:
    """Print a target's timeline, or the failed tool calls grouped.

    Args:
        target: A chat thread ID, an issue key or an SME's agent ID.
        config: The config file, if not the default.
        errors_only: Group failed tool calls instead of tracing a target.
        since: Only steps within this window.
        as_json: Print JSON instead of text.
    """
    if errors_only == (target is not None):
        _fail("give a target to trace, or --errors, but not both")
    data_dir = _data_dir(config)
    now = datetime.now(UTC)
    if target is None:
        _print_errors(data_dir, now - _window(since or ERRORS_WINDOW), as_json=as_json)
        return
    start = None if since is None else now - _window(since)
    _print_trace(data_dir, target, start, as_json=as_json)
