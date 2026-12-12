"""The `omnissiah ownership` command group: read, write and revert the ownership config.

The ownership config lives in the local config store (`omnissiah.local.ownership_store`),
not in any product repository. Every write is checked against the scope manifest, stored
as a new version and recorded in the audit trail with who made it.
"""

from __future__ import annotations

import asyncio
import getpass
import os
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from omnissiah.cli.config import CONFIG_OPTION_HELP
from omnissiah.core.manifest import ManifestError, load_manifest
from omnissiah.core.ownership import (
    OwnershipError,
    Principal,
    PrincipalKind,
    WriteRefusedError,
    schema_text,
)
from omnissiah.local.audit_store import SqliteAuditSink
from omnissiah.local.config import ConfigError, load_config
from omnissiah.local.ownership_store import OwnershipConflictError, SqliteOwnershipStore

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from omnissiah.core.manifest import Manifest
    from omnissiah.local.ownership_store import OwnershipVersion

ownership_app = typer.Typer(name="ownership", no_args_is_help=True, add_completion=False)

OWNERSHIP_HELP = (
    "Read and change the ownership config: which areas, teams, repositories and paths each "
    "SME scope owns. It lives in Omnissiah's config store, never in a product repository."
)
SHOW_HELP = "Print the ownership config in force, or nothing if none was ever written."
SET_HELP = (
    "Write the ownership config from a YAML file as the next version. Only the owner or a "
    "designated writer may write it; the write is recorded in the audit trail."
)
HISTORY_HELP = "List every version with who wrote it and when."
REVERT_HELP = "Restore an earlier version by writing it again as the next version."
SCHEMA_HELP = "Print the ownership config's JSON Schema."
AS_HELP = "The principal writing, as named in `owner` or `writers`. The OS user by default."

ConfigOption = Annotated[Path | None, typer.Option("--config", "-c", help=CONFIG_OPTION_HELP)]
AsOption = Annotated[str | None, typer.Option("--as", help=AS_HELP)]


def _fail(message: str) -> typer.Exit:
    """Print an error and build the exit to raise.

    Args:
        message: The error.

    Returns:
        An exit with code 1.
    """
    typer.echo(f"error: {message}", err=True)
    return typer.Exit(code=1)


def _context(config: Path | None) -> tuple[Path, Manifest]:
    """Load the local config and the manifest, exiting on any problem.

    Args:
        config: The config file, if not the default.

    Returns:
        The data directory and the manifest.

    Raises:
        typer.Exit: With exit code 1 if either is invalid.
    """
    try:
        loaded = load_config(config, os.environ)
        return loaded.data_dir, load_manifest(loaded.manifest)
    except ConfigError as error:
        raise _fail("; ".join(error.problems)) from None
    except ManifestError as error:
        raise _fail(str(error)) from None


def _run[T](call: Coroutine[None, None, T]) -> T:
    """Run one store call, exiting on a refused or invalid write.

    Args:
        call: The store call.

    Returns:
        What the call returns.

    Raises:
        typer.Exit: With exit code 1 if the write is refused, invalid or lost a race with
            another writer.
    """
    try:
        return asyncio.run(call)
    except OwnershipError as error:
        raise _fail("; ".join(error.problems)) from None
    except (WriteRefusedError, OwnershipConflictError) as error:
        raise _fail(str(error)) from None
    except KeyError as error:
        message = f"there is no version {error.args[0]}"
        raise _fail(message) from None


def _principal(name: str | None) -> Principal:
    """Name the person running the command.

    Args:
        name: The `--as` value, or None for the OS user.

    Returns:
        The principal.
    """
    return Principal(name or getpass.getuser(), PrincipalKind.PERSON)


def _describe(version: OwnershipVersion) -> str:
    """Render one version as a line.

    Args:
        version: The version.

    Returns:
        Its number, time, author and, for a revert, what it restored.
    """
    restored = f" (restores v{version.restores})" if version.restores is not None else ""
    return f"v{version.version} {version.written_at.isoformat()} {version.author.id}{restored}"


@ownership_app.command(name="show", help=SHOW_HELP)
def show_command(config: ConfigOption = None) -> None:
    """Print the config in force.

    Args:
        config: The config file, if not the default.
    """
    data_dir, _ = _context(config)
    with closing(SqliteOwnershipStore(data_dir)) as store:
        latest = _run(store.current_version())
    if latest is not None:
        typer.echo(latest.text, nl=False)


@ownership_app.command(name="set", help=SET_HELP)
def set_command(
    file: Annotated[Path, typer.Argument(help="The YAML file to write.")],
    config: ConfigOption = None,
    as_: AsOption = None,
) -> None:
    """Write a new version from a file.

    Args:
        file: The YAML file.
        config: The config file, if not the default.
        as_: The principal writing, if not the OS user.
    """
    data_dir, manifest = _context(config)
    text = file.read_text(encoding="utf-8")
    with (
        closing(SqliteAuditSink(data_dir)) as audit,
        closing(SqliteOwnershipStore(data_dir, audit)) as store,
    ):
        stored = _run(store.write(text, _principal(as_), manifest))
    typer.echo(_describe(stored))


@ownership_app.command(name="history", help=HISTORY_HELP)
def history_command(config: ConfigOption = None) -> None:
    """List every version.

    Args:
        config: The config file, if not the default.
    """
    data_dir, _ = _context(config)
    with closing(SqliteOwnershipStore(data_dir)) as store:
        versions = _run(store.history())
    for version in versions:
        typer.echo(_describe(version))


@ownership_app.command(name="revert", help=REVERT_HELP)
def revert_command(
    version: Annotated[int, typer.Argument(help="The version to restore.")],
    config: ConfigOption = None,
    as_: AsOption = None,
) -> None:
    """Restore an earlier version.

    Args:
        version: The version to restore.
        config: The config file, if not the default.
        as_: The principal writing, if not the OS user.
    """
    data_dir, manifest = _context(config)
    with (
        closing(SqliteAuditSink(data_dir)) as audit,
        closing(SqliteOwnershipStore(data_dir, audit)) as store,
    ):
        stored = _run(store.revert(version, _principal(as_), manifest))
    typer.echo(_describe(stored))


@ownership_app.command(name="schema", help=SCHEMA_HELP)
def schema_command() -> None:
    """Print the JSON Schema."""
    typer.echo(schema_text(), nl=False)
