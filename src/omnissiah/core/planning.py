"""Where an SME may make planning writes: any opted-in team, except projects marked off.

Planning writes (moving or pulling an issue between projects, creating a project or an
initiative) are not held to the SME's own tracker scope. They are allowed in any team the
workspace has opted in, unless a project the write touches is marked `omni:off`, and only
for an SME at `propose` autonomy or higher. A shadow SME reaches `propose`, since its
writes are only recorded. The caller supplies the opted-in teams and the opted-out
projects, and turns a refusal into its own denial error.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnissiah.core.manifest import Autonomy, TrackerScopeKind
from omnissiah.core.registry import AUTONOMY_ORDER

if TYPE_CHECKING:
    from collections.abc import Iterable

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


@dataclass(frozen=True, slots=True)
class PlanningPolicy:
    """Decide planning writes from the opted-in teams and the projects marked `omni:off`.

    Attributes:
        opted_in_teams: The tracker IDs of the teams opted in to Omnissiah.
        opted_out_projects: The tracker IDs of the projects marked `omni:off`.
    """

    opted_in_teams: frozenset[str]
    opted_out_projects: frozenset[str] = frozenset()

    def move(
        self, autonomy: Autonomy, team_id: str, projects: Iterable[str | None]
    ) -> PlanningDecision:
        """Decide a move or pull of an issue between projects.

        Args:
            autonomy: The acting SME's autonomy.
            team_id: The tracker ID of the issue's team.
            projects: The source and target project IDs; None stands for no project.

        Returns:
            The decision, naming the team or project that blocked a refusal.
        """
        decision = self._team(autonomy, team_id)
        if not decision.allowed:
            return decision
        for project_id in projects:
            if project_id is not None and project_id in self.opted_out_projects:
                return PlanningDecision(
                    allowed=False,
                    reason=f"project {project_id} is marked omni:off",
                    blocker=project_id,
                )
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
        if team_id not in self.opted_in_teams:
            return PlanningDecision(
                allowed=False,
                reason=f"team {team_id} is not opted in to Omnissiah",
                blocker=team_id,
            )
        return ALLOWED
