"""Tests for routing unscoped summonses to the workspace hub and each SME's planning reach."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from omnissiah.core.manifest import Autonomy, TrackerScope, TrackerScopeKind, parse_manifest
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentId,
    Issue,
    IssueKey,
    RelationKind,
    Scope,
    Status,
    StatusCategory,
)
from omnissiah.core.planning import PlanningPolicy, opted_out_projects, planning_reach
from omnissiah.core.registry import TrackerProject, sme_id, sync_registry
from omnissiah.core.summons import Summons, SummonsKind
from omnissiah.local.app import SmeTools, summons_router
from omnissiah.local.autonomy import FileAutonomyOverrides, overrides_path
from tests.fakes import (
    InMemoryAuditSink,
    InMemoryRegistryStore,
    InMemorySummonsLedger,
    InMemoryTracker,
    ManualClock,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.anyio, pytest.mark.component]

NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
PERSON = Actor("user-1", "tyler", ActorKind.HUMAN)
TODO = Status("Todo", StatusCategory.UNSTARTED)
HUB = sme_id(TrackerScope(TrackerScopeKind.WORKSPACE, "acme"))
CORE = sme_id(TrackerScope(TrackerScopeKind.PROJECT, "core"))
REFUSED = "denied: the planning policy refuses this: "
MANIFEST = parse_manifest(
    """
version: 1
scopes:
  - id: hub
    tracker: {kind: workspace, id: acme}
    repos: []
    checks: []
    autonomy: propose
    model: claude-opus-5-5
  - id: omni
    tracker: {kind: team, id: OMNI}
    repos:
      - repo: acme/omni
        paths: ["**"]
    checks: []
    autonomy: propose
    model: claude-opus-5-5
