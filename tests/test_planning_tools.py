"""Tests for the SME planning tools and the planning policy that gates them."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.core import (
    AuditOutcome,
    Event,
    Issue,
    IssueKey,
    IssuePriority,
    RelationKind,
    Status,
    StatusCategory,
    WakeReason,
)
from omnissiah.core.manifest import DEFAULT_CONSULT_TIMEOUT, Autonomy
from omnissiah.core.planning import PlanningPolicy
from omnissiah.core.registry import TrackerInitiative, TrackerProject
from omnissiah.tools import SmeToolset
from omnissiah.tools.toolset import FILED_SOURCE, PLANNING_TOOLS
from tests.test_tools import ISSUE, SME, World

if TYPE_CHECKING:
    from collections.abc import Mapping

pytestmark = [pytest.mark.anyio, pytest.mark.component]

OPTED_IN = frozenset({"OMNI", "WEB"})
REFUSED = "denied: the planning policy refuses this: "


def _planning(autonomy: Autonomy, *, opted_out: frozenset[str] = frozenset()) -> World:
    """Build an SME world whose OMNI and WEB teams are opted in to planning.

    Args:
        autonomy: The SME's autonomy.
        opted_out: The projects marked `omni:off`.

    Returns:
        The world, with the planning tools offered.
    """
    world = World(autonomy)
    world.context = replace(
        world.context, planning=PlanningPolicy(OPTED_IN, opted_out_projects=opted_out)
    )
    world.toolset = SmeToolset(world.context, world.audit, clock=world.clock)
    return world


def _add(world: World, key: str, project_id: str | None, title: str = "Other") -> IssueKey:
    """Store an unstarted issue in the world's tracker.

    Args:
        world: The world.
        key: The issue's key.
        project_id: Its project, or None for none.
        title: Its title.

    Returns:
        The issue's key.
    """
    issue_key = IssueKey(key)
    world.tracker.add_issue(
        Issue(issue_key, title, Status("Todo", StatusCategory.UNSTARTED), project_id=project_id)
    )
    return issue_key


async def _apply_plan(world: World, step: Mapping[str, object]) -> list[Event]:
    """Propose a one-step restructure, let its consultation time out, and apply it.

    Args:
        world: The world.
        step: The plan step, a planning tool and its arguments.

    Returns:
        The wakes the applied filings queued for the SMEs of the projects they filed into.
    """
    _, error = await world.call(
        "propose_restructure", issue=ISSUE, summary="It is their work.", steps=[step]
    )
    assert not error
    world.clock.advance(DEFAULT_CONSULT_TIMEOUT + timedelta(minutes=1))
    _, error = await world.call("apply_restructure", issue=ISSUE)
    assert not error
    return [event for event in world.toolset.requests if event.source == FILED_SOURCE]


def _last_note(world: World, key: IssueKey) -> str:
    """Read the latest comment on an issue.

    Args:
        world: The world.
        key: The issue's key.

    Returns:
        The comment's body.
    """
    return world.tracker.comments[key][-1].body


def test_planning_tools_are_offered_only_while_a_team_is_opted_in() -> None:
    """With no team opted in the planning tools are hidden; once one is, all are offered."""
    hidden = {tool.name for tool in World(Autonomy.PROPOSE).toolset.tools}
    offered = {tool.name for tool in _planning(Autonomy.PROPOSE).toolset.tools}
    assert not hidden & PLANNING_TOOLS
    assert offered >= PLANNING_TOOLS


async def test_search_issues_reads_an_opted_in_team_at_observe() -> None:
    """A search needs only observe autonomy and an opted-in team."""
    world = _planning(Autonomy.OBSERVE)
    _add(world, "WEB-1", "WEB", "Build the web form")
    result, error = await world.call("search_issues", team="WEB", query="web form")
    assert not error
    assert '"key": "WEB-1"' in result
    assert world.outcomes == [("search_issues", AuditOutcome.DONE)]


async def test_search_issues_refuses_a_team_that_is_not_opted_in() -> None:
    """Searching a team outside the opted-in set is denied with the reason."""
    world = _planning(Autonomy.PROPOSE)
    result, error = await world.call("search_issues", team="ENG", query="anything")
    assert error
    assert result == f"{REFUSED}team ENG is not opted in to Omnissiah"
    assert world.outcomes == [("search_issues", AuditOutcome.DENIED)]


async def test_file_into_project_moves_the_issue_and_says_so() -> None:
    """Filing moves the issue into the project and milestone and posts what moved."""
    world = _planning(Autonomy.PROPOSE)
    _, error = await world.call(
        "file_into_project",
        issue=ISSUE,
        project_id="LAB",
        milestone_id="m-1",
        reason="It is lab work.",
    )
    assert not error
    assert world.tracker.issues[ISSUE].project_id == "LAB"
    assert world.tracker.milestones[ISSUE] == "m-1"
    assert _last_note(world, ISSUE) == (
        f"**Filed** by `{SME}` from project `OMNI` into project `LAB`, milestone `m-1`"
        "\n\nIt is lab work."
    )
    assert world.outcomes == [("file_into_project", AuditOutcome.DONE)]
    assert world.toolset.requests == ()


async def test_file_into_project_wakes_the_sme_of_the_project() -> None:
    """Filing an issue into a project another scope owns wakes that project's SME."""
    world = _planning(Autonomy.PROPOSE)
    step = {"tool": "file_into_project", "arguments": {"issue": str(ISSUE), "project_id": "WEB"}}
    (event,) = await _apply_plan(world, step)
    assert event.agent_id == "project-WEB"
    assert event.reason is WakeReason.ISSUE_ENTERED_SCOPE
    assert event.issue == ISSUE
    assert f"`{SME}`" in event.subject


