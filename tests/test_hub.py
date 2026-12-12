"""Tests for the workspace hub SME: its manifest scope, its registry SME and its routing."""

from dataclasses import replace

import pytest

from omnissiah.core.directive import DirectiveSource, read_directive
from omnissiah.core.escalation import (
    DecisionOption,
    DecisionRequest,
    TrackerNotifier,
    parse_decision,
)
from omnissiah.core.hub import (
    HubReason,
    RouteKind,
    area_projects,
    involved_areas,
    project_scopes,
    route_ticket,
    sme_project_scopes,
    workspace_sme,
)
from omnissiah.core.manifest import (
    ManifestError,
    Scope,
    TrackerScope,
    TrackerScopeKind,
    parse_manifest,
)
from omnissiah.core.models import Actor, ActorKind, Issue, IssueKey, Status, StatusCategory
from omnissiah.core.ownership import parse_ownership
from omnissiah.core.prompt import PromptRole, sme_role
from omnissiah.core.registry import (
    ADHOC_AGENT_ID,
    WORKSPACE_NAME,
    ChangeKind,
    PauseOrigin,
    SmeStatus,
    TrackerProject,
    TrackerScopeState,
    plan_sync,
    sme_id,
    with_status,
)
from omnissiah.core.turn import sme_system_prompt
from tests.fakes import InMemoryTracker

TODO = Status("Todo", StatusCategory.UNSTARTED)
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
HUB = TrackerScope(TrackerScopeKind.WORKSPACE, "acme")
HUB_ID = sme_id(HUB)

MANIFEST_TEXT = """
version: 1
scopes:
  - id: hub
    description: Route cross-area work and keep release freezes.
    tracker: {kind: workspace, id: acme}
    repos: []
    checks: []
    model: claude-opus-5-5
  - id: platform
    tracker: {kind: team, id: PLAT}
    repos:
      - repo: acme/modules
        paths: ["**"]
    checks: []
    model: claude-opus-5-5
  - id: shop
    tracker: {kind: team, id: SHOP}
    repos:
      - repo: acme/shop
        paths: ["**"]
    checks: []
    model: claude-opus-5-5
"""
TEAMS = parse_manifest(MANIFEST_TEXT)


def _derived(team_id: str, project_id: str) -> Scope:
    """Derive a project scope from one of the manifest's team scopes."""
    team = TEAMS.scope(team_id)
    return replace(
        team,
        id=f"{team_id}--{project_id.lower()}",
        tracker=TrackerScope(TrackerScopeKind.PROJECT, project_id),
        derived_from=team_id,
    )


MANIFEST = replace(
    TEAMS, scopes=(*TEAMS.scopes, _derived("platform", "P1"), _derived("shop", "P2"))
)
AREAS = parse_ownership(
    """
version: 1
owner: alice
areas:
  - id: platform
    teams: [PLAT]
    repos:
      - repo: acme/modules
  - id: shop
    teams: [SHOP]
    repos:
      - repo: acme/shop
""",
    MANIFEST,
)
PROJECTS = project_scopes(MANIFEST)


def _issue(key: str, project_id: str | None = None) -> Issue:
    """Build an issue."""
    return Issue(IssueKey(key), "work", TODO, project_id=project_id)


def test_a_workspace_scope_parses_with_no_repositories() -> None:
    """A workspace scope may own no code."""
    hub = MANIFEST.scope("hub")
    assert hub.tracker == HUB
    assert hub.repos == ()


def test_only_a_workspace_scope_may_own_no_repositories() -> None:
    """A project scope with no repositories is still refused."""
    text = MANIFEST_TEXT.replace(
        "tracker: {kind: workspace, id: acme}", "tracker: {kind: project, id: P0}"
    )
    with pytest.raises(ManifestError, match="should be non-empty"):
        parse_manifest(text)


def test_a_manifest_holds_one_workspace_scope() -> None:
    """A second workspace scope is refused."""
    second = MANIFEST_TEXT + (
        "  - id: hub-two\n    tracker: {kind: workspace, id: other}\n    repos: []\n"
        "    checks: []\n    model: claude-opus-5-5\n"
    )
    with pytest.raises(ManifestError, match="a manifest holds one workspace scope"):
        parse_manifest(second)


def test_the_workspace_scope_gets_the_hub_sme_without_any_tracker_listing() -> None:
    """The manifest alone opens the workspace, so the registry holds the hub SME."""
    sync = plan_sync([], [], MANIFEST, [])
    hub = sync.sme(HUB_ID)
    assert hub.tracker == HUB
    assert hub.name == WORKSPACE_NAME
    assert hub.status is SmeStatus.DORMANT
    assert hub.scope_ids == ("hub",)
    assert "hub" not in sync.orphaned_scopes


