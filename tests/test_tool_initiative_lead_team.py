"""Tests for setting an initiative's lead team, and naming one for a new initiative."""

from __future__ import annotations

from dataclasses import replace

import pytest

from omnissiah.core import AgentId, AuditOutcome
from omnissiah.core.manifest import Autonomy
from omnissiah.core.planning import PlanningPolicy
from omnissiah.core.registry import TrackerInitiative, TrackerProject
from omnissiah.tools import SmeToolset
from tests.test_tools import HUB, ISSUE, SME, World

pytestmark = [pytest.mark.anyio, pytest.mark.component]

OPTED_IN = frozenset({"OMNI", "WEB"})
REFUSED = "denied: the planning policy refuses this: "


def _world(policy: PlanningPolicy, *, agent_id: AgentId = HUB) -> World:
    """Build an SME world gated by the given planning policy.

    Args:
        policy: The planning policy.
        agent_id: The SME.

    Returns:
        The world, with a Platform initiative and a Web project on the tracker.
    """
    world = World(Autonomy.PROPOSE, agent_id=agent_id)
    world.context = replace(world.context, planning=policy)
    world.toolset = SmeToolset(world.context, world.audit, clock=world.clock)
    world.tracker.add_initiative(TrackerInitiative(initiative_id="i-1", name="Platform"))
    world.tracker.add_project(TrackerProject("p-web", "Web", team_keys=frozenset({"WEB"})))
    return world


def _hub() -> World:
    """Build the workspace hub SME, whose policy reaches the opted-in teams.

    Returns:
        The world.
    """
    return _world(PlanningPolicy(OPTED_IN))


def _named(world: World, name: str) -> TrackerInitiative:
    """Find the one stored initiative with a name.

    Args:
        world: The world.
        name: The initiative's name.

    Returns:
        The initiative.
    """
    (found,) = [item for item in world.tracker.initiatives.values() if item.name == name]
    return found


def test_only_a_hub_gets_set_initiative_lead_team() -> None:
    """A hub's policy is limited to no projects; a project SME's is, so it gets no tool."""
    hub = {tool.name for tool in _hub().toolset.tools}
    project = _world(PlanningPolicy(OPTED_IN, projects=frozenset({"OMNI"})), agent_id=SME)
    assert "set_initiative_lead_team" in hub
    assert "set_initiative_lead_team" not in {tool.name for tool in project.toolset.tools}


async def test_set_initiative_lead_team_sets_the_team_and_says_so() -> None:
    """A workspace initiative is given a lead team, and the change is posted."""
    world = _hub()
    _, error = await world.call(
        "set_initiative_lead_team", issue=ISSUE, initiative_id="i-1", lead_team="WEB"
    )
    assert not error
    assert world.tracker.initiatives["i-1"].lead_team_key == "WEB"
    assert world.tracker.comments[ISSUE][-1].body == (
        f"**Lead team** of initiative `i-1` (Platform) set to led by team `WEB` by `{HUB}`"
    )
    assert world.outcomes == [("set_initiative_lead_team", AuditOutcome.DONE)]


async def test_set_initiative_lead_team_without_a_team_makes_it_workspace_level() -> None:
    """Omitting the lead team clears it, leaving a workspace initiative."""
    world = _hub()
    world.tracker.add_initiative(
        TrackerInitiative(initiative_id="i-1", name="Platform", lead_team_key="WEB")
    )
    _, error = await world.call("set_initiative_lead_team", issue=ISSUE, initiative_id="i-1")
    assert not error
    assert world.tracker.initiatives["i-1"].lead_team_key is None
    assert "set to a workspace initiative" in world.tracker.comments[ISSUE][-1].body


async def test_set_initiative_lead_team_refuses_a_change_that_changes_nothing() -> None:
    """Clearing the lead team of a workspace initiative is denied."""
    world = _hub()
    result, error = await world.call("set_initiative_lead_team", issue=ISSUE, initiative_id="i-1")
    assert error
    assert result == "denied: initiative i-1 is already a workspace initiative"
    assert world.outcomes == [("set_initiative_lead_team", AuditOutcome.DENIED)]


async def test_set_initiative_lead_team_refuses_a_team_the_policy_does_not_reach() -> None:
    """A lead team outside the opted-in teams is refused, and nothing changes."""
    world = _hub()
    result, error = await world.call(
        "set_initiative_lead_team", issue=ISSUE, initiative_id="i-1", lead_team="ENG"
    )
    assert error
    assert result == f"{REFUSED}team ENG is not opted in to Omnissiah"
    assert world.tracker.initiatives["i-1"].lead_team_key is None


async def test_set_initiative_lead_team_of_a_missing_initiative_is_not_found() -> None:
    """An initiative the tracker does not list is reported as not found."""
    world = _hub()
    result, error = await world.call(
        "set_initiative_lead_team", issue=ISSUE, initiative_id="i-9", lead_team="WEB"
    )
    assert error
    assert result == "not found: initiative i-9 does not exist in the tracker"


async def test_link_initiative_creates_a_new_initiative_led_by_a_team() -> None:
    """A new initiative may be named with a lead team."""
    world = _hub()
    _, error = await world.call(
        "link_initiative",
        issue=ISSUE,
        project_id="p-web",
        initiative_name="Launch",
        initiative_lead_team="WEB",
    )
    assert not error
    created = _named(world, "Launch")
    assert created.lead_team_key == "WEB"
    assert created.project_ids == frozenset({"p-web"})


async def test_link_initiative_creates_a_workspace_initiative_by_default() -> None:
    """With no lead team named, the new initiative is led by no team."""
    world = _hub()
    _, error = await world.call(
        "link_initiative", issue=ISSUE, project_id="p-web", initiative_name="Launch"
    )
    assert not error
    created = _named(world, "Launch")
    assert created.lead_team_key is None


async def test_link_initiative_refuses_a_lead_team_for_an_existing_initiative() -> None:
    """A lead team only applies to a new initiative; an existing one uses the other tool."""
    world = _hub()
    result, error = await world.call(
        "link_initiative",
        issue=ISSUE,
        project_id="p-web",
        initiative_id="i-1",
        initiative_lead_team="WEB",
    )
    assert error
    assert "use set_initiative_lead_team" in result
    assert world.tracker.initiatives["i-1"].project_ids == frozenset()
