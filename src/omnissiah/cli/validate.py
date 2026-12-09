"""The `omnissiah validate` command, for a repository's CI to check its manifest."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

import typer

from omnissiah.core.manifest import ManifestError, TrackerScopeKind, load_manifest
from omnissiah.core.manifest_checks import (
    ownership_problems,
    shared_glob_problems,
    unknown_tracker_problems,
)

VALIDATE_HELP = (
    "Validate a scope manifest for CI: its schema, globs that several scopes claim, and, "
    "when asked, files with no owner or several, and tracker IDs that do not exist."
)
MANIFEST_HELP = "The manifest file to validate."
REPO_HELP = "The repository the files belong to, as owner/name. Needs --files."
FILES_HELP = "A file listing every repository path, one per line, or - for standard input."
PROJECT_HELP = "A tracker project ID that exists. Repeat it; if given, every project is checked."
INITIATIVE_HELP = (
    "A tracker initiative ID that exists. Repeat it; if given, every initiative is checked."
)
ALLOW_CO_OWNED_HELP = "Accept globs and files that several scopes own."
STDIN = "-"


def _read_paths(source: str) -> list[str]:
    """Read repository paths, one per line.

    Args:
        source: A file path, or `-` for standard input.

    Returns:
        The lines read.

    Raises:
        ManifestError: If the file cannot be read.
    """
    if source == STDIN:
        return sys.stdin.read().splitlines()
    try:
        return Path(source).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as error:
        raise ManifestError([f"cannot read file list {source}: {error}"]) from None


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


def validate_command(  # noqa: PLR0913
    manifest: Annotated[Path, typer.Argument(help=MANIFEST_HELP)],
    repo: Annotated[str | None, typer.Option("--repo", help=REPO_HELP)] = None,
    files: Annotated[str | None, typer.Option("--files", help=FILES_HELP)] = None,
    project: Annotated[list[str] | None, typer.Option("--project", help=PROJECT_HELP)] = None,
    initiative: Annotated[
        list[str] | None, typer.Option("--initiative", help=INITIATIVE_HELP)
    ] = None,
    *,
    allow_co_owned: Annotated[
        bool, typer.Option("--allow-co-owned", help=ALLOW_CO_OWNED_HELP)
    ] = False,
) -> None:
    """Validate a manifest and print every problem found.

    Args:
        manifest: The manifest file.
        repo: The repository the listed files belong to.
        files: Where to read the repository's file list from.
        project: The tracker project IDs that exist.
        initiative: The tracker initiative IDs that exist.
        allow_co_owned: Whether co-ownership is accepted.

    Raises:
        typer.Exit: With exit code 1 if any problem is found, or 2 if `--repo` and
            `--files` are not given together.
    """
    if (repo is None) != (files is None):
        typer.echo("error: --repo and --files go together", err=True)
        raise typer.Exit(code=2)
    known: dict[TrackerScopeKind, frozenset[str]] = {}
    if project:
        known[TrackerScopeKind.PROJECT] = frozenset(project)
    if initiative:
        known[TrackerScopeKind.INITIATIVE] = frozenset(initiative)
    try:
        loaded = load_manifest(manifest)
        problems = [] if allow_co_owned else shared_glob_problems(loaded)
        if repo is not None and files is not None:
            problems += ownership_problems(
                loaded, repo, _read_paths(files), allow_co_owned=allow_co_owned
            )
        problems += unknown_tracker_problems(loaded, known)
    except ManifestError as error:
        _fail(error.problems)
        return
    if problems:
        _fail(problems)
    typer.echo(f"manifest ok: {manifest} ({len(loaded.scopes)} scopes)")
