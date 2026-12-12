"""Tests for a manifest that opts in several tracker teams side by side."""

from datetime import UTC, datetime

import pytest

from omnissiah.adapters.github.auth import RepoRef
from omnissiah.adapters.github.poller import manifest_router
from omnissiah.core.manifest import (
    Autonomy,
    ManifestError,
    TrackerScope,
    TrackerScopeKind,
    parse_manifest,
)
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentId,
    Issue,
    IssueKey,
    Status,
    StatusCategory,
)
from omnissiah.core.planning import PlanningPolicy, team_scope_keys
from omnissiah.core.prompt import build_sme_prompt
from omnissiah.core.registry import (
    SmeStatus,
    TrackerProject,
    sme_id,
    sync_registry,
)
from omnissiah.core.summons import Summons, SummonsKind
from omnissiah.core.team_scopes import derive_project_scopes, derived_scopes
from omnissiah.local.app import summons_router
from tests.fakes import InMemoryRegistryStore, InMemorySummonsLedger, InMemoryTracker

pytestmark = [pytest.mark.anyio, pytest.mark.component]

NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
PERSON = Actor("user-1", "tyler", ActorKind.HUMAN)
TODO = Status("Todo", StatusCategory.UNSTARTED)
OMNI_HUB = sme_id(TrackerScope(TrackerScopeKind.TEAM, "OMNI"))
CAR_HUB = sme_id(TrackerScope(TrackerScopeKind.TEAM, "CAR"))
WORKSPACE_HUB = sme_id(TrackerScope(TrackerScopeKind.WORKSPACE, "acme"))
ROOT = WORKSPACE_HUB

TEAMS_TEXT = """
version: 1
scopes:
  - id: hub
    tracker: {kind: workspace, id: acme}
    repos: []
    checks: []
    model: claude-opus-5-5
  - id: omni
    tracker: {kind: team, id: OMNI}
    repos:
      - repo: acme/omni
        paths: ["**"]
    checks: []
    autonomy: propose
    model: claude-opus-5-5
  - id: car
    tracker: {kind: team, id: CAR}
    repos:
      - repo: acme/car
        paths: ["**"]
    checks: []
    autonomy: act
    model: claude-opus-5-5
"""
MANIFEST = parse_manifest(TEAMS_TEXT)
PROJECTS = (
    TrackerProject("core", "OMNI core", team_keys=frozenset({"OMNI"})),
    TrackerProject("ui", "OMNI ui", team_keys=frozenset({"OMNI"})),
    TrackerProject("core-car", "CAR core", team_keys=frozenset({"CAR"})),
    TrackerProject("shop", "CAR shop", team_keys=frozenset({"CAR"})),
    TrackerProject("web", "WEB site", team_keys=frozenset({"WEB"})),
)


def _project_sme(project_id: str) -> AgentId:
    """Name the SME of one tracker project."""
    return sme_id(TrackerScope(TrackerScopeKind.PROJECT, project_id))


def _summons(key: str, project_id: str | None, actor: Actor = BOT) -> Summons:
    """Build an @mention summons on an issue, by an app unless an actor is given."""
    issue = Issue(IssueKey(key), "help", TODO, project_id=project_id)
    return Summons(SummonsKind.MENTION, issue, f"up-{key}", NOW, "standupless", actor=actor)


async def _synced() -> InMemoryRegistryStore:
    """Sync a registry from a fake tracker holding both teams' projects."""
    tracker = InMemoryTracker(BOT)
    for project in PROJECTS:
        tracker.add_project(project)
    store = InMemoryRegistryStore()
    await sync_registry(tracker, store, MANIFEST)
    return store


def test_two_team_scopes_parse_side_by_side() -> None:
    """A manifest opts in two teams, one team scope each."""
    assert MANIFEST.scope("omni").tracker == TrackerScope(TrackerScopeKind.TEAM, "OMNI")
    assert MANIFEST.scope("car").tracker == TrackerScope(TrackerScopeKind.TEAM, "CAR")


@pytest.mark.parametrize("key", ["OMNI", "omni"])
def test_two_scopes_on_one_team_are_refused(key: str) -> None:
    """A second scope on a team already opted in is refused, whatever the key's case."""
    second = TEAMS_TEXT + (
        f"  - id: again\n    tracker: {{kind: team, id: {key}}}\n    repos:\n"
        '      - repo: acme/again\n        paths: ["**"]\n'
        "    checks: []\n    model: claude-opus-5-5\n"
    )
    with pytest.raises(ManifestError, match=r"team '.*' is already opted in by scopes\[1\]"):
        parse_manifest(second)


def test_a_second_workspace_scope_is_still_refused() -> None:
    """Several teams leave the workspace limited to one scope."""
    second = TEAMS_TEXT + (
        "  - id: hub-two\n    tracker: {kind: workspace, id: other}\n    repos: []\n"
        "    checks: []\n    model: claude-opus-5-5\n"
    )
    with pytest.raises(ManifestError, match="a manifest holds one workspace scope"):
        parse_manifest(second)


