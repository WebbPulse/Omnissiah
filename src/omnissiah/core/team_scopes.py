"""Project scopes derived from a team-level manifest scope.

A manifest scope that reports to a tracker team (`tracker: {kind: team, id: <KEY>}`)
opts the whole team in. Every project of the team gets its own SME through a scope derived
from the team scope, with no per-project config, whatever its status, except a project
that is canceled, archived or labelled `OPT_OUT_LABEL` (Decision, Tyler, 2026-12-11). A
completed project stays covered, so its SME stays consultable when new work touches the
code it shipped; its derived scope is marked completed so the SME acts as a consultant.
Coverage keys off the tracker's fixed status type, never the user-editable status name,
and a status type it does not know counts as active. The derived scope reports to the
project and inherits the team scope's repositories, checks, autonomy, model, traffic, turn
limits and daily budget, so the team's repositories are co-owned by its project SMEs and a
summons is routed by the issue's project.

A project that is canceled loses its derived scope and its SME is retired, as is one that
is archived or leaves the tracker's listing. A project that gains the opt-out label loses
its derived scope, so its SME is paused by the manifest. Derivation is pure and
idempotent: a project that an opted-in scope already reports to, derived or written in the
manifest, derives nothing more. A scope written in the manifest for a completed project
that a team scope covers is kept the same way as a derived one: it is marked completed, so
its SME stays registered as a consultant rather than being retired.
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
        OPEN: In any status but completed or canceled. It has a live SME.
        CLOSED: Completed or canceled. Its SME is retired unless a team scope covers it.
        ARCHIVED: Archived. Its SME is retired.
    """

    OPEN = "open"
    CLOSED = "closed"
    ARCHIVED = "archived"


class ProjectPhase(StrEnum):
    """Where a tracker project is in its workflow, as far as team coverage cares.

    Attributes:
        ACTIVE: Any status type but completed or canceled, unknown ones included.
        COMPLETED: Completed. Still covered, by an SME that acts as a consultant.
        CANCELED: Canceled. Not covered.
    """

    ACTIVE = "active"
    COMPLETED = "completed"
    CANCELED = "canceled"


PROJECT_PHASES: Final = {
    ProjectPhase.COMPLETED.value: ProjectPhase.COMPLETED,
    ProjectPhase.CANCELED.value: ProjectPhase.CANCELED,
}


def project_phase(status_type: str) -> ProjectPhase:
    """Read a project's phase from the tracker's fixed status type.

    Args:
        status_type: The status type, such as `started` or `completed`, not its name.

    Returns:
        Completed or canceled for those types, and active for every other.
    """
    return PROJECT_PHASES.get(status_type, ProjectPhase.ACTIVE)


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


def deriving_team(manifest: Manifest, scope_id: str) -> Scope | None:
    """Find the team scope whose derived scope ids include a given id.

    Args:
        manifest: The scope manifest.
        scope_id: A scope id, derived or not, and present in the manifest or not.

    Returns:
        The team scope the id would be derived from, whether or not that project is
        covered now, or None when no team scope names ids of that form.
    """
    for scope in manifest.scopes:
        prefix = f"{scope.id}{SCOPE_ID_SEPARATOR}"
        if scope.tracker.kind is TrackerScopeKind.TEAM and scope_id.startswith(prefix):
            return scope
    return None


def covers(team: Scope, project: TrackerProject) -> bool:
    """Report whether a team scope gives a project an SME.

    Args:
        team: The team scope.
        project: The tracker project.

    Returns:
        True if the project belongs to the team, is neither archived nor canceled, and does
        not carry `OPT_OUT_LABEL`. Team keys and labels match case-insensitively.
    """
    key = team.tracker.id.casefold()
    return (
        project.state is not TrackerScopeState.ARCHIVED
        and project.phase is not ProjectPhase.CANCELED
        and key in {team_key.casefold() for team_key in project.team_keys}
        and OPT_OUT_LABEL not in {label.casefold() for label in project.labels}
    )


def _derive(team: Scope, project: TrackerProject) -> Scope:
    """Build the scope a team scope derives for one project.

    Args:
        team: The team scope.
        project: The project it covers.

    Returns:
        A project scope with the team scope's settings and no QA charter, marked completed
        when the project is.
    """
    return replace(
        team,
        id=derived_scope_id(team, project.project_id),
        tracker=TrackerScope(TrackerScopeKind.PROJECT, project.project_id),
        qa_charter=None,
        enabled=True,
        derived_from=team.id,
        completed=project.phase is ProjectPhase.COMPLETED,
    )


def _opted_in_teams(manifest: Manifest) -> list[Scope]:
    """List the opted-in team scopes of a manifest.

    Args:
        manifest: The scope manifest.

    Returns:
        The opted-in team scopes, in manifest order.
    """
    return [
        scope
        for scope in manifest.scopes
        if scope.enabled and scope.tracker.kind is TrackerScopeKind.TEAM
    ]


def covered_projects(
    manifest: Manifest, projects: Iterable[TrackerProject]
) -> frozenset[TrackerScope]:
    """List the projects an opted-in team scope of a manifest covers.

    Args:
        manifest: The scope manifest. Opted-out team scopes cover nothing.
        projects: Every project the tracker holds.

    Returns:
        The covered projects as tracker scopes, whether a scope is derived for them or
        written in the manifest.
    """
    teams = _opted_in_teams(manifest)
    return frozenset(
        project.tracker_scope
        for project in projects
        if any(covers(team, project) for team in teams)
    )


def _mark_completed(manifest: Manifest, projects: Iterable[TrackerProject]) -> Manifest:
    """Mark each opted-in manifest scope for a covered completed project as completed.

    Args:
        manifest: The scope manifest.
        projects: Every project the tracker holds.

    Returns:
        The manifest with those scopes marked completed, or the manifest itself when none
        changes.
    """
    completed = {
        project.tracker_scope for project in projects if project.phase is ProjectPhase.COMPLETED
    }
    marked = completed & covered_projects(manifest, projects)
    if not any(scope.enabled and scope.tracker in marked for scope in manifest.scopes):
        return manifest
    scopes = tuple(
        replace(scope, completed=True) if scope.enabled and scope.tracker in marked else scope
        for scope in manifest.scopes
    )
    return replace(manifest, scopes=scopes)


def derive_project_scopes(manifest: Manifest, projects: Iterable[TrackerProject]) -> Manifest:
    """Add a scope for every project an opted-in team scope covers.

    Args:
        manifest: The scope manifest. Opted-out team scopes derive nothing.
        projects: Every project the tracker holds.

    Returns:
        The manifest with the derived scopes after its own, ordered by team scope and then
        project id, or the manifest itself when nothing changes. A project an opted-in
        scope already reports to, or whose derived id is taken, is skipped; an opted-in
        scope the manifest lists for a covered completed project is marked completed.
    """
    teams = _opted_in_teams(manifest)
    if not teams:
        return manifest
    ordered = sorted(projects, key=lambda project: project.project_id)
    manifest = _mark_completed(manifest, ordered)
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


def covered_scopes(manifest: Manifest) -> tuple[Scope, ...]:
    """List the scopes a manifest's team scopes shaped: derived or marked completed.

    Args:
        manifest: The scope manifest, after `derive_project_scopes`.

    Returns:
        The derived scopes and the scopes the manifest lists that are marked completed, in
        manifest order, so a change to either shows as a change to this tuple.
    """
    return tuple(
        scope for scope in manifest.scopes if scope.derived_from is not None or scope.completed
    )