async def test_pull_into_project_wakes_the_sme_once_per_moved_issue() -> None:
    """Each issue pulled into another SME's project wakes that SME on it."""
    world = _planning(Autonomy.PROPOSE)
    loose = _add(world, "OMNI-2", None)
    step = {
        "tool": "pull_into_project",
        "arguments": {"project_id": "WEB", "issues": [str(ISSUE), str(loose)]},
    }
    wakes = await _apply_plan(world, step)
    assert [(event.agent_id, event.issue) for event in wakes] == [
        ("project-WEB", ISSUE),
        ("project-WEB", loose),
    ]
    assert len({event.event_id for event in wakes}) == 2


async def test_file_into_project_refuses_a_move_that_changes_nothing() -> None:
    """Filing an issue into the project it is already in, with no milestone, is denied."""
    world = _planning(Autonomy.PROPOSE)
    result, error = await world.call("file_into_project", issue=ISSUE, project_id="OMNI")
    assert error
    assert result == f"denied: issue {ISSUE} is already in project OMNI"
    assert world.tracker.comments.get(ISSUE, []) == []


async def test_planning_writes_reach_issues_outside_the_smes_own_scope() -> None:
    """A planning tool may touch any opted-in team's issue in a project no other SME owns."""
    world = _planning(Autonomy.PROPOSE)
    web = _add(world, "WEB-1", "LAB")
    _, error = await world.call("file_into_project", issue=web, project_id="OMNI")
    assert not error
    assert world.tracker.issues[web].project_id == "OMNI"


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ({"issue": "ENG-1", "project_id": "OMNI"}, "team ENG is not opted in to Omnissiah"),
        ({"issue": "OMNI-1", "project_id": "WEB"}, "project WEB is marked omni:off"),
    ],
)
async def test_file_into_project_is_refused_outside_the_policy(
    arguments: dict[str, object], reason: str
) -> None:
    """A team not opted in, or a project marked omni:off, refuses the move with its reason."""
    world = _planning(Autonomy.PROPOSE, opted_out=frozenset({"WEB"}))
    _add(world, "ENG-1", "ENG")
    result, error = await world.call("file_into_project", **arguments)
    assert error
    assert result == f"{REFUSED}{reason}"
    assert world.tracker.issues[ISSUE].project_id == "OMNI"
    assert world.tracker.issues[IssueKey("ENG-1")].project_id == "ENG"
    assert world.outcomes == [("file_into_project", AuditOutcome.DENIED)]


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("file_into_project", {"issue": "OMNI-1", "project_id": "WEB"}),
        ("decompose", {"issue": "OMNI-1", "sub_issues": [{"title": "Part"}]}),
        ("create_project", {"issue": "OMNI-1", "name": "Planner"}),
        ("link_initiative", {"issue": "OMNI-1", "project_id": "p", "initiative_name": "I"}),
        ("mark_duplicate", {"issue": "OMNI-1", "original": "OMNI-2"}),
        ("pull_into_project", {"project_id": "WEB", "issues": ["OMNI-1"]}),
        ("edit_issue", {"issue": "OMNI-1", "title": "New"}),
    ],
)
async def test_planning_writes_need_propose(tool: str, arguments: dict[str, object]) -> None:
    """An observing SME is refused every planning write before anything happens."""
    world = _planning(Autonomy.OBSERVE)
    result, error = await world.call(tool, **arguments)
    assert error
    assert result == f"denied: {tool} needs propose autonomy; this SME has observe"
    assert world.tracker.issues[ISSUE].project_id == "OMNI"
    assert world.tracker.issues[ISSUE].title == "Build it"
    assert world.outcomes == [(tool, AuditOutcome.DENIED)]