def test_opting_out_the_workspace_scope_retires_the_hub_sme() -> None:
    """Dropping the workspace from the manifest retires its SME."""
    first = plan_sync([], [], MANIFEST, [])
    opted_out = parse_manifest(
        MANIFEST_TEXT.replace("    repos: []\n", "    enabled: false\n    repos: []\n")
    )
    second = plan_sync([], [], opted_out, first.smes)
    assert second.sme(HUB_ID).status is SmeStatus.RETIRED
    assert any(change.kind is ChangeKind.RETIRED for change in second.changes)


def test_the_hub_sme_gets_the_workspace_prompt_role() -> None:
    """The hub runs under the workspace role and its manifest description."""
    assert sme_role(MANIFEST.scope("hub")) is PromptRole.WORKSPACE_SME
    prompt = sme_system_prompt(plan_sync([], [], MANIFEST, []).sme(HUB_ID), MANIFEST)
    assert "workspace hub" in prompt
    assert "Route cross-area work and keep release freezes." in prompt
    assert "escalate_decision" in prompt


@pytest.mark.anyio
async def test_the_hub_never_reads_a_tracker_directive() -> None:
    """The workspace has no tracker project, so the hub runs under its description."""
    effective = await read_directive(InMemoryTracker(BOT), HUB, "Route work.")
    assert effective.source is DirectiveSource.MANIFEST
    assert effective.text == "Route work."


def test_a_ticket_no_area_owns_goes_to_the_hub() -> None:
    """An unowned ticket is routed to the hub, with why."""
    routing = route_ticket(AREAS, _issue("MISC-1"), PROJECTS, manifest=MANIFEST)
    assert routing.kind is RouteKind.HUB
    assert routing.reason is HubReason.UNOWNED
    assert routing.scope_id is None
    assert "MISC-1 is owned by no area" in routing.explanation


def test_a_ticket_in_one_area_goes_to_the_scope_of_its_project() -> None:
    """A ticket one area owns goes to the scope of its project."""
    routing = route_ticket(AREAS, _issue("PLAT-1", "P1"), PROJECTS, manifest=MANIFEST)
    assert routing.kind is RouteKind.AREA
    assert routing.areas == ("platform",)
    assert routing.scope_id == "platform--p1"
    assert routing.reason is None


def test_a_loose_area_ticket_goes_to_the_team_scope() -> None:
    """A ticket in an area's team and no project goes to the team scope."""
    routing = route_ticket(AREAS, _issue("SHOP-4"), PROJECTS, manifest=MANIFEST)
    assert routing.kind is RouteKind.AREA
    assert routing.scope_id == "shop"


def test_an_area_with_no_team_scope_routes_a_loose_ticket_to_no_scope() -> None:
    """An area whose team has no manifest scope still owns the ticket, with no scope yet."""
    bare = replace(MANIFEST, scopes=MANIFEST.scopes[:1])
    routing = route_ticket(AREAS, _issue("SHOP-4"), PROJECTS, manifest=bare)
    assert routing.kind is RouteKind.AREA
    assert routing.scope_id is None
    assert "worked by no scope yet" in routing.explanation


def test_a_ticket_whose_team_and_project_sit_in_two_areas_is_cross_area() -> None:
    """A shop ticket filed in the platform project spans both areas."""
    routing = route_ticket(AREAS, _issue("SHOP-2", "P1"), PROJECTS, manifest=MANIFEST)
    assert routing.kind is RouteKind.HUB
    assert routing.reason is HubReason.CROSS_AREA
    assert routing.areas == ("platform", "shop")
    assert "spans the areas platform, shop" in routing.explanation


def test_a_ticket_touching_another_areas_paths_is_cross_area() -> None:
    """Paths in another area's repository make a ticket cross-area."""
    touched = [("acme/modules", "main.tf"), ("acme/shop", "app.py")]
    issue = _issue("PLAT-7", "P1")
    routing = route_ticket(AREAS, issue, PROJECTS, touched, manifest=MANIFEST)
    assert routing.reason is HubReason.CROSS_AREA
    assert involved_areas(AREAS, issue, PROJECTS, touched[:1], manifest=MANIFEST) == ("platform",)


