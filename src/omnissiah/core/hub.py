"""The workspace hub SME: routes work across areas and decides before it escalates.

A manifest scope that reports to the workspace (`TrackerScopeKind.WORKSPACE`) configures
the hub SME, one per workspace. It stands above every initiative. Work that no area owns,
or that spans areas, wakes it instead of an area SME; it decides which area owns the work
and files or moves it there, keeps the cross-area constraints (`omnissiah.core.constraints`)
and escalates to the owner only what it cannot decide from what it can read. It escalates
through the same `Notifier` as every SME (`omnissiah.core.escalation`), so each of its
questions is a `DecisionRequest` that leads with its recommendation and the reasoning.

`route_ticket` is the deterministic part of routing. It collects the areas of the
ownership config (`omnissiah.core.ownership`) that a ticket involves: the area owning its
team, the area whose team scope derived the scope reporting to its project, and the areas
owning any repository paths its work touches. No area means the ticket is unowned and one
area means that area owns it; two or more mean it is cross-area. The hub gets both of the
first and the last, with an explanation it can post on the ticket. Nothing here is specific
to one organization: the areas and teams come from configuration and the scopes from the
manifest.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from omnissiah.core.manifest import TrackerScopeKind
from omnissiah.core.registry import PauseOrigin, SmeStatus

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import AgentId, Issue
    from omnissiah.core.ownership import OwnershipConfig
    from omnissiah.core.registry import Sme


class RouteKind(StrEnum):
    """Where a ticket goes.

    Attributes:
        AREA: To the one area that owns it.
        HUB: To the workspace hub SME.
    """

    AREA = "area"
    HUB = "hub"


class HubReason(StrEnum):
    """Why a ticket goes to the hub.

    Attributes:
        UNOWNED: No area owns its team, its project or the paths it touches.
        CROSS_AREA: More than one area owns part of it.
    """

    UNOWNED = "unowned"
    CROSS_AREA = "cross_area"


@dataclass(frozen=True, slots=True)
class Routing:
    """Where one ticket goes, and why.

    Attributes:
        kind: To one area or to the hub.
        areas: The ids of the areas the ticket involves, sorted.
        scope_id: The area scope that works it, for an area route with a scope; None for
            the hub or an area with no team or project scope.
        reason: Why it goes to the hub, or None for an area route.
        explanation: One sentence saying where it goes and why, to post on the ticket.
    """

    kind: RouteKind
    areas: tuple[str, ...]
    scope_id: str | None
    reason: HubReason | None
    explanation: str


def project_scopes(manifest: Manifest) -> dict[str, frozenset[str]]:
    """Map each tracker project to the manifest scopes that report to it.

    Args:
        manifest: The scope manifest.

    Returns:
        The scope ids by project id.
    """
    found: dict[str, set[str]] = {}
    for scope in manifest.scopes:
        if scope.tracker.kind is TrackerScopeKind.PROJECT:
            found.setdefault(scope.tracker.id, set()).add(scope.id)
    return {project: frozenset(scopes) for project, scopes in found.items()}


def sme_project_scopes(smes: Iterable[Sme]) -> dict[str, frozenset[str]]:
    """Map each tracker project to the manifest scopes its live SME serves.

    Args:
        smes: The registry's SMEs.

    Returns:
        The scope ids by project id, for project SMEs that are not retired.
    """
    return {
        sme.tracker.id: frozenset(sme.scope_ids)
        for sme in smes
        if sme.tracker.kind is TrackerScopeKind.PROJECT and sme.status is not SmeStatus.RETIRED
    }


def area_projects(
    config: OwnershipConfig | None,
    projects: Mapping[str, frozenset[str]],
    manifest: Manifest,
    teams: Mapping[str, Iterable[str]] | None = None,
) -> frozenset[str]:
    """Find the tracker projects the hub may route a ticket into.

    Args:
        config: The ownership config in force, or None if there is none.
        projects: The manifest scope ids by tracker project, from `sme_project_scopes`.
        manifest: The scope manifest, with any derived scopes, so each scope's area is
            found through the team scope it was derived from.
        teams: The tracker team keys of each project, from `Tracker.list_projects`, so a
            project whose scope the manifest lists, rather than a team scope derives, is
            found through its teams. None to find areas through scopes only.

    Returns:
        The projects one of whose scopes works an area or that belong to an area's team,
        or every project without a config.
    """
    if config is None:
        return frozenset(projects)
    project_teams: Mapping[str, Iterable[str]] = {} if teams is None else teams
    return frozenset(
        project
        for project, scopes in projects.items()
        if _areas_of_scopes(config, scopes, manifest)
        or any(config.area_of_team(team) is not None for team in project_teams.get(project, ()))
    )


def _areas_of_scopes(
    config: OwnershipConfig, scope_ids: Iterable[str], manifest: Manifest
) -> set[str]:
    """Find the areas whose SMEs work any of the scopes.

    Args:
        config: The ownership config.
        scope_ids: Manifest scope ids.
        manifest: The scope manifest, with any derived scopes.

    Returns:
        The area ids.
    """
    found: set[str] = set()
    for scope_id in scope_ids:
        area = config.area_of_scope(scope_id, manifest)
        if area is not None:
            found.add(area.id)
    return found


def involved_areas(
    config: OwnershipConfig,
    issue: Issue,
    projects: Mapping[str, frozenset[str]],
    touched: Iterable[tuple[str, str]] = (),
    *,
    manifest: Manifest,
) -> tuple[str, ...]:
    """Collect the areas a ticket involves.

    Args:
        config: The ownership config.
        issue: The ticket.
        projects: The manifest scope ids by tracker project, from `project_scopes`.
        touched: Repository and path pairs the ticket's work changes, such as the files of
            its linked pull requests.
        manifest: The scope manifest, with any derived scopes.

    Returns:
        The ids of the area owning its team, the areas whose scopes report to its project,
        and the areas owning any touched path, sorted.
    """
    found: set[str] = set()
    team_area = config.area_of_team(issue.team_key)
    if team_area is not None:
        found.add(team_area.id)
    if issue.project_id is not None:
        found |= _areas_of_scopes(config, projects.get(issue.project_id, frozenset()), manifest)
    for repo, path in touched:
        found |= config.areas_of(repo, path)
    return tuple(sorted(found))


def _area_scope(
    config: OwnershipConfig,
    issue: Issue,
    area_id: str,
    projects: Mapping[str, frozenset[str]],
    manifest: Manifest,
) -> str | None:
    """Pick the scope of one area that works a ticket.

    Args:
        config: The ownership config.
        issue: The ticket.
        area_id: The one area it involves.
        projects: The manifest scope ids by tracker project.
        manifest: The scope manifest, with any derived scopes.

    Returns:
        The area scope that reports to the ticket's project, otherwise the area's team
        scope, or None when the area has neither.
    """
    area = config.area(area_id)
    family = [scope.id for scope in config.area_scopes(area, manifest)]
    if issue.project_id is not None:
        serving = projects.get(issue.project_id, frozenset())
        for scope_id in family:
            if scope_id in serving:
                return scope_id
    team = config.team_scope(issue.team_key, manifest)
    if team is not None and team.id in family:
        return team.id
    teams = config.team_scopes(area, manifest)
    return teams[0].id if teams else None


def route_ticket(
    config: OwnershipConfig,
    issue: Issue,
    projects: Mapping[str, frozenset[str]],
    touched: Iterable[tuple[str, str]] = (),
    *,
    manifest: Manifest,
) -> Routing:
    """Decide whether one area owns a ticket or the hub must route it.

    Args:
        config: The ownership config.
        issue: The ticket.
        projects: The manifest scope ids by tracker project, from `project_scopes` or
            `sme_project_scopes`.
        touched: Repository and path pairs the ticket's work changes.
        manifest: The scope manifest, with any derived scopes.

    Returns:
        An area route when exactly one area is involved; otherwise a hub route, unowned
        when none is and cross-area when several are.
    """
    areas = involved_areas(config, issue, projects, touched, manifest=manifest)
    if len(areas) == 1:
        owner = areas[0]
        scope_id = _area_scope(config, issue, owner, projects, manifest)
        worker = "no scope yet" if scope_id is None else f"scope {scope_id}"
        return Routing(
            kind=RouteKind.AREA,
            areas=areas,
            scope_id=scope_id,
            reason=None,
            explanation=f"{issue.key} belongs to area {owner}, worked by {worker}.",
        )
    if areas:
        names = ", ".join(areas)
        return Routing(
            kind=RouteKind.HUB,
            areas=areas,
            scope_id=None,
            reason=HubReason.CROSS_AREA,
            explanation=(
                f"{issue.key} spans the areas {names}, so the workspace hub routes it and "
                "sequences the work between them."
            ),
        )
    return Routing(
        kind=RouteKind.HUB,
        areas=(),
        scope_id=None,
        reason=HubReason.UNOWNED,
        explanation=(
            f"{issue.key} is owned by no area: no area owns team {issue.team_key}, its "
            "project or the paths it touches, so the workspace hub routes it."
        ),
    )


def workspace_sme(smes: Sequence[Sme]) -> AgentId | None:
    """Find the hub SME a ticket can be routed to.

    Args:
        smes: The registry's SMEs.

    Returns:
        The workspace SME that is neither retired nor paused by the manifest, first by
        agent ID, or None when the manifest configures no workspace scope.
    """
    candidates = sorted(
        sme.agent_id
        for sme in smes
        if sme.tracker.kind is TrackerScopeKind.WORKSPACE
        and sme.status is not SmeStatus.RETIRED
        and sme.paused_by is not PauseOrigin.MANIFEST
    )
    return candidates[0] if candidates else None
