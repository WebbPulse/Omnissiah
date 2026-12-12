"""Project scopes derived from a team-level manifest scope.

A manifest scope that reports to a tracker team (`tracker: {kind: team, id: <KEY>}`)
opts the whole team in. Every project of the team that is open, in a Planned or Started
phase and not labelled `OPT_OUT_LABEL` gets its own SME through a scope derived from the
team scope, with no per-project config. The derived
scope reports to the project and inherits the team scope's repositories, checks,
autonomy, model, traffic, turn limits and daily budget, so the team's repositories are
co-owned by its project SMEs and a summons is routed by the issue's project.

A project that leaves Planned or Started, or gains the opt-out label, loses its derived
scope, so its SME is paused by the manifest. A Completed or Canceled project is closed,
so its SME is retired. Derivation is pure and idempotent: a project that an opted-in
scope already reports to, derived or written in the manifest, derives nothing more.
"""

from __future__ import annotations

import re
from dataclasses import replace
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from omnissiah.core.manifest import Scope, TrackerScope, TrackerScopeKind

if TYPE_CHECKING:
    from collections.abc import Iterable

    from omnissiah.core.manifest import Manifest
    from omnissiah.core.registry import TrackerProject

OPT_OUT_LABEL: Final = "omni:off"
SCOPE_ID_SEPARATOR: Final = "--"

_UNSAFE: Final = re.compile(r"[^a-z0-9_-]+")


class TrackerScopeState(StrEnum):
    """Where a tracker project or initiative is in its life.

    Attributes:
        OPEN: Planned, started or paused on the tracker. It has a live SME.
        CLOSED: Completed or cancelled. Its SME is retired.
        ARCHIVED: Archived. Its SME is retired.
    """

    OPEN = "open"
    CLOSED = "closed"
    ARCHIVED = "archived"


class ProjectPhase(StrEnum):
    """Where a tracker project is in its workflow, as Linear's project status types name it.

    Attributes:
        BACKLOG: Not yet planned.
        PLANNED: Planned, so its team's SME scope covers it.
        STARTED: In progress, so its team's SME scope covers it.
        PAUSED: Paused.
        COMPLETED: Completed, so it is closed.
        CANCELED: Canceled, so it is closed.
    """

    BACKLOG = "backlog"
    PLANNED = "planned"
    STARTED = "started"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELED = "canceled"


ACTIVE_PHASES: Final = frozenset({ProjectPhase.PLANNED, ProjectPhase.STARTED})


def derived_scope_id(team: Scope, project_id: str) -> str:
    """Name the scope a team scope derives for one project.

    Args:
        team: The team scope.
        project_id: The tracker's identifier for the project.

    Returns:
        `<team scope id>--<project id>`, lower-cased with unsafe characters replaced, so it
        is a valid scope id.
    """
    slug = _UNSAFE.sub("-", project_id.casefold()).strip("-") or "project"
    return f"{team.id}{SCOPE_ID_SEPARATOR}{slug}"


def covers(team: Scope, project: TrackerProject) -> bool:
    """Report whether a team scope gives a project an SME.

    Args:
        team: The team scope.
        project: The tracker project.

    Returns:
        True if the project is open, belongs to the team, is Planned or Started, and does
        not carry `OPT_OUT_LABEL`. Team keys and labels match case-insensitively.
    """
    key = team.tracker.id.casefold()
    return (
        project.state is TrackerScopeState.OPEN
        and project.phase in ACTIVE_PHASES
        and key in {team_key.casefold() for team_key in project.team_keys}
        and OPT_OUT_LABEL not in {label.casefold() for label in project.labels}
    )


def _derive(team: Scope, project: TrackerProject) -> Scope:
    """Build the scope a team scope derives for one project.

    Args:
        team: The team scope.
        project: The project it covers.

    Returns:
        A project scope with the team scope's settings and no QA charter.
    """
    return replace(
        team,
        id=derived_scope_id(team, project.project_id),
        tracker=TrackerScope(TrackerScopeKind.PROJECT, project.project_id),
        qa_charter=None,
        enabled=True,
        derived_from=team.id,
    )


def derive_project_scopes(manifest: Manifest, projects: Iterable[TrackerProject]) -> Manifest:
    """Add a scope for every project an opted-in team scope covers.

    Args:
        manifest: The scope manifest. Opted-out team scopes derive nothing.
        projects: Every project the tracker holds.

    Returns:
        The manifest with the derived scopes after its own, ordered by team scope and then
        project id, or the manifest itself when nothing is derived. A project an opted-in
        scope already reports to, or whose derived id is taken, is skipped.
    """
    teams = [
        scope
        for scope in manifest.scopes
        if scope.enabled and scope.tracker.kind is TrackerScopeKind.TEAM
    ]
    if not teams:
        return manifest
    ordered = sorted(projects, key=lambda project: project.project_id)
    reported = {scope.tracker for scope in manifest.scopes if scope.enabled}
    taken = {scope.id for scope in manifest.scopes}
    derived: list[Scope] = []
    for team in teams:
        for project in ordered:
            scope = _derive(team, project)
            if not covers(team, project) or scope.tracker in reported or scope.id in taken:
                continue
            derived.append(scope)
            reported.add(scope.tracker)
            taken.add(scope.id)
    if not derived:
        return manifest
    return replace(manifest, scopes=(*manifest.scopes, *derived))


def derived_scopes(manifest: Manifest) -> tuple[Scope, ...]:
    """List the scopes a manifest holds that were derived from a team scope.

    Args:
        manifest: The scope manifest.

    Returns:
        The derived scopes, in manifest order.
    """
    return tuple(scope for scope in manifest.scopes if scope.derived_from is not None)