async def test_shadow_records_a_planning_write_without_performing_it() -> None:
    """A shadow SME's allowed planning write is recorded, and nothing moves."""
    world = _planning(Autonomy.SHADOW)
    result, error = await world.call("file_into_project", issue=ISSUE, project_id="LAB")
    assert not error
    assert result.startswith("shadow: file_into_project was recorded, not performed.")
    assert world.tracker.issues[ISSUE].project_id == "OMNI"
    assert world.tracker.comments.get(ISSUE, []) == []
    assert world.outcomes == [("file_into_project", AuditOutcome.SHADOWED)]


async def test_shadow_is_still_refused_outside_the_policy() -> None:
    """The policy runs before shadow recording, so a shadow SME sees the real refusal."""
    world = _planning(Autonomy.SHADOW, opted_out=frozenset({"WEB"}))
    result, error = await world.call("file_into_project", issue=ISSUE, project_id="WEB")
    assert error
    assert result == f"{REFUSED}project WEB is marked omni:off"
    assert world.outcomes == [("file_into_project", AuditOutcome.DENIED)]


async def test_decompose_files_sub_issues_and_lists_them_on_the_parent() -> None:
    """Each sub-issue lands under the parent in its project, and the SME keeps them."""
    world = _planning(Autonomy.PROPOSE)
    _, error = await world.call(
        "decompose",
        issue=ISSUE,
        sub_issues=[{"title": "Part one", "body": "Do it", "priority": "high"}, {"title": "Two"}],
    )
    assert not error
    first, second = IssueKey("OMNI-2"), IssueKey("OMNI-3")
    for child in (first, second):
        assert world.tracker.issues[child].parent == ISSUE
        assert world.tracker.issues[child].project_id == "OMNI"
    assert world.tracker.issues[first].body == "Do it"
    assert world.tracker.priorities[first] is IssuePriority.HIGH
    assert _last_note(world, ISSUE) == (
        f"**Decomposed** by `{SME}` into 2 sub-issue(s)\n\n- {first}: Part one\n- {second}: Two"
    )
    assert world.audit.events[-1].detail == f"created {first}; created {second}"
    assert await world.ledger.summoned(SME) == frozenset({first, second})


async def test_decompose_refuses_an_empty_split() -> None:
    """A split with no sub-issues fails and files nothing."""
    world = _planning(Autonomy.PROPOSE)
    result, error = await world.call("decompose", issue=ISSUE, sub_issues=[])
    assert error
    assert "sub_issues must list 1 to 20 sub-issues" in result
    assert list(world.tracker.issues) == [ISSUE]


async def test_create_project_creates_it_in_the_issues_team_and_says_so() -> None:
    """A new project belongs to the issue's team, under the named initiative."""
    world = _planning(Autonomy.PROPOSE)
    world.tracker.add_initiative(TrackerInitiative("i-1", "Platform"))
    _, error = await world.call("create_project", issue=ISSUE, name="Planner", initiative_id="i-1")
    assert not error
    (project,) = [p for p in world.tracker.projects.values() if p.name == "Planner"]
    assert project.team_keys == frozenset({"OMNI"})
    assert project.project_id in world.tracker.initiatives["i-1"].project_ids
    assert _last_note(world, ISSUE) == (
        f"**Created project** `{project.project_id}` (Planner) by `{SME}` in `OMNI`, "
        "under initiative `i-1`"
    )


