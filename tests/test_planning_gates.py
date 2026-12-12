"""Tests for routing cross-area planning writes through restructure, and team opt-outs."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from omnissiah.core import AgentId, AuditOutcome, Issue, IssueKey, Status, StatusCategory
from omnissiah.core.manifest import Autonomy, TrackerScope, TrackerScopeKind, parse_manifest
from omnissiah.core.planning import PlanningPolicy, planning_reach
from omnissiah.core.registry import TrackerInitiative
from omnissiah.tools import SmeToolset
from tests.test_tools import ISSUE, World

if TYPE_CHECKING:
    from omnissiah.core import Comment
    from omnissiah.core.manifest import Manifest

pytestmark = [pytest.mark.anyio, pytest.mark.component]

OPTED_IN = frozenset({"OMNI", "WEB"})
WEB_SME = AgentId("project-WEB")
PLAT_SME = AgentId("initiative-PLAT")
REFUSED = "denied: the planning policy refuses this: "
OPTED_OUT_WEB = (
    f"{REFUSED}team WEB has opted out of SME planning writes; its issues and projects are "
    "planned by people only"
)
MANIFEST = parse_manifest(
    """
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos: [{repo: WebbPulse/omnissiah, paths: ["**"]}]
    checks: []
    autonomy: act
    model: claude-opus-5-5
  - id: web
    tracker: {kind: project, id: WEB}
    repos: [{repo: WebbPulse/web, paths: ["**"]}]
    checks: []
    autonomy: observe
    model: claude-opus-5-5
  - id: platform
    tracker: {kind: initiative, id: PLAT}
    repos: [{repo: WebbPulse/platform, paths: ["**"]}]
    checks: []
    autonomy: observe
    model: claude-opus-5-5
planning:
  opted_out_teams: [web]
"""
)
TOGETHER = replace(MANIFEST, planning=replace(MANIFEST.planning, opted_out_teams=frozenset()))


def _world(manifest: Manifest = TOGETHER, policy: PlanningPolicy | None = None) -> World:
    """Build project-OMNI's world with OMNI and WEB opted in and LAB under initiative PLAT.

    Args:
        manifest: The scope manifest.
        policy: The planning policy, or None for OMNI and WEB opted in.

    Returns:
        The world, with WEB-1 in project WEB and OMNI-2 in project LAB.
    """
    world = World(Autonomy.PROPOSE, manifest)
    planning = PlanningPolicy(OPTED_IN) if policy is None else policy
    world.context = replace(world.context, planning=planning)
    world.toolset = SmeToolset(world.context, world.audit, clock=world.clock)
    todo = Status("Todo", StatusCategory.UNSTARTED)
    world.tracker.add_issue(Issue(IssueKey("WEB-1"), "Web form", todo, project_id="WEB"))
    world.tracker.add_issue(Issue(IssueKey("OMNI-2"), "Lab work", todo, project_id="LAB"))
    platform = TrackerInitiative("PLAT", "Platform", project_ids=frozenset({"LAB"}))
    world.tracker.add_initiative(platform)
    return world


@pytest.mark.parametrize(
    ("tool", "arguments", "owner"),
    [
        ("file_into_project", {"issue": "OMNI-1", "project_id": "WEB"}, WEB_SME),
        ("pull_into_project", {"project_id": "OMNI", "issues": ["WEB-1"]}, WEB_SME),
        ("decompose", {"issue": "WEB-1", "sub_issues": [{"title": "Part"}]}, WEB_SME),
        ("mark_duplicate", {"issue": "WEB-1", "original": "OMNI-1"}, WEB_SME),
        ("edit_issue", {"issue": "WEB-1", "title": "New"}, WEB_SME),
        ("edit_issue", {"issue": "OMNI-2", "title": "New"}, PLAT_SME),
        ("create_project", {"issue": "OMNI-1", "name": "P", "initiative_id": "PLAT"}, PLAT_SME),
    ],
)
async def test_a_direct_write_into_another_smes_area_points_to_propose_restructure(
    tool: str, arguments: dict[str, object], owner: AgentId
) -> None:
    """A direct planning write touching another SME's project or initiative is refused."""
    world = _world()
    result, error = await world.call(tool, **arguments)
    assert error
    assert result == (
        f"denied: {tool} touches the area of `{owner}`; call propose_restructure with this "
        "write as a step so they are consulted first"
    )
    assert world.outcomes == [(tool, AuditOutcome.DENIED)]
    assert world.tracker.issues[ISSUE].project_id == "OMNI"
    assert world.tracker.issues[IssueKey("WEB-1")].title == "Web form"
    assert world.tracker.issues[IssueKey("WEB-1")].project_id == "WEB"
    assert world.tracker.issues[IssueKey("OMNI-2")].title == "Lab work"
    assert IssueKey("WEB-2") not in world.tracker.issues


