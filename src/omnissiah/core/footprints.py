"""Project footprints: the repository paths each project SME's linked pull requests touched.

The ownership config says only which tracker teams own which repositories. Projects churn
every few weeks and many share one repository, so which project inside an area works a
change is learned instead. A project's footprint is the set of paths changed by pull
requests linked to its issues, kept in a `FootprintStore` and grown as those pull requests
change. Only a linked pull request teaches a footprint, so a routing guess never feeds
itself.

A change is routed in two steps. The paths pick the areas that own them, through the
config's repository rules. Inside each area the scope is the one a linked issue routes to,
otherwise the project scope whose footprint overlaps the change most, otherwise the
area's team scope. A touched path the footprint holds counts `EXACT_WEIGHT`; one in a
directory that holds a footprint path counts `DIRECTORY_WEIGHT`, so a project's new file
next to its old ones still leans its way. The repository root is no such directory. A tie
on overlap also goes to the team scope.

A pull request's text links an issue only through a key whose team prefix is a tracker
team Omnissiah knows, so a token such as `UTF-8` links nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from posixpath import dirname
from typing import TYPE_CHECKING, Protocol

from omnissiah.core.manifest import TrackerScopeKind, normalize_path

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence

    from omnissiah.core.manifest import Manifest, Scope
    from omnissiah.core.models import Issue
    from omnissiah.core.ownership import OwnershipConfig

TEXT_ISSUE_KEY = re.compile(r"(?<![A-Za-z0-9-])([A-Z][A-Z0-9]*-[1-9][0-9]*)(?![A-Za-z0-9])")
BRANCH_ISSUE_KEY = re.compile(r"^(?:[A-Za-z0-9._-]+/)?([A-Za-z][A-Za-z0-9]*-[1-9][0-9]*)(?![0-9])")
EXACT_WEIGHT = 2
DIRECTORY_WEIGHT = 1


class FootprintStore(Protocol):
    """Durable project footprints: the paths each scope's linked pull requests changed."""

    async def record(self, scope_id: str, repo: str, paths: Iterable[str]) -> None:
        """Add paths to a scope's footprint in one repository, keeping what it held.

        Args:
            scope_id: The project scope the paths were changed for.
            repo: The repository as `owner/name`, matched case-insensitively.
            paths: Repository-relative paths, normalized before they are kept.
        """
        ...

    async def footprints(self, repo: str) -> Mapping[str, frozenset[str]]:
        """Read every scope's footprint in one repository.

        Args:
            repo: The repository as `owner/name`, matched case-insensitively.

        Returns:
            Each scope id with a footprint there, mapped to its normalized paths.
        """
        ...


def linked_issue_keys(
    title: str, body: str, head_ref: str, teams: Collection[str] | None = None
) -> tuple[str, ...]:
    """Find the issue keys a pull request names in its title, body and branch.

    Args:
        title: The pull request's title.
        body: The pull request's body, or an empty string.
        head_ref: The pull request's branch, such as `omni-12-fix-login`.
        teams: The tracker team keys a key's prefix must be one of, matched
            case-insensitively, or None to keep every key.

    Returns:
        The upper-cased keys, first mention first, without repeats.
    """
    found = [match.group(1) for match in TEXT_ISSUE_KEY.finditer(f"{title}\n{body}")]
    branch = BRANCH_ISSUE_KEY.match(head_ref)
    if branch is not None:
        found.append(branch.group(1).upper())
    keys = tuple(dict.fromkeys(found))
    return keys if teams is None else known_team_issue_keys(keys, teams)


def known_team_issue_keys(keys: Iterable[str], teams: Collection[str]) -> tuple[str, ...]:
    """Keep the issue keys whose team prefix is a known tracker team.

    Args:
        keys: Issue keys such as `OMNI-12`.
        teams: The known tracker team keys, matched case-insensitively.

    Returns:
        The keys whose prefix is one of `teams`, in order.
    """
    known = {team.casefold() for team in teams}
    return tuple(key for key in keys if key.rpartition("-")[0].casefold() in known)


def known_teams(config: OwnershipConfig | None, manifest: Manifest) -> frozenset[str]:
    """List the tracker team keys Omnissiah knows: the config's area teams and team scopes.

    Args:
        config: The ownership config in force, or None.
        manifest: The scope manifest, with any derived scopes.

    Returns:
        The upper-cased team keys.
    """
    teams = {
        scope.tracker.id.upper()
        for scope in manifest.scopes
        if scope.tracker.kind is TrackerScopeKind.TEAM
    }
    if config is not None:
        teams |= {team.upper() for area in config.areas for team in area.teams}
    return frozenset(teams)


