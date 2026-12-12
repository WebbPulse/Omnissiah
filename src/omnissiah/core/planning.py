"""Where an SME may make planning writes: any opted-in team, except projects marked off.

Planning writes (moving or pulling an issue between projects, creating a project or an
initiative) are not held to the SME's own tracker scope. They are allowed in any team the
workspace has opted in, unless a project the write touches is marked `omni:off`, and only
for an SME at `propose` autonomy or higher. A shadow SME reaches `propose`, since its
writes are only recorded. Searching a team's issues needs only the team opted in. The
caller supplies the opted-out projects and turns a refusal into its own denial error.
`PlanningPolicy.for_manifest` opts in the teams the manifest's opted-in team scopes name,
by key, unless the caller names the opted-in teams itself, and `opted_out_projects` reads
the projects marked `omni:off` from the tracker's listing.

A team named in the manifest's `planning.opted_out_teams` is out of every SME's planning
reach, the workspace hub's included: its SMEs still answer, but no planning write or search
lands in it. Team keys match case-insensitively.

`planning_reach` fits the policy to one SME. The workspace hub plans in every team the
tracker has, opted in or not, so it can plan an unscoped ticket wherever it sits, still
never in a project marked `omni:off`. A team hub plans only in its own team, and any other
SME only into its own projects: an issue it touches must sit in one of them, an issue it
moves or pulls must land in one, and it creates no project or initiative.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from omnissiah.core.manifest import Autonomy, TrackerScopeKind
from omnissiah.core.registry import AUTONOMY_ORDER
from omnissiah.core.team_scopes import OPT_OUT_LABEL

if TYPE_CHECKING:
    from collections.abc import Iterable

    from omnissiah.core.manifest import Manifest, TrackerScope
    from omnissiah.core.models import Scope
    from omnissiah.core.registry import TrackerProject

PLANNING_AUTONOMY = Autonomy.PROPOSE
PLANNING_CREATE_KINDS = frozenset({TrackerScopeKind.PROJECT, TrackerScopeKind.INITIATIVE})


@dataclass(frozen=True, slots=True)
class PlanningDecision:
    """Whether a planning write may go ahead, and if not, why.

    Attributes:
        allowed: True if the write may go ahead.
        reason: Why it was refused, naming what blocked it; empty when allowed.
        blocker: The team or project ID that blocked it, or None.
    """

    allowed: bool
    reason: str = ""
    blocker: str | None = None


ALLOWED = PlanningDecision(allowed=True)


def _not_opted_in(team_id: str) -> PlanningDecision:
    """Refuse a planning call in a team that is not opted in.

    Args:
        team_id: The tracker ID of the team.

    Returns:
        The refusal, naming the team.
    """
    return PlanningDecision(
        allowed=False,
        reason=f"team {team_id} is not opted in to Omnissiah",
        blocker=team_id,
    )


def _opted_out_team(team_id: str) -> PlanningDecision:
    """Refuse a planning call in a team that opted out of planning writes.

    Args:
        team_id: The tracker ID of the team.

    Returns:
        The refusal, naming the team.
    """
    return PlanningDecision(
        allowed=False,
        reason=(
            f"team {team_id} has opted out of SME planning writes; its issues and projects "
            "are planned by people only"
        ),
        blocker=team_id,
    )


def team_scope_keys(manifest: Manifest) -> frozenset[str]:
    """List the keys of the teams the manifest's opted-in team scopes report to.

    Args:
        manifest: The scope manifest.

    Returns:
        Each team key as the manifest writes it.
    """
    return frozenset(
        scope.tracker.id
        for scope in manifest.opted_in().scopes
        if scope.tracker.kind is TrackerScopeKind.TEAM
    )


def opted_out_projects(projects: Iterable[TrackerProject]) -> frozenset[str]:
    """List the projects marked `omni:off`, matching the label case-insensitively.

    Args:
        projects: The tracker's projects.

    Returns:
        The IDs of the projects that carry the opt-out label.
    """
    return frozenset(
        project.project_id
        for project in projects
        if OPT_OUT_LABEL in {label.casefold() for label in project.labels}
    )


@dataclass(frozen=True, slots=True)
class PlanningPolicy:
    """Decide planning writes from the opted-in teams and the projects marked `omni:off`.

    Attributes:
        opted_in_teams: The tracker IDs of the teams opted in to Omnissiah.
        opted_out_projects: The tracker IDs of the projects marked `omni:off`.
        projects: The projects an issue may be touched in or moved into, or None for
            any. With a set, no project or initiative may be created either.
        every_team: True to reach every team, whether it is opted in or not.
        opted_out_teams: The keys of the teams that opted out of planning writes, which
            the policy never reaches, matched case-insensitively.
    """

    opted_in_teams: frozenset[str]
    opted_out_projects: frozenset[str] = frozenset()
    projects: frozenset[str] | None = None
    every_team: bool = False
    opted_out_teams: frozenset[str] = frozenset()

    @property
    def reaches_any_team(self) -> bool:
        """Whether the policy reaches at least one team, so planning tools are worth offering."""
        return self.every_team or any(not self.opted_out(team) for team in self.opted_in_teams)

    def opted_out(self, team_id: str) -> bool:
        """Tell whether a team opted out of planning writes.

        Args:
            team_id: The tracker ID of the team.

        Returns:
            True if the team's key is among the opted-out teams, in any case.
        """
        key = team_id.casefold()
        return any(team.casefold() == key for team in self.opted_out_teams)

    def reaches(self, team_id: str) -> bool:
        """Tell whether the policy reaches a team.

        Args:
            team_id: The tracker ID of the team.

        Returns:
            True if the team did not opt out, and every team is reached or it is opted in.
        """
        if self.opted_out(team_id):
            return False
        return self.every_team or team_id in self.opted_in_teams

    @classmethod
    def for_manifest(
        cls,
        manifest: Manifest,
        *,
        opted_in_teams: frozenset[str] | None = None,
        opted_out_projects: frozenset[str] = frozenset(),
    ) -> PlanningPolicy:
        """Build the policy for a manifest, opting in its team-scoped teams by default.

        Args:
            manifest: The scope manifest, whose `planning.opted_out_teams` the policy never
                reaches.
            opted_in_teams: The opted-in teams, or None for the key of every team an
                opted-in team scope reports to.
            opted_out_projects: The tracker IDs of the projects marked `omni:off`.

        Returns:
            The policy.
        """
        if opted_in_teams is None:
            opted_in_teams = team_scope_keys(manifest)
        return cls(
            opted_in_teams=opted_in_teams,
            opted_out_projects=opted_out_projects,
            opted_out_teams=manifest.planning.opted_out_teams,
        )

    def move(
        self, autonomy: Autonomy, team_id: str, projects: Iterable[str | None]
    ) -> PlanningDecision:
        """Decide a move or pull of an issue between projects.

        Args:
            autonomy: The acting SME's autonomy.
            team_id: The tracker ID of the issue's team.
            projects: The source and target project IDs, the last being where the issue
                ends up; None stands for no project.

        Returns:
            The decision, naming the team or project that blocked a refusal.
        """
        decision = self._team(autonomy, team_id)
        if not decision.allowed:
            return decision
        named = tuple(projects)
        for project_id in named:
            if project_id is not None and project_id in self.opted_out_projects:
                return PlanningDecision(
                    allowed=False,
                    reason=f"project {project_id} is marked omni:off",
                    blocker=project_id,
                )
        return self._within(named[-1]) if named else ALLOWED

    def _within(self, project_id: str | None) -> PlanningDecision:
        """Check an issue ends up in a project this policy reaches.

        Args:
            project_id: Where the issue ends up, or None for no project.

        Returns:
            The decision, naming the project that blocked a refusal.
        """
        if self.projects is None or project_id in self.projects:
            return ALLOWED
        where = "no project" if project_id is None else f"project {project_id}"
        return PlanningDecision(
            allowed=False,
            reason=f"{where} is outside this SME's own projects; ask the hub SME to plan it",
            blocker=project_id,
        )

    def search(self, team_id: str) -> PlanningDecision:
        """Decide a search of a team's issues, a read that needs only the team opted in.

        Args:
            team_id: The tracker ID of the team to search.

        Returns:
            The decision, naming the team that blocked a refusal.
        """
        return self._reach(team_id)

    def _reach(self, team_id: str) -> PlanningDecision:
        """Check the policy reaches a team, naming why not.

        Args:
            team_id: The tracker ID of the team.

        Returns:
            The decision, refusing a team that opted out or is not opted in.
        """
        if self.opted_out(team_id):
            return _opted_out_team(team_id)
        if not self.reaches(team_id):
            return _not_opted_in(team_id)
        return ALLOWED

    def create(self, autonomy: Autonomy, team_id: str, kind: TrackerScopeKind) -> PlanningDecision:
        """Decide creating a project or an initiative in a team.

        Args:
            autonomy: The acting SME's autonomy.
            team_id: The tracker ID of the team it is created in.
            kind: Whether it is a project or an initiative.

        Returns:
            The decision, naming the team that blocked a refusal.

        Raises:
            ValueError: If `kind` is neither a project nor an initiative.
        """
        if kind not in PLANNING_CREATE_KINDS:
            msg = f"cannot plan the creation of a {kind} scope"
            raise ValueError(msg)
        if self.projects is not None:
            return PlanningDecision(
                allowed=False,
                reason=f"only a hub SME creates a {kind}; ask the hub SME to plan it",
            )
        return self._team(autonomy, team_id)

    def _team(self, autonomy: Autonomy, team_id: str) -> PlanningDecision:
        """Check the SME's autonomy and that the team is opted in.

        Args:
            autonomy: The acting SME's autonomy.
            team_id: The tracker ID of the team the write lands in.

        Returns:
            The decision for the autonomy and the team alone.
        """
        reach = PLANNING_AUTONOMY if autonomy is Autonomy.SHADOW else autonomy
        if AUTONOMY_ORDER.index(reach) < AUTONOMY_ORDER.index(PLANNING_AUTONOMY):
            return PlanningDecision(
                allowed=False,
                reason=f"planning writes need {PLANNING_AUTONOMY} autonomy, not {autonomy}",
            )
        return self._reach(team_id)


def planning_reach(
    policy: PlanningPolicy, tracker: TrackerScope, scope: Scope | None
) -> PlanningPolicy:
    """Narrow the planning policy to what one SME may plan.

    Args:
        policy: The workspace's planning policy.
        tracker: The SME's tracker scope.
        scope: The issues the SME owns, or None when it owns none.

    Returns:
        The policy widened to every team for the workspace hub, limited to its own team
        for a team hub, and limited to the projects it owns for every other SME.
    """
    if tracker.kind is TrackerScopeKind.WORKSPACE:
        return replace(policy, every_team=True)
    if tracker.kind is TrackerScopeKind.TEAM:
        key = tracker.id.casefold()
        teams = frozenset(team for team in policy.opted_in_teams if team.casefold() == key)
        return replace(policy, opted_in_teams=teams)
    return replace(policy, projects=frozenset() if scope is None else scope.project_ids)