async def test_a_direct_write_inside_the_smes_own_scope_stays_direct() -> None:
    """Writes that touch only the SME's own project, or no owned one, apply at once."""
    world = _world()
    _, error = await world.call("edit_issue", issue=ISSUE, title="Build it well")
    assert not error
    _, error = await world.call("file_into_project", issue=ISSUE, project_id="SPARE")
    assert not error
    assert world.tracker.issues[ISSUE].title == "Build it well"
    assert world.tracker.issues[ISSUE].project_id == "SPARE"


async def test_the_same_write_goes_through_propose_restructure() -> None:
    """The refused write, proposed as a plan step, consults the owner instead."""
    world = _world()
    result, error = await world.call(
        "propose_restructure",
        issue=ISSUE,
        summary="The form edit belongs with the planner.",
        steps=[{"tool": "edit_issue", "arguments": {"issue": "WEB-1", "title": "New"}}],
    )
    assert not error
    assert json.loads(result)["consulted"] == [WEB_SME]
    assert world.tracker.issues[IssueKey("WEB-1")].title == "Web form"


async def test_a_plan_on_an_archived_anchor_is_refused_with_a_clear_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An anchor the tracker will not comment on, as Linear does when archived, is refused."""
    world = _world()
    world.tracker.archived_issues.add(ISSUE)

    async def archived(key: IssueKey, *_: object, **__: object) -> Comment:
        raise KeyError(key)

    monkeypatch.setattr(world.tracker, "comment", archived)
    result, error = await world.call(
        "propose_restructure",
        issue=ISSUE,
        summary="The form edit belongs with the planner.",
        steps=[{"tool": "edit_issue", "arguments": {"issue": "WEB-1", "title": "New"}}],
    )
    assert error
    assert result.startswith(f"denied: {ISSUE} takes no comments, most likely because it is")
    assert "anchor the plan on an open issue" in result
    assert world.toolset.requests == []
    assert world.outcomes[-1] == ("propose_restructure", AuditOutcome.DENIED)


async def test_a_plan_touching_an_initiatives_project_consults_the_initiative_sme() -> None:
    """Moving an issue out of a project under initiative PLAT consults the PLAT SME."""
    world = _world()
    result, error = await world.call(
        "propose_restructure",
        issue=ISSUE,
        summary="The lab work is planner work.",
        steps=[
            {"tool": "file_into_project", "arguments": {"issue": "OMNI-2", "project_id": "OMNI"}}
        ],
    )
    assert not error
    assert json.loads(result)["consulted"] == [PLAT_SME]
    (request,) = world.toolset.requests
    assert request.agent_id == PLAT_SME
    assert world.tracker.issues[IssueKey("OMNI-2")].project_id == "LAB"


async def test_a_plan_naming_an_initiative_consults_its_sme() -> None:
    """A step that creates a project under initiative PLAT consults the PLAT SME."""
    world = _world()
    result, error = await world.call(
        "propose_restructure",
        issue=ISSUE,
        summary="Give the planner a project under the platform initiative.",
        steps=[
            {
                "tool": "create_project",
                "arguments": {"issue": "OMNI-1", "name": "Planner", "initiative_id": "PLAT"},
            }
        ],
    )
    assert not error
    assert json.loads(result)["consulted"] == [PLAT_SME]
    assert all(project.name != "Planner" for project in world.tracker.projects.values())


def test_the_manifest_names_the_teams_opted_out_of_planning() -> None:
    """`planning.opted_out_teams` is read, and the policy built for it drops those teams."""
    assert MANIFEST.planning.opted_out_teams == frozenset({"web"})
    assert TOGETHER.planning.opted_out_teams == frozenset()
    policy = PlanningPolicy.for_manifest(MANIFEST, opted_in_teams=OPTED_IN)
    assert policy.opted_out_teams == frozenset({"web"})
    assert not policy.reaches("WEB")
    assert policy.reaches("OMNI")
    workspace = TrackerScope(TrackerScopeKind.WORKSPACE, "acme")
    hub = planning_reach(policy, workspace, None)
    assert not hub.reaches("WEB")
    assert hub.reaches("ENG")


def test_a_policy_with_only_opted_out_teams_offers_no_planning_tools() -> None:
    """When every opted-in team opted out, the planning tools are not offered."""
    policy = PlanningPolicy.for_manifest(MANIFEST, opted_in_teams=frozenset({"WEB"}))
    assert not policy.reaches_any_team
    world = _world(MANIFEST, policy)
    names = {tool.name for tool in world.toolset.tools}
    assert "file_into_project" not in names
    assert "propose_restructure" not in names


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("search_issues", {"team": "WEB", "query": "form"}),
        ("file_into_project", {"issue": "WEB-1", "project_id": "OMNI"}),
        ("pull_into_project", {"project_id": "OMNI", "issues": ["WEB-1"]}),
        ("decompose", {"issue": "WEB-1", "sub_issues": [{"title": "Part"}]}),
        ("mark_duplicate", {"issue": "OMNI-1", "original": "WEB-1"}),
        ("edit_issue", {"issue": "WEB-1", "title": "New"}),
        ("create_project", {"issue": "OMNI-1", "name": "P", "team_keys": ["WEB"]}),
    ],
)
async def test_planning_tools_refuse_a_team_that_opted_out(
    tool: str, arguments: dict[str, object]
) -> None:
    """Every planning tool refuses an opted-out team with a message naming the opt-out."""
    policy = PlanningPolicy.for_manifest(MANIFEST, opted_in_teams=OPTED_IN)
    world = _world(MANIFEST, policy)
    result, error = await world.call(tool, **arguments)
    assert error
    assert result == OPTED_OUT_WEB
    assert world.outcomes == [(tool, AuditOutcome.DENIED)]
    assert world.tracker.issues[IssueKey("WEB-1")].project_id == "WEB"
    assert world.tracker.issues[IssueKey("WEB-1")].title == "Web form"


async def test_restructure_refuses_a_plan_writing_into_a_team_that_opted_out() -> None:
    """A plan with a step into an opted-out team is refused before anything is posted."""
    policy = PlanningPolicy.for_manifest(MANIFEST, opted_in_teams=OPTED_IN)
    world = _world(MANIFEST, policy)
    result, error = await world.call(
        "propose_restructure",
        issue=ISSUE,
        summary="Pull the web form into the planner.",
        steps=[
            {"tool": "file_into_project", "arguments": {"issue": "WEB-1", "project_id": "OMNI"}}
        ],
    )
    assert error
    assert result == OPTED_OUT_WEB
    assert world.tracker.comments.get(ISSUE, []) == []
    assert world.toolset.requests == ()


async def test_writes_in_a_team_still_opted_in_stay_allowed() -> None:
    """Opting WEB out leaves the SME's own OMNI writes direct."""
    policy = PlanningPolicy.for_manifest(MANIFEST, opted_in_teams=OPTED_IN)
    world = _world(MANIFEST, policy)
    _, error = await world.call("edit_issue", issue=ISSUE, title="Build it well")
    assert not error
    assert world.tracker.issues[ISSUE].title == "Build it well"
    assert world.outcomes == [("edit_issue", AuditOutcome.DONE)]