async def test_create_project_refuses_a_team_that_is_not_opted_in() -> None:
    """A project for a team outside the opted-in set is refused, and none is created."""
    world = _planning(Autonomy.PROPOSE)
    result, error = await world.call(
        "create_project", issue=ISSUE, name="Planner", team_keys=["OMNI", "ENG"]
    )
    assert error
    assert result == f"{REFUSED}team ENG is not opted in to Omnissiah"
    assert world.tracker.projects == {}


async def test_link_initiative_links_a_project_to_an_existing_initiative() -> None:
    """Linking puts the project under the initiative and posts the link on the issue."""
    world = _planning(Autonomy.PROPOSE)
    world.tracker.add_project(TrackerProject("p-web", "Web", team_keys=frozenset({"WEB"})))
    world.tracker.add_initiative(TrackerInitiative("i-1", "Platform"))
    _, error = await world.call(
        "link_initiative", issue=ISSUE, project_id="p-web", initiative_id="i-1"
    )
    assert not error
    assert world.tracker.initiatives["i-1"].project_ids == frozenset({"p-web"})
    note = f"**Linked** project `p-web` (Web) to initiative `i-1` (Platform) by `{SME}`"
    assert _last_note(world, ISSUE) == note


async def test_link_initiative_creates_a_new_initiative_by_name() -> None:
    """Naming an initiative instead of an ID creates it and links the project."""
    world = _planning(Autonomy.PROPOSE)
    world.tracker.add_project(TrackerProject("p-web", "Web", team_keys=frozenset({"WEB"})))
    _, error = await world.call(
        "link_initiative", issue=ISSUE, project_id="p-web", initiative_name="Launch"
    )
    assert not error
    (initiative,) = world.tracker.initiatives.values()
    assert initiative.name == "Launch"
    assert initiative.project_ids == frozenset({"p-web"})
    assert "to new initiative" in _last_note(world, ISSUE)


async def test_link_initiative_refuses_a_project_marked_off() -> None:
    """A project marked omni:off is not linked, and no initiative is created."""
    world = _planning(Autonomy.PROPOSE, opted_out=frozenset({"p-web"}))
    world.tracker.add_project(TrackerProject("p-web", "Web", team_keys=frozenset({"WEB"})))
    result, error = await world.call(
        "link_initiative", issue=ISSUE, project_id="p-web", initiative_name="Launch"
    )
    assert error
    assert result == f"{REFUSED}project p-web is marked omni:off"
    assert world.tracker.initiatives == {}


async def test_link_initiative_needs_exactly_one_initiative() -> None:
    """Naming both an initiative ID and a new name fails."""
    world = _planning(Autonomy.PROPOSE)
    world.tracker.add_project(TrackerProject("p-web", "Web", team_keys=frozenset({"WEB"})))
    result, error = await world.call(
        "link_initiative",
        issue=ISSUE,
        project_id="p-web",
        initiative_id="i-1",
        initiative_name="Launch",
    )
    assert error
    assert "give exactly one of initiative_id and initiative_name" in result


async def test_mark_duplicate_relates_points_and_cancels_without_deleting() -> None:
    """The duplicate is related to its original, told where to go, and cancelled."""
    world = _planning(Autonomy.PROPOSE)
    duplicate = _add(world, "OMNI-2", "OMNI")
    _, error = await world.call(
        "mark_duplicate", issue=duplicate, original=ISSUE, reason="Same bug."
    )
    assert not error
    assert world.tracker.relations[duplicate] == {(RelationKind.DUPLICATE_OF, ISSUE)}
    assert world.tracker.relations[ISSUE] == {(RelationKind.DUPLICATED_BY, duplicate)}
    assert _last_note(world, duplicate) == (
        f"**Duplicate** of {ISSUE}, marked by `{SME}`. Follow {ISSUE} instead; "
        "this issue is cancelled, not deleted.\n\nSame bug."
    )
    assert world.tracker.issues[duplicate].status.category is StatusCategory.CANCELLED
    assert duplicate not in world.tracker.archived_issues
    assert world.tracker.issues[ISSUE].status.category is StatusCategory.UNSTARTED


async def test_mark_duplicate_refuses_an_issue_as_its_own_duplicate() -> None:
    """An issue cannot be marked a duplicate of itself."""
    world = _planning(Autonomy.PROPOSE)
    result, error = await world.call("mark_duplicate", issue=ISSUE, original=ISSUE)
    assert error
    assert "cannot duplicate itself" in result
    assert world.tracker.relations.get(ISSUE, set()) == set()