def test_the_registry_gives_the_same_project_scopes_as_the_manifest() -> None:
    """Live project SMEs map projects to scopes as the manifest does."""
    projects = [
        TrackerProject("P1", "Platform", TrackerScopeState.OPEN),
        TrackerProject("P2", "Shop", TrackerScopeState.OPEN),
    ]
    sync = plan_sync(projects, [], MANIFEST, [])
    assert sme_project_scopes(sync.smes) == PROJECTS


def test_the_hub_routes_into_the_projects_an_area_owns() -> None:
    """Projects worked by an area's derived scopes are route targets; unowned ones are not."""
    projects = {**PROJECTS, "P9": frozenset({"loose"})}
    assert area_projects(AREAS, projects, MANIFEST) == {"P1", "P2"}
    platform_only = replace(AREAS, areas=AREAS.areas[:1])
    assert area_projects(platform_only, projects, MANIFEST) == {"P1"}


def test_the_hub_routes_into_projects_a_team_scope_will_derive() -> None:
    """A project scope id a team scope derives is a route target before it is listed."""
    projects = {**PROJECTS, "P7": frozenset({"platform--p7"}), "P8": frozenset({"loose--p8"})}
    assert area_projects(AREAS, projects, MANIFEST) == {"P1", "P2", "P7"}


def test_the_hub_routes_into_a_listed_project_scope_in_an_area_team() -> None:
    """A project whose manifest scope no team scope derives is found through its teams."""
    projects = {**PROJECTS, "P9": frozenset({"loose"}), "P10": frozenset({"misc"})}
    teams = {"P9": frozenset({"shop"}), "P10": frozenset({"MISC"})}
    assert area_projects(AREAS, projects, MANIFEST) == {"P1", "P2"}
    assert area_projects(AREAS, projects, MANIFEST, teams) == {"P1", "P2", "P9"}


def test_without_an_ownership_config_the_hub_routes_into_every_project() -> None:
    """With no areas declared, every live project SME's project is a route target."""
    projects = {**PROJECTS, "P9": frozenset({"loose"})}
    assert area_projects(None, projects, MANIFEST) == {"P1", "P2", "P9"}


def test_workspace_sme_skips_retired_and_manifest_paused_hubs() -> None:
    """Only a live, listed hub takes routed work."""
    smes = plan_sync([], [], MANIFEST, []).smes
    assert workspace_sme(smes) == HUB_ID
    retired = [
        replace(sme, status=SmeStatus.RETIRED) if sme.agent_id == HUB_ID else sme for sme in smes
    ]
    assert workspace_sme(retired) is None
    paused = [with_status(sme, SmeStatus.PAUSED) if sme.agent_id == HUB_ID else sme for sme in smes]
    assert workspace_sme(paused) == HUB_ID
    assert workspace_sme([sme for sme in smes if sme.agent_id == ADHOC_AGENT_ID]) is None
    manifest_paused = [
        replace(sme, paused_by=PauseOrigin.MANIFEST) if sme.agent_id == HUB_ID else sme
        for sme in smes
    ]
    assert workspace_sme(manifest_paused) is None


@pytest.mark.anyio
async def test_a_hub_escalation_reaches_the_owner_with_its_recommendation_first() -> None:
    """The hub escalates through the shared notifier, leading with its recommendation."""
    tracker = InMemoryTracker(BOT)
    tracker.add_issue(_issue("SHOP-2", "P1"))
    request = DecisionRequest(
        issue=IssueKey("SHOP-2"),
        question="Hold the shop fix until the platform release freeze lifts?",
        options=(
            DecisionOption(
                "Wait for the freeze", "The release e2e is half done.", recommended=True
            ),
            DecisionOption("Lift the freeze now"),
        ),
        blocked="Merging the shop fix.",
        meanwhile="Routing the rest of the cross-area queue.",
    )
    receipt = await TrackerNotifier(tracker).escalate(request)
    comment = next(
        comment
        for comment in await tracker.list_comments(IssueKey("SHOP-2"))
        if comment.comment_id == receipt.comment_id
    )
    options = parse_decision(comment.body)
    assert options is not None
    assert options[0].label == "Wait for the freeze"
    assert options[0].recommended


def test_a_hub_escalation_without_a_recommendation_is_refused() -> None:
    """A question that does not lead with a recommendation is not an escalation."""
    with pytest.raises(ValueError, match="lead with a recommended option"):
        DecisionRequest(
            issue=IssueKey("SHOP-2"),
            question="Which release?",
            options=(DecisionOption("This one"), DecisionOption("The next one")),
            blocked="Merging.",
            meanwhile="Routing.",
        )
