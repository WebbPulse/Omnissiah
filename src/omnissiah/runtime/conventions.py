"""Reads a repository's CLAUDE.md files for the prompts of the agents that work in it.

The Agent SDK runs every Omnissiah agent with no setting sources, so the CLI never loads a
repository's CLAUDE.md, settings, hooks or permissions itself. Instead the runtime reads
`CLAUDE.md` and `.claude/CLAUDE.md` at a repository root here and hands their text to
`omnissiah.core.prompt.with_repo_conventions`. A file that is a symlink, or that resolves
outside the root, is skipped, so a repository cannot pull other local files into a prompt.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from omnissiah.core.prompt import REPO_CONVENTIONS_LIMIT, ConventionsFile

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

CONVENTIONS_PATHS = ("CLAUDE.md", ".claude/CLAUDE.md")

logger = logging.getLogger(__name__)


def read_repo_conventions(
    root: Path, limit: int = REPO_CONVENTIONS_LIMIT
) -> tuple[ConventionsFile, ...]:
    """Read the CLAUDE.md files at a repository root.

    Args:
        root: The repository's working tree, such as a worktree or a clone.
        limit: The most characters to read from each file. One more is read, so the
            prompt can tell the file was cut short.

    Returns:
        Each file that exists, in `CONVENTIONS_PATHS` order, or none.
    """
    try:
        resolved = root.resolve(strict=True)
    except OSError:
        return ()
    found = (_read_file(root, resolved, relative, limit) for relative in CONVENTIONS_PATHS)
    return tuple(file for file in found if file is not None)


def _read_file(root: Path, resolved: Path, relative: str, limit: int) -> ConventionsFile | None:
    """Read one CLAUDE.md file if it is a regular file inside the repository.

    Args:
        root: The repository's working tree.
        resolved: The working tree with every symlink resolved.
        relative: The file's path relative to the root.
        limit: The limit; one character past it is read.

    Returns:
        The file, or None if it is missing, a symlink, outside the root or unreadable.
    """
    candidate = root / relative
    try:
        if candidate.is_symlink() or not candidate.is_file():
            return None
        if not candidate.resolve(strict=True).is_relative_to(resolved):
            return None
        size = candidate.stat().st_size
        with candidate.open(encoding="utf-8", errors="replace") as handle:
            text = handle.read(limit + 1)
    except OSError as error:
        logger.warning("cannot read %s (%s)", candidate, error)
        return None
    return ConventionsFile(path=relative, text=text, size=size)


def describe_conventions(root: Path, files: Sequence[ConventionsFile]) -> str:
    """Name the CLAUDE.md files read from a repository, for a log line.

    Args:
        root: The repository's working tree.
        files: The files read from it.

    Returns:
        Each file's path and size, comma separated.
    """
    return ", ".join(f"{root / file.path} ({file.size} bytes)" for file in files)