async def test_mark_duplicate_refuses_an_original_in_a_project_marked_off() -> None:
    """Both issues are checked, so an original in an omni:off project refuses the mark."""
    world = _planning(Autonomy.PROPOSE, opted_out=frozenset({"WEB"}))
    original = _add(world, "WEB-1", "WEB")
    result, error = await world.call("mark_duplicate", issue=ISSUE, original=original)
    assert error
    assert result == f"{REFUSED}project WEB is marked omni:off"
    assert world.tracker.issues[ISSUE].status.category is StatusCategory.UNSTARTED


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("relate_issues", {"issue": "OMNI-1", "target": "OMNI-2", "kind": "duplicate_of"}),
        (
            "file_follow_up",
            {"issue": "OMNI-1", "title": "Again", "estimate": "S", "relation": "duplicated_by"},
        ),
    ],
)
async def test_link_tools_leave_duplicates_to_mark_duplicate(
    tool: str, arguments: dict[str, object]
) -> None:
    """The plain link tools refuse a duplicate relation and point to mark_duplicate."""
    world = World(Autonomy.PROPOSE)
    await world.call("create_sub_issue", issue=ISSUE, title="Part", estimate="S")
    result, error = await world.call(tool, **arguments)
    assert error
    assert "use mark_duplicate" in result
    assert world.tracker.relations.get(ISSUE, set()) == set()
    assert IssueKey("OMNI-3") not in world.tracker.issues


async def test_pull_into_project_moves_each_issue_and_skips_those_already_there() -> None:
    """Issues are pulled in with a note each; one already in the project is left alone."""
    world = _planning(Autonomy.PROPOSE)
    loose = _add(world, "OMNI-2", None)
    result, error = await world.call(
        "pull_into_project", project_id="OMNI", issues=[str(loose), str(ISSUE), str(loose)]
    )
    assert not error
    pulled = json.loads(result)
    assert [issue["key"] for issue in pulled["moved"]] == [loose]
    assert pulled["already_there"] == [ISSUE]
    assert world.tracker.issues[loose].project_id == "OMNI"
    assert len(world.tracker.comments[loose]) == 1
    assert _last_note(world, loose) == f"**Pulled** by `{SME}` from no project into project `OMNI`"
    assert world.tracker.comments.get(ISSUE, []) == []


async def test_pull_into_project_moves_nothing_when_any_issue_is_refused() -> None:
    """The policy checks every issue first, so one refusal leaves all of them in place."""
    world = _planning(Autonomy.PROPOSE, opted_out=frozenset({"WEB"}))
    loose = _add(world, "OMNI-2", None)
    web = _add(world, "WEB-1", "WEB")
    result, error = await world.call(
        "pull_into_project", project_id="OMNI", issues=[str(loose), str(web)]
    )
    assert error
    assert result == f"{REFUSED}project WEB is marked omni:off"
    assert world.tracker.issues[loose].project_id is None
    assert world.tracker.issues[web].project_id == "WEB"


async def test_edit_issue_changes_the_fields_and_says_what_changed() -> None:
    """An edit sets only the named fields and posts each change on the issue."""
    world = _planning(Autonomy.PROPOSE)
    _, error = await world.call(
        "edit_issue",
        issue=ISSUE,
        title="Build it well",
        priority="high",
        labels=["planning"],
        estimate="M",
    )
    assert not error
    edited = world.tracker.issues[ISSUE]
    assert (edited.title, edited.labels) == ("Build it well", ("planning",))
    assert world.tracker.priorities[ISSUE] is IssuePriority.HIGH
    assert world.tracker.estimates[ISSUE] == "M"
    assert _last_note(world, ISSUE) == (
        f'**Edited** by `{SME}`: set title to "Build it well"; priority to high; '
        "labels to `planning`; estimate to M"
    )


async def test_edit_issue_refuses_an_edit_that_changes_nothing() -> None:
    """An edit naming no field fails and posts nothing."""
    world = _planning(Autonomy.PROPOSE)
    result, error = await world.call("edit_issue", issue=ISSUE)
    assert error
    assert "edit_issue needs at least one of" in result
    assert world.tracker.comments.get(ISSUE, []) == []
