"""Tests for `create_issue`, a project SME's standalone issue in its own project."""

from __future__ import annotations

import pytest

from omnissiah.core import AuditOutcome, IssueKey, IssuePriority, Scope
from omnissiah.core.manifest import Autonomy
from omnissiah.core.registry import TrackerProject
from tests.test_tools import HUB, INITIATIVE, SME, World

pytestmark = [pytest.mark.anyio, pytest.mark.component]


def _world(
    autonomy: Autonomy = Autonomy.PROPOSE, *, teams: frozenset[str] = frozenset({"OMNI"})
) -> World:
    """Build a project SME whose own project OMNI belongs to the given teams.

    Args:
        autonomy: The SME's autonomy.
        teams: The team keys of the OMNI project.

    Returns:
        The world, with the OMNI and WEB projects on the tracker.
    """
    world = World(autonomy)
    world.tracker.add_project(TrackerProject("OMNI", "Omnissiah", team_keys=teams))
    world.tracker.add_project(TrackerProject("WEB", "Site", team_keys=frozenset({"WEB"})))
    return world


def test_only_a_project_sme_gets_create_issue() -> None:
    """A project SME files standalone issues; an initiative or hub SME does not."""
    assert "create_issue" in {tool.name for tool in World(Autonomy.ACT).toolset.tools}
    initiative = World(
        Autonomy.ACT, agent_id=INITIATIVE, tracker_scope=Scope(project_ids=frozenset({"OMNI"}))
    )
    assert "create_issue" not in {tool.name for tool in initiative.toolset.tools}
    assert "create_issue" not in {
        tool.name for tool in World(Autonomy.ACT, agent_id=HUB).toolset.tools
    }


async def test_create_issue_files_in_the_own_project_and_adopts_it() -> None:
    """The issue lands in the project's only team with no parent, and the SME keeps it."""
    world = _world()
    result, error = await world.call(
        "create_issue", project_id="OMNI", title="New work", body="Do it", priority="high"
    )
    assert not error
    created = IssueKey("OMNI-2")
    assert f'"key": "{created}"' in result
    issue = world.tracker.issues[created]
    assert issue.project_id == "OMNI"
    assert issue.parent is None
    assert issue.body == "Do it"
    assert world.tracker.priorities[created] is IssuePriority.HIGH
    assert await world.ledger.summoned(SME) == frozenset({created})
    assert world.outcomes == [("create_issue", AuditOutcome.DONE)]


async def test_create_issue_refuses_another_smes_project() -> None:
    """Another SME's project is refused and pointed to a restructure, filing nothing."""
    world = _world()
    result, error = await world.call("create_issue", project_id="WEB", title="Sneak")
    assert error
    assert "project WEB is not one of this SME's projects" in result
    assert "propose_restructure" in result
    assert world.tracker.drafts == []
    assert world.outcomes == [("create_issue", AuditOutcome.DENIED)]


async def test_create_issue_needs_a_team_when_the_project_has_several() -> None:
    """A multi-team project needs a team named, and only one of its own."""
    world = _world(teams=frozenset({"OMNI", "PLAT"}))
    result, error = await world.call("create_issue", project_id="OMNI", title="Which team")
    assert error
    assert "name one with team" in result
    result, error = await world.call("create_issue", project_id="OMNI", title="X", team="WEB")
    assert error
    assert "team WEB is not one of project OMNI's teams" in result
    _, error = await world.call("create_issue", project_id="OMNI", title="Plat", team="PLAT")
    assert not error
    assert [draft.team_key for draft in world.tracker.drafts] == ["PLAT"]


async def test_create_issue_with_no_project_on_the_tracker_is_not_found() -> None:
    """An own project the tracker does not list is reported as not found."""
    world = World(Autonomy.PROPOSE)
    result, error = await world.call("create_issue", project_id="OMNI", title="Lost")
    assert error
    assert "not found" in result
    assert world.tracker.drafts == []


@pytest.mark.parametrize(
    ("autonomy", "outcome"),
    [(Autonomy.OBSERVE, AuditOutcome.DENIED), (Autonomy.SHADOW, AuditOutcome.SHADOWED)],
)
async def test_create_issue_needs_propose(autonomy: Autonomy, outcome: AuditOutcome) -> None:
    """Below propose, nothing is filed and the call is refused or recorded."""
    world = _world(autonomy)
    await world.call("create_issue", project_id="OMNI", title="Part")
    assert world.tracker.drafts == []
    assert world.outcomes == [("create_issue", outcome)]


async def test_a_shadow_sme_is_refused_another_smes_project_the_same() -> None:
    """The own-project check runs before a shadow SME's call is recorded."""
    world = _world(Autonomy.SHADOW)
    result, error = await world.call("create_issue", project_id="WEB", title="Sneak")
    assert error
    assert "propose_restructure" in result
    assert world.outcomes == [("create_issue", AuditOutcome.DENIED)]