def linked_scopes(
    config: OwnershipConfig, manifest: Manifest, issues: Iterable[Issue]
) -> frozenset[str]:
    """Route each linked issue to the scope that works it.

    Args:
        config: The ownership config.
        manifest: The scope manifest, with any derived scopes.
        issues: The issues a pull request is linked to.

    Returns:
        The scope ids the issues route to; an issue in no area routes nowhere.
    """
    routed = (config.route_issue(issue.team_key, issue.project_id, manifest) for issue in issues)
    return frozenset(scope_id for scope_id in routed if scope_id is not None)


async def learn_footprint(
    store: FootprintStore,
    manifest: Manifest,
    repo: str,
    paths: Sequence[str],
    scope_ids: Iterable[str],
) -> None:
    """Grow the footprints of the project scopes a linked pull request works for.

    Args:
        store: Where footprints are kept.
        manifest: The scope manifest, with any derived scopes.
        repo: The repository as `owner/name`.
        paths: The paths the pull request changes.
        scope_ids: The scopes its linked issues route to. Team scopes learn nothing.
    """
    known = {scope.id: scope for scope in manifest.scopes}
    for scope_id in sorted(set(scope_ids)):
        scope = known.get(scope_id)
        if scope is not None and scope.tracker.kind is not TrackerScopeKind.TEAM and paths:
            await store.record(scope_id, repo, paths)


def footprint_winner(
    candidates: Iterable[Scope], footprints: Mapping[str, frozenset[str]], paths: Iterable[str]
) -> str | None:
    """Pick the project scope whose footprint overlaps a change the most.

    Args:
        candidates: The project scopes that may win.
        footprints: Each scope's footprint in the change's repository.
        paths: The paths the change touches.

    Returns:
        The one scope with the highest `footprint_overlap`, or None when no footprint
        overlaps or two scopes tie.
    """
    touched = {normalize_path(path) for path in paths}
    best = 0
    winners: list[str] = []
    for scope in candidates:
        overlap = footprint_overlap(footprints.get(scope.id, frozenset()), touched)
        if overlap > best:
            best, winners = overlap, [scope.id]
        elif overlap == best and overlap > 0:
            winners.append(scope.id)
    return winners[0] if len(winners) == 1 else None


def footprint_overlap(footprint: frozenset[str], touched: Iterable[str]) -> int:
    """Score how much a change overlaps one footprint.

    Args:
        footprint: The footprint's normalized paths.
        touched: The change's normalized paths.

    Returns:
        `EXACT_WEIGHT` for each touched path in the footprint, plus `DIRECTORY_WEIGHT`
        for each other touched path whose directory, below the root, holds one.
    """
    directories = {dirname(path) for path in footprint} - {""}
    score = 0
    for path in touched:
        if path in footprint:
            score += EXACT_WEIGHT
        elif dirname(path) in directories:
            score += DIRECTORY_WEIGHT
    return score


@dataclass(frozen=True, slots=True)
class Change:
    """A change to route: its repository, touched paths and linked scopes.

    Attributes:
        repo: The repository as `owner/name`.
        paths: The paths the change touches.
        linked: The scope ids the change's linked issues route to, from `linked_scopes`.
    """

    repo: str
    paths: Sequence[str]
    linked: frozenset[str] = field(default_factory=frozenset[str])


def change_owners(
    config: OwnershipConfig,
    manifest: Manifest,
    change: Change,
    footprints: Mapping[str, frozenset[str]],
) -> frozenset[str]:
    """Route a change to one scope in each area that owns its paths.

    Args:
        config: The ownership config.
        manifest: The scope manifest, with any derived scopes.
        change: The change, with its repository, paths and linked scopes.
        footprints: Each scope's footprint in the repository.

    Returns:
        Per owning area, the linked scopes inside it, else the footprint winner, else
        its team scope. An area with none of these routes nowhere.
    """
    owners: set[str] = set()
    for area_id in sorted(config.path_areas(change.repo, change.paths)):
        area = config.area(area_id)
        scopes = config.area_scopes(area, manifest)
        own_linked = change.linked & {scope.id for scope in scopes}
        if own_linked:
            owners |= own_linked
            continue
        projects = [scope for scope in scopes if scope.tracker.kind is not TrackerScopeKind.TEAM]
        winner = footprint_winner(projects, footprints, change.paths)
        if winner is not None:
            owners.add(winner)
            continue
        teams = config.team_scopes(area, manifest)
        if teams:
            owners.add(teams[0].id)
    return frozenset(owners)
