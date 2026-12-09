"""Checks that hold a valid manifest against a repository and a tracker.

`parse_manifest` proves a manifest is well formed on its own. These checks go further,
for `omnissiah validate` to run in a repository's CI: every file has an owner, no two
scopes claim the same code, and every scope reports to a tracker project or initiative
that exists.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from omnissiah.core.manifest import normalize_path

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from omnissiah.core.manifest import Manifest, TrackerScopeKind


def shared_glob_problems(manifest: Manifest) -> list[str]:
    """Find globs that two or more scopes claim, word for word, in the same repository.

    Args:
        manifest: The validated manifest.

    Returns:
        One line per repository and glob that several scopes hold, in manifest order.
    """
    claims: defaultdict[tuple[str, str], list[str]] = defaultdict(list)
    for scope in manifest.scopes:
        for rule in scope.repos:
            for pattern in rule.paths:
                claims[(rule.repo.casefold(), pattern)].append(scope.id)
    return [
        f"{repo}: {pattern!r} is claimed by several scopes: {', '.join(scopes)}"
        for (repo, pattern), scopes in claims.items()
        if len(scopes) > 1
    ]


def _paths(paths: Iterable[str]) -> list[str]:
    """Normalize repository paths, dropping blanks and duplicates.

    Args:
        paths: Repository-relative paths, one per file.

    Returns:
        The distinct normalized paths, sorted.
    """
    return sorted({normalized for path in paths if (normalized := normalize_path(path.strip()))})


def ownership_problems(
    manifest: Manifest, repo: str, paths: Iterable[str], *, allow_co_owned: bool = False
) -> list[str]:
    """Find files in a repository that no scope owns, or that several scopes co-own.

    Args:
        manifest: The validated manifest.
        repo: The repository as `owner/name`, matched case-insensitively.
        paths: Every repository-relative file path, such as `git ls-files` prints.
        allow_co_owned: Whether a file several scopes own is accepted.

    Returns:
        One line per unowned or co-owned file, in path order. A single line instead if
        no scope lists the repository at all.
    """
    target = repo.casefold()
    if not any(rule.repo.casefold() == target for scope in manifest.scopes for rule in scope.repos):
        return [f"{repo}: no scope lists this repository"]
    problems: list[str] = []
    for path in _paths(paths):
        owners = manifest.owners_of(repo, path)
        if not owners:
            problems.append(f"{repo}: {path} has no owner")
        elif len(owners) > 1 and not allow_co_owned:
            names = ", ".join(sorted(scope.id for scope in owners))
            problems.append(f"{repo}: {path} is co-owned by {names}")
    return problems


def unknown_tracker_problems(
    manifest: Manifest, known: Mapping[TrackerScopeKind, frozenset[str]]
) -> list[str]:
    """Find scopes that report to a tracker project or initiative that does not exist.

    Args:
        manifest: The validated manifest.
        known: The identifiers that exist, by kind. A kind left out is not checked.

    Returns:
        One line per scope whose tracker identifier is not known, in manifest order.
    """
    return [
        f"{scope.id}: tracker {scope.tracker.kind} {scope.tracker.id!r} is not a known "
        f"{scope.tracker.kind}"
        for scope in manifest.scopes
        if scope.tracker.kind in known and scope.tracker.id not in known[scope.tracker.kind]
    ]
