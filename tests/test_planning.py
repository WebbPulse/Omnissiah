"""Tests for the planning-write policy over opted-in teams and `omni:off` projects."""

import pytest

from omnissiah.core.manifest import Autonomy, TrackerScopeKind
from omnissiah.core.planning import PlanningPolicy

POLICY = PlanningPolicy(
    opted_in_teams=frozenset({"team-a", "team-b"}),
    opted_out_projects=frozenset({"proj-off"}),
)


def test_move_within_opted_in_team_is_allowed() -> None:
    """A move between open projects in an opted-in team goes ahead."""
    decision = POLICY.move(Autonomy.PROPOSE, "team-b", ("proj-1", "proj-2"))
    assert decision.allowed
    assert decision.reason == ""
    assert decision.blocker is None


def test_move_without_projects_is_allowed() -> None:
    """A pull from no project into an open one goes ahead."""
    assert POLICY.move(Autonomy.ACT, "team-a", (None, "proj-1")).allowed


def test_move_in_team_not_opted_in_names_the_team() -> None:
    """A move in a team that is not opted in is refused and names the team."""
    decision = POLICY.move(Autonomy.ACT, "team-x", ("proj-1", "proj-2"))
    assert not decision.allowed
    assert decision.blocker == "team-x"
    assert "team-x" in decision.reason


def test_move_out_of_opted_out_project_names_the_project() -> None:
    """A move whose source project is marked omni:off is refused and names it."""
    decision = POLICY.move(Autonomy.PROPOSE, "team-a", ("proj-off", "proj-1"))
    assert not decision.allowed
    assert decision.blocker == "proj-off"
    assert "proj-off" in decision.reason
    assert "omni:off" in decision.reason


def test_move_into_opted_out_project_names_the_project() -> None:
    """A move whose target project is marked omni:off is refused and names it."""
    decision = POLICY.move(Autonomy.PROPOSE, "team-a", ("proj-1", "proj-off"))
    assert not decision.allowed
    assert decision.blocker == "proj-off"


@pytest.mark.parametrize("kind", [TrackerScopeKind.PROJECT, TrackerScopeKind.INITIATIVE])
def test_create_in_opted_in_team_is_allowed(kind: TrackerScopeKind) -> None:
    """Creating a project or an initiative in an opted-in team goes ahead."""
    assert POLICY.create(Autonomy.PROPOSE, "team-a", kind).allowed


@pytest.mark.parametrize("kind", [TrackerScopeKind.PROJECT, TrackerScopeKind.INITIATIVE])
def test_create_in_team_not_opted_in_names_the_team(kind: TrackerScopeKind) -> None:
    """Creating a project or an initiative outside the opted-in teams is refused."""
    decision = POLICY.create(Autonomy.ACT, "team-x", kind)
    assert not decision.allowed
    assert decision.blocker == "team-x"


@pytest.mark.parametrize("kind", [TrackerScopeKind.WORKSPACE, TrackerScopeKind.ADHOC])
def test_create_rejects_other_kinds(kind: TrackerScopeKind) -> None:
    """Only projects and initiatives are planned creations."""
    with pytest.raises(ValueError, match="cannot plan"):
        POLICY.create(Autonomy.ACT, "team-a", kind)


def test_observe_autonomy_is_too_low() -> None:
    """An observe SME may make no planning write, even in an opted-in team."""
    move = POLICY.move(Autonomy.OBSERVE, "team-a", ("proj-1", "proj-2"))
    create = POLICY.create(Autonomy.OBSERVE, "team-a", TrackerScopeKind.PROJECT)
    for decision in (move, create):
        assert not decision.allowed
        assert decision.blocker is None
        assert "propose" in decision.reason


def test_shadow_reaches_propose() -> None:
    """A shadow SME's planning writes pass, since they are only recorded."""
    assert POLICY.move(Autonomy.SHADOW, "team-a", ("proj-1", "proj-2")).allowed