"""
)
PROJECTS = (
    TrackerProject("core", "OMNI core", team_keys=frozenset({"OMNI"})),
    TrackerProject("ui", "OMNI ui", team_keys=frozenset({"OMNI"})),
    TrackerProject("web", "WEB site", team_keys=frozenset({"WEB"})),
    TrackerProject(
        "old", "WEB old", team_keys=frozenset({"WEB"}), labels=frozenset({"Omni:Off"})
    ),
)
POLICY = PlanningPolicy(frozenset({"OMNI", "WEB"}))


def _tracker() -> InMemoryTracker:
    """Build a tracker holding the projects, an unscoped ticket and a likely duplicate."""
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    for project in PROJECTS:
        tracker.add_project(project)
    for key, title, project_id in (
        ("WEB-1", "Plan the signup flow", None),
        ("WEB-2", "Signup flow plan", None),
        ("OMNI-1", "Core bug", "core"),
        ("OMNI-2", "UI bug", "ui"),
    ):
        tracker.add_issue(Issue(IssueKey(key), title, TODO, project_id=project_id))
    return tracker


def _summons(key: str, project_id: str | None) -> Summons:
    """Build an @mention summons on an issue."""
    issue = Issue(IssueKey(key), "help", TODO, project_id=project_id)
    return Summons(SummonsKind.MENTION, issue, f"up-{key}", NOW, "standupless", actor=PERSON)


async def _call(tools: SmeTools, agent_id: AgentId, name: str, /, **arguments: object) -> str:
    """Build a turn's toolset for an SME and call one tool the way the SDK does.

    Args:
        tools: The toolset factory.
        agent_id: The SME whose turn calls it.
        name: The tool's name.
        **arguments: The model's arguments.

    Returns:
        The result's text.
    """
    toolset = await tools(agent_id)
    (tool,) = [tool for tool in toolset.tools if tool.name == name]
    result: dict[str, Any] = await tool.handler(dict(arguments))
    (content,) = result["content"]
    return str(content["text"])


async def _world(
    tmp_path: Path, planning: PlanningPolicy = POLICY
) -> tuple[InMemoryTracker, InMemoryRegistryStore, InMemorySummonsLedger, SmeTools]:
    """Sync a registry from the tracker and build the SME tools over it.

    Args:
        tmp_path: Where the autonomy overrides live.
        planning: The workspace's planning policy.

    Returns:
        The tracker, the registry, the summons ledger and the toolset factory.
    """
    tracker = _tracker()
    store = InMemoryRegistryStore()
    await sync_registry(tracker, store, MANIFEST)
    ledger = InMemorySummonsLedger()
    overrides = FileAutonomyOverrides(overrides_path(tmp_path))
    tools = SmeTools(
        store, tracker, MANIFEST, InMemoryAuditSink(), overrides, ledger=ledger, planning=planning
    )
    return tracker, store, ledger, tools


async def test_the_hub_plans_an_unscoped_ticket_it_was_summoned_to(tmp_path: Path) -> None:
    """The hub reads the ticket, files it, splits it and marks a duplicate of it."""
    tracker, store, ledger, tools = await _world(tmp_path)
    event = await summons_router(store, ledger)(_summons("WEB-1", None))
    assert event.agent_id == HUB
    assert '"key": "WEB-1"' in await _call(tools, HUB, "get_issue", issue="WEB-1")
    await _call(tools, HUB, "comment_on_issue", issue="WEB-1", body="Plan: file into web.")
    found = await _call(tools, HUB, "search_issues", team="WEB", query="signup flow")
    assert '"key": "WEB-2"' in found
    filed = await _call(
        tools, HUB, "file_into_project", issue="WEB-1", project_id="web", reason="Web work."
    )
    assert not filed.startswith("denied")
    split = await _call(
        tools, HUB, "decompose", issue="WEB-1", sub_issues=[{"title": "Form"}, {"title": "API"}]
    )
    assert not split.startswith("denied")
    marked = await _call(tools, HUB, "mark_duplicate", issue="WEB-2", original="WEB-1")
    assert not marked.startswith("denied")
    assert tracker.issues[IssueKey("WEB-1")].project_id == "web"
    for child in (IssueKey("WEB-3"), IssueKey("WEB-4")):
        assert tracker.issues[child].parent == IssueKey("WEB-1")
        assert tracker.issues[child].project_id == "web"
    assert tracker.relations[IssueKey("WEB-2")] == {
        (RelationKind.DUPLICATE_OF, IssueKey("WEB-1"))
    }
    assert tracker.issues[IssueKey("WEB-2")].status.category is StatusCategory.CANCELLED
    assert tracker.comments[IssueKey("WEB-1")][0].body == "Plan: file into web."


async def test_the_hub_plans_an_unscoped_ticket_in_a_team_with_no_scope(tmp_path: Path) -> None:
    """The default policy opts in only OMNI, yet the hub files and splits a WEB ticket."""
    policy = PlanningPolicy.for_manifest(MANIFEST, opted_out_projects=opted_out_projects(PROJECTS))
    assert policy.opted_in_teams == frozenset({"OMNI"})
    tracker, store, ledger, tools = await _world(tmp_path, policy)
    event = await summons_router(store, ledger)(_summons("WEB-1", None))
    assert event.agent_id == HUB
    found = await _call(tools, HUB, "search_issues", team="WEB", query="signup flow")
    assert '"key": "WEB-2"' in found
    filed = await _call(
        tools, HUB, "file_into_project", issue="WEB-1", project_id="web", reason="Web work."
    )
    assert not filed.startswith("denied")
    split = await _call(
        tools, HUB, "decompose", issue="WEB-1", sub_issues=[{"title": "Form"}, {"title": "API"}]
    )
    assert not split.startswith("denied")
    assert tracker.issues[IssueKey("WEB-1")].project_id == "web"
    for child in (IssueKey("WEB-3"), IssueKey("WEB-4")):
        assert tracker.issues[child].parent == IssueKey("WEB-1")
        assert tracker.issues[child].project_id == "web"
    off = await _call(tools, HUB, "file_into_project", issue="WEB-2", project_id="old")
    assert off == f"{REFUSED}project old is marked omni:off"
    assert tracker.issues[IssueKey("WEB-2")].project_id is None


async def test_a_team_hub_does_not_reach_a_team_with_no_scope(tmp_path: Path) -> None:
    """The OMNI team hub keeps its own team when the workspace hub reaches every team."""
    policy = PlanningPolicy.for_manifest(MANIFEST)
    _, _, _, tools = await _world(tmp_path, policy)
    team_hub = sme_id(TrackerScope(TrackerScopeKind.TEAM, "OMNI"))
    found = await _call(tools, team_hub, "search_issues", team="WEB", query="signup")
    assert found == f"{REFUSED}team WEB is not opted in to Omnissiah"


async def test_a_project_sme_plans_only_into_its_own_project(tmp_path: Path) -> None:
    """A project SME may pull work into its project, but not file it elsewhere or create."""
    tracker, _, _, tools = await _world(tmp_path)
    away = await _call(tools, CORE, "file_into_project", issue="OMNI-1", project_id="ui")
    assert away == (
        f"{REFUSED}project ui is outside this SME's own projects; ask the hub SME to plan it"
    )
    created = await _call(tools, CORE, "create_project", issue="OMNI-1", name="Planner")
    assert created == f"{REFUSED}only a hub SME creates a project; ask the hub SME to plan it"
    pulled = await _call(tools, CORE, "pull_into_project", project_id="core", issues=["OMNI-2"])
    assert not pulled.startswith("denied")
    assert tracker.issues[IssueKey("OMNI-1")].project_id == "core"
    assert tracker.issues[IssueKey("OMNI-2")].project_id == "core"


def test_planning_reach_narrows_the_policy_by_the_smes_tracker_scope() -> None:
    """The workspace hub reaches every team, a team hub its team, others their projects."""
    workspace = TrackerScope(TrackerScopeKind.WORKSPACE, "acme")
    team = TrackerScope(TrackerScopeKind.TEAM, "omni")
    project = TrackerScope(TrackerScopeKind.PROJECT, "core")
    adhoc = TrackerScope(TrackerScopeKind.ADHOC, "summons")
    owned = Scope(project_ids=frozenset({"core"}))
    hub = planning_reach(POLICY, workspace, None)
    assert hub.every_team
    assert hub.reaches("ENG")
    assert hub.opted_out_projects == POLICY.opted_out_projects
    assert not planning_reach(POLICY, team, owned).reaches("WEB")
    assert planning_reach(POLICY, team, owned).opted_in_teams == frozenset({"OMNI"})
    assert planning_reach(POLICY, team, owned).projects is None
    assert planning_reach(POLICY, project, owned).projects == frozenset({"core"})
    assert planning_reach(POLICY, adhoc, None).projects == frozenset()


def test_a_scoped_policy_refuses_moves_out_and_every_create() -> None:
    """Moving into an owned project is allowed; moving out, or creating, is refused."""
    scoped = PlanningPolicy(frozenset({"OMNI"}), projects=frozenset({"core"}))
    assert scoped.move(Autonomy.PROPOSE, "OMNI", ("ui", "core")).allowed
    assert scoped.move(Autonomy.PROPOSE, "OMNI", ("core",)).allowed
    assert not scoped.move(Autonomy.PROPOSE, "OMNI", ("core", "ui")).allowed
    assert not scoped.move(Autonomy.PROPOSE, "OMNI", (None,)).allowed
    assert not scoped.create(Autonomy.PROPOSE, "OMNI", TrackerScopeKind.PROJECT).allowed
    assert POLICY.create(Autonomy.PROPOSE, "OMNI", TrackerScopeKind.PROJECT).allowed


def test_opted_out_projects_read_the_label_whatever_its_case() -> None:
    """Only the project labelled `omni:off`, in any case, is opted out."""
    assert opted_out_projects(PROJECTS) == frozenset({"old"})