def test_each_team_derives_its_own_project_scopes_without_collisions() -> None:
    """Each team scope derives only its own projects, under its own scope id."""
    derived = derived_scopes(derive_project_scopes(MANIFEST, PROJECTS))
    by_id = {scope.id: scope for scope in derived}
    assert sorted(by_id) == ["car--core-car", "car--shop", "omni--core", "omni--ui"]
    assert {by_id["omni--ui"].derived_from, by_id["car--shop"].derived_from} == {"omni", "car"}
    assert by_id["omni--core"].autonomy is Autonomy.PROPOSE
    assert by_id["car--core-car"].autonomy is Autonomy.ACT
    assert len({scope.tracker for scope in derived}) == len(derived)


async def test_the_sync_opens_a_hub_and_project_smes_per_team() -> None:
    """Both team hubs open, each project gets one SME, and an unscoped team gets none."""
    smes = {sme.agent_id: sme for sme in await (await _synced()).list_smes()}
    assert (smes[OMNI_HUB].name, smes[OMNI_HUB].scope_ids) == ("Team hub OMNI", ("omni",))
    assert (smes[CAR_HUB].name, smes[CAR_HUB].scope_ids) == ("Team hub CAR", ("car",))
    assert smes[_project_sme("ui")].scope_ids == ("omni--ui",)
    assert smes[_project_sme("shop")].scope_ids == ("car--shop",)
    assert smes[_project_sme("web")].status is SmeStatus.PAUSED
    assert smes[_project_sme("web")].scope_ids == ()


@pytest.mark.parametrize(
    ("key", "project_id", "expected"),
    [
        ("OMNI-1", "ui", _project_sme("ui")),
        ("CAR-2", "shop", _project_sme("shop")),
        ("OMNI-3", None, OMNI_HUB),
        ("CAR-4", None, CAR_HUB),
        ("WEB-5", None, WORKSPACE_HUB),
        ("WEB-6", "web", WORKSPACE_HUB),
    ],
)
async def test_summonses_route_by_project_then_team_then_fall_back(
    key: str, project_id: str | None, expected: AgentId
) -> None:
    """A project issue wakes its SME, a loose team issue its hub, the rest the workspace hub."""
    route = summons_router(await _synced(), InMemorySummonsLedger())
    assert (await route(_summons(key, project_id))).agent_id == expected


@pytest.mark.parametrize(
    ("key", "project_id", "owner"),
    [("OMNI-1", "ui", _project_sme("ui")), ("OMNI-3", None, OMNI_HUB), ("WEB-5", None, None)],
)
async def test_a_person_summons_wakes_the_root_and_records_the_owner(
    key: str, project_id: str | None, owner: AgentId | None
) -> None:
    """A person's mention wakes the workspace root; the SME routing picked is recorded too."""
    ledger = InMemorySummonsLedger()
    route = summons_router(await _synced(), ledger)
    event = await route(_summons(key, project_id, PERSON))
    assert event.agent_id == ROOT
    assert await ledger.summoned(ROOT) == {key}
    if owner is not None:
        assert await ledger.summoned(owner) == {key}


def test_pull_requests_route_to_the_hub_of_the_team_owning_the_repository() -> None:
    """Each team's repositories route to that team's hub alone."""
    route = manifest_router(derive_project_scopes(MANIFEST, PROJECTS))
    assert route(RepoRef("acme", "omni"), ["a.py"]) == frozenset({OMNI_HUB})
    assert route(RepoRef("acme", "car"), ["a.py"]) == frozenset({CAR_HUB})


def test_the_workspace_hub_prompt_lists_every_team_hub() -> None:
    """The workspace hub is told each team hub's agent id, team and scope."""
    prompt = build_sme_prompt(derive_project_scopes(MANIFEST, PROJECTS), "hub")
    assert "# Team hubs" in prompt
    assert f"- {CAR_HUB}: team CAR, configured by scope car" in prompt
    assert f"- {OMNI_HUB}: team OMNI, configured by scope omni" in prompt
    assert prompt.index(CAR_HUB) < prompt.index(f"- {OMNI_HUB}")
    assert "# Team hubs" not in build_sme_prompt(MANIFEST, "omni")


def test_planning_opts_in_the_team_scoped_teams_unless_told_otherwise() -> None:
    """The planning policy defaults to the teams with a team scope."""
    assert team_scope_keys(MANIFEST) == frozenset({"OMNI", "CAR"})
    policy = PlanningPolicy.for_manifest(MANIFEST)
    assert policy.create(Autonomy.PROPOSE, "CAR", TrackerScopeKind.PROJECT).allowed
    assert not policy.create(Autonomy.PROPOSE, "WEB", TrackerScopeKind.PROJECT).allowed
    explicit = PlanningPolicy.for_manifest(MANIFEST, opted_in_teams=frozenset({"WEB"}))
    assert explicit.opted_in_teams == frozenset({"WEB"})
