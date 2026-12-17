"""Tests for `create_issue`, a project SME's standalone issue in its own project."""

from __future__ import annotations

import pytest

from omnissiah.core import (
    AuditOutcome,
    Issue,
    IssueKey,
    IssuePriority,
    ProjectMilestone,
    RelationKind,
    Scope,
    Status,
    StatusCategory,
)
from omnissiah.core.manifest import Autonomy
from omnissiah.core.registry import TrackerProject
from tests.test_tools import HUB, INITIATIVE, ISSUE, SME, World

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
        "create_issue",
        project_id="OMNI",
        title="New work",
        body="Do it",
        priority="high",
        estimate="M",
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
    _, error = await world.call(
        "create_issue", project_id="OMNI", title="Plat", team="PLAT", estimate="S", priority="low"
    )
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
    await world.call("create_issue", project_id="OMNI", title="Part", estimate="S", priority="low")
    assert world.tracker.drafts == []
    assert world.outcomes == [("create_issue", outcome)]


async def test_a_shadow_sme_is_refused_another_smes_project_the_same() -> None:
    """The own-project check runs before a shadow SME's call is recorded."""
    world = _world(Autonomy.SHADOW)
    result, error = await world.call("create_issue", project_id="WEB", title="Sneak")
    assert error
    assert "propose_restructure" in result
    assert world.outcomes == [("create_issue", AuditOutcome.DENIED)]


async def test_create_issue_needs_a_t_shirt_estimate() -> None:
    """A missing or unknown estimate is refused with the sizes to pass, filing nothing."""
    world = _world()
    result, error = await world.call("create_issue", project_id="OMNI", title="Unsized")
    assert error
    assert "pass estimate as one of XS, S, M, L, XL" in result
    result, error = await world.call(
        "create_issue", project_id="OMNI", title="Unsized", estimate="huge"
    )
    assert error
    assert "estimate 'huge' is not a T-shirt size" in result
    assert world.tracker.drafts == []
    assert world.outcomes == [
        ("create_issue", AuditOutcome.DENIED),
        ("create_issue", AuditOutcome.DENIED),
    ]


async def test_create_issue_stores_the_estimate_upper_cased() -> None:
    """A lower-case size is stored as its T-shirt size."""
    world = _world()
    _, error = await world.call(
        "create_issue", project_id="OMNI", title="Sized", estimate="m", priority="low"
    )
    assert not error
    assert world.tracker.estimates[IssueKey("OMNI-2")] == "M"


async def test_create_issue_takes_the_projects_only_open_milestone() -> None:
    """With one open milestone, the issue goes into it and a completed one is passed over."""
    world = _world()
    world.tracker.project_milestones["OMNI"] = [
        ProjectMilestone("ms-done", "Shipped", completed=True),
        ProjectMilestone("ms-open", "Next"),
    ]
    result, error = await world.call(
        "create_issue", project_id="OMNI", title="Planned", estimate="L", priority="low"
    )
    assert not error
    assert '"milestone_id": "ms-open"' in result
    assert world.tracker.milestones[IssueKey("OMNI-2")] == "ms-open"
    assert world.tracker.estimates[IssueKey("OMNI-2")] == "L"


async def test_create_issue_files_without_a_milestone_when_none_is_open() -> None:
    """A project with no open milestone files the issue without one."""
    world = _world()
    world.tracker.project_milestones["OMNI"] = [
        ProjectMilestone("ms-done", "Shipped", completed=True)
    ]
    _, error = await world.call(
        "create_issue", project_id="OMNI", title="Loose", estimate="S", priority="low"
    )
    assert not error
    assert IssueKey("OMNI-2") not in world.tracker.milestones


async def test_create_issue_needs_a_milestone_when_several_are_open() -> None:
    """Several open milestones need one named, from the project's own."""
    world = _world()
    world.tracker.project_milestones["OMNI"] = [
        ProjectMilestone("ms-1", "Alpha"),
        ProjectMilestone("ms-2", "Beta"),
    ]
    result, error = await world.call(
        "create_issue", project_id="OMNI", title="Which", estimate="M", priority="low"
    )
    assert error
    assert "project OMNI has several open milestones" in result
    assert "pass milestone_id as one of `ms-1` (Alpha), `ms-2` (Beta)" in result
    result, error = await world.call(
        "create_issue",
        project_id="OMNI",
        title="Which",
        estimate="M",
        priority="low",
        milestone_id="ms-9",
    )
    assert error
    assert "milestone ms-9 is not one of project OMNI's milestones" in result
    assert world.tracker.drafts == []
    _, error = await world.call(
        "create_issue",
        project_id="OMNI",
        title="Which",
        estimate="M",
        priority="low",
        milestone_id="ms-2",
    )
    assert not error
    assert world.tracker.milestones[IssueKey("OMNI-2")] == "ms-2"


async def test_create_issue_needs_a_priority() -> None:
    """A missing priority is refused with the levels to pass, filing nothing."""
    world = _world()
    result, error = await world.call(
        "create_issue", project_id="OMNI", title="Urgent?", estimate="S"
    )
    assert error
    assert "every issue needs a priority; pass priority as one of" in result
    assert world.tracker.drafts == []
    assert world.outcomes == [("create_issue", AuditOutcome.DENIED)]


async def test_create_issue_records_what_it_blocks() -> None:
    """Each issue in blocks is blocked by the new issue, read back from both sides."""
    world = _world()
    result, error = await world.call(
        "create_issue",
        project_id="OMNI",
        title="Blocker",
        estimate="S",
        priority="high",
        blocks=[ISSUE, ISSUE],
    )
    assert not error
    created = IssueKey("OMNI-2")
    assert world.tracker.relations[created] == {(RelationKind.BLOCKS, ISSUE)}
    assert (RelationKind.BLOCKED_BY, created) in world.tracker.relations[ISSUE]
    assert f'"blocks": ["{ISSUE}"]' in result


async def test_create_issue_refuses_blocking_an_issue_outside_its_scope() -> None:
    """A blocked issue the SME may not touch is refused before anything is filed."""
    world = _world()
    todo = Status("Todo", StatusCategory.UNSTARTED)
    world.tracker.add_issue(Issue(IssueKey("WEB-1"), "Theirs", todo, project_id="WEB"))
    result, error = await world.call(
        "create_issue",
        project_id="OMNI",
        title="Blocker",
        estimate="S",
        priority="high",
        blocks=["WEB-1"],
    )
    assert error
    assert "issue WEB-1 is outside this SME's tracker scope" in result
    assert world.tracker.drafts == []
