"""Tests for the fields an SME files an issue with and reads back, and `list_milestones`."""

from __future__ import annotations

import json
from datetime import date
from typing import cast

import pytest

from omnissiah.core import AuditOutcome, IssueKey, ProjectMilestone, StatusCategory
from omnissiah.core.manifest import Autonomy
from omnissiah.core.registry import TrackerProject
from tests.test_tools import ISSUE, World

pytestmark = [pytest.mark.anyio, pytest.mark.component]


def _world(autonomy: Autonomy = Autonomy.PROPOSE) -> World:
    """Build a project SME whose own project OMNI has an open and a completed milestone.

    Args:
        autonomy: The SME's autonomy.

    Returns:
        The world.
    """
    world = World(autonomy)
    world.tracker.add_project(TrackerProject("OMNI", "Omnissiah", team_keys=frozenset({"OMNI"})))
    world.tracker.project_milestones["OMNI"] = [
        ProjectMilestone("ms-done", "Shipped", completed=True, target_date=date(2026, 11, 1)),
        ProjectMilestone("ms-open", "Next", target_date=date(2026, 12, 20)),
    ]
    return world


def _schema(world: World, name: str) -> dict[str, object]:
    """Find a tool's input schema.

    Args:
        world: The world.
        name: The tool's name.

    Returns:
        The tool's JSON Schema.
    """
    tool = next(tool for tool in world.toolset.tools if tool.name == name)
    return cast("dict[str, object]", tool.input_schema)


def test_every_required_argument_is_a_property_of_its_tool() -> None:
    """A schema never requires an argument it does not describe."""
    world = World(Autonomy.ACT)
    for tool in world.toolset.tools:
        schema = cast("dict[str, object]", tool.input_schema)
        properties = cast("dict[str, object]", schema["properties"])
        required = cast("list[str]", schema.get("required", []))
        assert set(required) <= set(properties), tool.name


def test_filing_schemas_offer_status_and_milestone() -> None:
    """Both filing tools require an estimate and take a status and milestone."""
    world = World(Autonomy.ACT)
    create = _schema(world, "create_issue")
    assert set(cast("list[str]", create["required"])) == {"title", "estimate", "priority"}
    assert {"status", "milestone_id", "triage", "blocks"} <= set(
        cast("dict[str, object]", create["properties"])
    )
    follow_up = _schema(world, "file_follow_up")
    assert set(cast("list[str]", follow_up["required"])) == {"issue", "title", "estimate"}
    assert {"status", "milestone_id"} <= set(cast("dict[str, object]", follow_up["properties"]))


def test_create_issue_says_not_to_file_mechanical_steps() -> None:
    """The create_issue description keeps mechanical steps out of the tracker."""
    world = World(Autonomy.ACT)
    (tool,) = [tool for tool in world.toolset.tools if tool.name == "create_issue"]
    assert "Do not file issues for mechanical steps" in tool.description
    assert "re-running CI" in tool.description
    assert "ask for it inline in your reply to root" in tool.description
    assert "Issues are for work that changes the product." in tool.description


async def test_create_issue_files_into_a_named_status() -> None:
    """A named status, in any case, takes the place of the team's default."""
    world = _world()
    _, error = await world.call(
        "create_issue",
        project_id="OMNI",
        title="Ready",
        estimate="S",
        priority="low",
        status="in progress",
    )
    assert not error
    issue = world.tracker.issues[IssueKey("OMNI-2")]
    assert issue.status.name == "In Progress"
    assert issue.status.category is StatusCategory.STARTED
    assert world.tracker.drafts[-1].status == "in progress"
    assert world.tracker.milestones[IssueKey("OMNI-2")] == "ms-open"


async def test_create_issue_without_a_status_lands_unstarted() -> None:
    """With no status named, an SME-filed issue skips triage for the first unstarted status."""
    world = _world()
    _, error = await world.call(
        "create_issue", project_id="OMNI", title="Plain", estimate="S", priority="low"
    )
    assert not error
    draft = world.tracker.drafts[-1]
    assert draft.status is None
    assert not draft.triage
    assert world.tracker.issues[IssueKey("OMNI-2")].status.category is StatusCategory.UNSTARTED


async def test_create_issue_with_triage_lands_in_triage() -> None:
    """Passing triage files the issue into the team's triage and leaves it there."""
    world = _world()
    _, error = await world.call(
        "create_issue",
        project_id="OMNI",
        title="Triage me",
        estimate="S",
        priority="low",
        triage=True,
    )
    assert not error
    assert world.tracker.drafts[-1].triage
    assert world.tracker.issues[IssueKey("OMNI-2")].status.category is StatusCategory.TRIAGE


async def test_create_issue_refuses_both_a_status_and_triage() -> None:
    """A status and triage together are refused, filing nothing."""
    world = _world()
    result, error = await world.call(
        "create_issue",
        project_id="OMNI",
        title="Both",
        estimate="S",
        priority="low",
        status="Todo",
        triage=True,
    )
    assert error
    assert "not both" in result
    assert world.tracker.drafts == []
    assert world.outcomes == [("create_issue", AuditOutcome.DENIED)]


async def test_create_issue_with_an_unknown_status_fails_listing_the_workflow() -> None:
    """A status the team lacks fails with the ones it has, and files nothing."""
    world = _world()
    result, error = await world.call(
        "create_issue",
        project_id="OMNI",
        title="Odd",
        estimate="S",
        priority="low",
        status="Shipping",
    )
    assert error
    assert "team OMNI has no status 'Shipping'" in result
    assert "Todo" in result
    assert world.tracker.drafts == []
    assert world.outcomes == [("create_issue", AuditOutcome.FAILED)]


async def test_create_issue_may_name_a_completed_milestone() -> None:
    """A named milestone of the project is used even when it is completed."""
    world = _world()
    _, error = await world.call(
        "create_issue",
        project_id="OMNI",
        title="Late",
        estimate="S",
        priority="low",
        milestone_id="ms-done",
    )
    assert not error
    assert world.tracker.milestones[IssueKey("OMNI-2")] == "ms-done"


async def test_file_follow_up_takes_a_milestone_and_status() -> None:
    """A follow-up goes into the named milestone of its project and the named status."""
    world = _world()
    _, error = await world.call(
        "file_follow_up",
        issue=ISSUE,
        title="Later",
        estimate="M",
        milestone_id="ms-open",
        status="In Progress",
    )
    assert not error
    created = IssueKey("OMNI-2")
    assert world.tracker.milestones[created] == "ms-open"
    assert world.tracker.issues[created].status.category is StatusCategory.STARTED


async def test_file_follow_up_takes_the_only_open_milestone_unless_named() -> None:
    """A follow-up with no milestone named goes into its project's one open milestone."""
    world = _world()
    _, error = await world.call("file_follow_up", issue=ISSUE, title="Later", estimate="S")
    assert not error
    assert world.tracker.milestones[IssueKey("OMNI-2")] == "ms-open"
    assert world.tracker.drafts[-1].estimate == "S"
    assert world.tracker.drafts[-1].status is None


async def test_file_follow_up_refuses_a_missing_estimate() -> None:
    """A follow-up with no estimate is refused with the sizes to pick from, filing nothing."""
    world = _world()
    result, error = await world.call("file_follow_up", issue=ISSUE, title="Later")
    assert error
    assert "every issue needs a T-shirt estimate" in result
    assert world.tracker.drafts == []
    assert world.outcomes == [("file_follow_up", AuditOutcome.DENIED)]


async def test_file_follow_up_needs_a_milestone_when_several_are_open() -> None:
    """A project with several open milestones makes the follow-up name one."""
    world = _world()
    world.tracker.project_milestones["OMNI"].append(
        ProjectMilestone("ms-later", "Later", target_date=date(2027, 1, 20))
    )
    result, error = await world.call("file_follow_up", issue=ISSUE, title="Later", estimate="S")
    assert error
    assert "project OMNI has several open milestones" in result
    assert "`ms-later` (Later)" in result
    assert world.tracker.drafts == []
    assert world.outcomes == [("file_follow_up", AuditOutcome.DENIED)]


async def test_file_follow_up_refuses_a_milestone_of_another_project() -> None:
    """A milestone that is not one of the landing project's is refused, filing nothing."""
    world = _world()
    result, error = await world.call(
        "file_follow_up", issue=ISSUE, title="Later", estimate="S", milestone_id="ms-elsewhere"
    )
    assert error
    assert "milestone ms-elsewhere is not one of project OMNI's milestones" in result
    assert "`ms-open` (Next)" in result
    assert world.tracker.drafts == []
    assert world.outcomes == [("file_follow_up", AuditOutcome.DENIED)]


async def test_list_milestones_reads_a_project_in_scope() -> None:
    """Every milestone comes back with its id, name, target date and completion."""
    world = _world(Autonomy.OBSERVE)
    text, error = await world.call("list_milestones", project_id="OMNI")
    assert not error
    assert json.loads(text) == [
        {
            "milestone_id": "ms-done",
            "name": "Shipped",
            "target_date": "2026-11-01",
            "completed": True,
        },
        {
            "milestone_id": "ms-open",
            "name": "Next",
            "target_date": "2026-12-20",
            "completed": False,
        },
    ]
    assert world.outcomes == [("list_milestones", AuditOutcome.DONE)]


async def test_list_milestones_outside_the_smes_scope_is_denied() -> None:
    """Another project's milestones cannot be read."""
    world = _world(Autonomy.OBSERVE)
    world.tracker.add_project(TrackerProject("WEB", "Site", team_keys=frozenset({"WEB"})))
    world.tracker.project_milestones["WEB"] = [ProjectMilestone("ms-web", "Their plan")]
    text, error = await world.call("list_milestones", project_id="WEB")
    assert error
    assert "project WEB is outside this SME's tracker scope" in text
    assert "Their plan" not in text
    assert world.outcomes == [("list_milestones", AuditOutcome.DENIED)]


async def test_get_issue_returns_its_planning_fields() -> None:
    """An issue reads with its status, project, milestone and estimate, each with a name."""
    world = _world(Autonomy.OBSERVE)
    world.tracker.milestones[ISSUE] = "ms-open"
    world.tracker.estimates[ISSUE] = "M"
    text, error = await world.call("get_issue", issue=ISSUE)
    assert not error
    issue = json.loads(text)
    assert issue["status"] == {"name": "Todo", "category": "unstarted"}
    assert (issue["project_id"], issue["project_name"]) == ("OMNI", "Omnissiah")
    assert (issue["milestone_id"], issue["milestone_name"]) == ("ms-open", "Next")
    assert issue["estimate"] == "M"
    assert world.outcomes == [("get_issue", AuditOutcome.DONE)]


async def test_get_issue_reports_an_unplanned_issue_as_such() -> None:
    """An issue with no milestone or estimate reads them as null."""
    world = _world(Autonomy.OBSERVE)
    text, error = await world.call("get_issue", issue=ISSUE)
    assert not error
    issue = json.loads(text)
    assert issue["project_name"] == "Omnissiah"
    assert issue["milestone_id"] is None
    assert issue["milestone_name"] is None
    assert issue["estimate"] is None
