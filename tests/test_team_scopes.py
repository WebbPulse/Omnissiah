"""Tests for team scopes: the project scopes they derive and the SMEs those get."""

from dataclasses import replace
from pathlib import Path

import pytest

from omnissiah.adapters.github.auth import RepoRef
from omnissiah.adapters.github.poller import manifest_router
from omnissiah.core.manifest import (
    Autonomy,
    Manifest,
    ManifestError,
    Model,
    RepoRule,
    Scope,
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
from omnissiah.core.prompt import PromptVersion, build_sme_prompt
from omnissiah.core.registry import (
    PauseOrigin,
    SmeStatus,
    TrackerProject,
    plan_sync,
    sme_id,
)
from omnissiah.core.team_scopes import (
    OPT_OUT_LABEL,
    ProjectPhase,
    TrackerScopeState,
    covered_projects,
    covered_scopes,
    covers,
    derive_project_scopes,
    derived_scope_id,
    derived_scopes,
    project_phase,
)
from omnissiah.local.app import RegistrySyncPoller, team_owner
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.tools.ownership import ownership
from tests.fakes import InMemoryTracker

pytestmark = [pytest.mark.anyio, pytest.mark.component]

BOT = Actor("app-1", "omnissiah", ActorKind.APP)

TODO = Status("Todo", StatusCategory.UNSTARTED)
TEAM = TrackerScope(TrackerScopeKind.TEAM, "OMNI")
TEAM_ID = sme_id(TEAM)
REPO = "acme/omni"


def _team(*, enabled: bool = True) -> Scope:
    """Build the OMNI team scope, owning all of `REPO`."""
    return Scope(
        id="omni",
        tracker=TEAM,
        repos=(RepoRule(REPO, ("**",)),),
        checks=(),
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        enabled=enabled,
    )


def _web() -> Scope:
    """Build a project scope that owns another repository."""
    return Scope(
        id="web",
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "WEB"),
        repos=(RepoRule("acme/web", ("**",)),),
        checks=(),
        autonomy=Autonomy.ACT,
        model=Model.OPUS,
    )


def _project(
    project_id: str,
    phase: ProjectPhase = ProjectPhase.ACTIVE,
    *,
    teams: frozenset[str] = frozenset({"OMNI"}),
    labels: frozenset[str] = frozenset(),
    archived: bool = False,
) -> TrackerProject:
    """Build a tracker project in the OMNI team."""
    closed = phase in {ProjectPhase.COMPLETED, ProjectPhase.CANCELED}
    state = TrackerScopeState.CLOSED if closed else TrackerScopeState.OPEN
    if archived:
        state = TrackerScopeState.ARCHIVED
    return TrackerProject(
        project_id, f"{project_id} project", state, phase=phase, team_keys=teams, labels=labels
    )


def _manifest(*scopes: Scope) -> Manifest:
    """Build a manifest holding the scopes."""
    return Manifest(version=1, scopes=scopes)


@pytest.mark.parametrize("phase", [ProjectPhase.ACTIVE, ProjectPhase.COMPLETED])
def test_active_and_completed_projects_of_the_team_are_covered(phase: ProjectPhase) -> None:
    """An active or completed project in the team gets a derived scope."""
    assert covers(_team(), _project("p1", phase))


def test_canceled_and_archived_projects_are_not_covered() -> None:
    """A canceled project, or an archived one in any phase, gets no derived scope."""
    assert not covers(_team(), _project("p1", ProjectPhase.CANCELED))
    assert not covers(_team(), _project("p1", archived=True))
    assert not covers(_team(), _project("p1", ProjectPhase.COMPLETED, archived=True))


@pytest.mark.parametrize(
    ("status_type", "phase"),
    [
        ("backlog", ProjectPhase.ACTIVE),
        ("planned", ProjectPhase.ACTIVE),
        ("started", ProjectPhase.ACTIVE),
        ("in_progress", ProjectPhase.ACTIVE),
        ("paused", ProjectPhase.ACTIVE),
        ("triage", ProjectPhase.ACTIVE),
        ("completed", ProjectPhase.COMPLETED),
        ("canceled", ProjectPhase.CANCELED),
    ],
)
def test_phases_key_off_the_status_type_and_unknown_types_stay_active(
    status_type: str, phase: ProjectPhase
) -> None:
    """Only completed and canceled are told apart; every other status type is active."""
    assert project_phase(status_type) is phase


def test_team_keys_match_case_insensitively_and_other_teams_are_not_covered() -> None:
    """Only the team's own projects are covered, whatever the key's case."""
    assert covers(_team(), _project("p1", teams=frozenset({"omni", "WEB"})))
    assert not covers(_team(), _project("p1", teams=frozenset({"WEB"})))
    assert not covers(_team(), _project("p1", teams=frozenset()))


def test_the_opt_out_label_removes_a_project_whatever_its_case() -> None:
    """A project labelled `omni:off` is not covered."""
    assert not covers(_team(), _project("p1", labels=frozenset({OPT_OUT_LABEL})))
    assert not covers(_team(), _project("p1", labels=frozenset({"Omni:Off", "bug"})))
    assert covers(_team(), _project("p1", labels=frozenset({"bug"})))


def test_derived_scope_ids_are_safe_and_prefixed_by_the_team_scope() -> None:
    """A derived id joins the team scope's id and a slug of the project id."""
    assert derived_scope_id(_team(), "Proj/ABC 1") == "omni--proj-abc-1"
    assert derived_scope_id(_team(), "///") == "omni--project"


def test_derived_scopes_inherit_the_team_scope_and_report_to_their_project() -> None:
    """Each derived scope copies the team's settings and names its team scope."""
    team = _team()
    manifest = derive_project_scopes(
        _manifest(team), [_project("p2", ProjectPhase.COMPLETED), _project("p1")]
    )
    derived = derived_scopes(manifest)
    assert [scope.id for scope in derived] == ["omni--p1", "omni--p2"]
    first = derived[0]
    assert first.tracker == TrackerScope(TrackerScopeKind.PROJECT, "p1")
    assert (first.repos, first.autonomy, first.model) == (team.repos, team.autonomy, team.model)
    assert (first.derived_from, first.owner_id, first.qa_charter) == ("omni", "omni", None)
    assert (first.completed, derived[1].completed, team.completed) == (False, True, False)
    assert (team.derived_from, team.owner_id) == (None, "omni")
    assert manifest.scopes[0] == team


def test_an_opted_out_team_scope_derives_nothing() -> None:
    """A disabled team scope leaves the manifest as it is."""
    manifest = _manifest(_team(enabled=False))
    assert derive_project_scopes(manifest, [_project("p1")]) is manifest


def test_an_explicit_project_scope_wins_over_derivation() -> None:
    """A project an opted-in manifest scope already reports to is not derived again."""
    explicit = Scope(
        id="p1-own",
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "p1"),
        repos=(RepoRule(REPO, ("docs/**",)),),
        checks=(),
        autonomy=Autonomy.ACT,
        model=Model.OPUS,
    )
    manifest = derive_project_scopes(_manifest(_team(), explicit), [_project("p1")])
    assert derived_scopes(manifest) == ()


def _explicit(project_id: str) -> Scope:
    """Build a project scope the manifest lists for one tracker project."""
    return Scope(
        id=f"{project_id}-own",
        tracker=TrackerScope(TrackerScopeKind.PROJECT, project_id),
        repos=(RepoRule(REPO, ("docs/**",)),),
        checks=(),
        autonomy=Autonomy.ACT,
        model=Model.OPUS,
    )


def test_an_explicit_scope_for_a_covered_completed_project_is_marked_completed() -> None:
    """A listed scope on a completed project the team covers becomes a consultant's."""
    projects = [
        _project("p1", ProjectPhase.COMPLETED),
        _project("p2", ProjectPhase.COMPLETED, teams=frozenset({"WEB"})),
        _project("p3"),
    ]
    manifest = derive_project_scopes(
        _manifest(_team(), _explicit("p1"), _explicit("p2"), _explicit("p3")), projects
    )
    assert derived_scopes(manifest) == ()
    marked = {scope.id: scope.completed for scope in manifest.scopes}
    assert marked == {"omni": False, "p1-own": True, "p2-own": False, "p3-own": False}
    assert [scope.id for scope in covered_scopes(manifest)] == ["p1-own"]
    assert covered_projects(manifest, projects) == frozenset(
        {_project("p1").tracker_scope, _project("p3").tracker_scope}
    )
    assert derive_project_scopes(manifest, projects) == manifest


def test_an_explicit_scope_for_a_covered_completed_project_keeps_a_consultant_sme() -> None:
    """The listed scope attaches to a live SME instead of being orphaned or retired."""
    manifest = _manifest(_team(), _explicit("p1"), _explicit("p2"))
    projects = [
        _project("p1", ProjectPhase.COMPLETED),
        _project("p2", ProjectPhase.COMPLETED, teams=frozenset({"WEB"})),
    ]
    first = plan_sync([_project("p1")], [], manifest, [])
    result = plan_sync(projects, [], manifest, first.smes)
    sme = result.sme(_project_sme_id("p1"))
    assert (sme.status, sme.scope_ids) == (SmeStatus.DORMANT, ("p1-own",))
    assert result.orphaned_scopes == ("p2-own",)
    assert [(scope.id, scope.completed) for scope in result.covered] == [("p1-own", True)]
    assert "# Completed project" in build_sme_prompt(
        derive_project_scopes(manifest, projects), "p1-own"
    )


def test_derivation_is_idempotent() -> None:
    """Deriving twice adds nothing the first pass did not."""
    projects = [_project("p1"), _project("p2")]
    once = derive_project_scopes(_manifest(_team()), projects)
    assert derive_project_scopes(once, projects) == once


def _project_sme_id(project_id: str) -> AgentId:
    """Name the SME of one tracker project."""
    return sme_id(TrackerScope(TrackerScopeKind.PROJECT, project_id))


def test_sync_opens_the_team_hub_and_a_dormant_sme_per_covered_project() -> None:
    """The team hub opens, active and completed projects get dormant SMEs, others none."""
    projects = [
        _project("p1"),
        _project("p2", ProjectPhase.COMPLETED),
        _project("p3", ProjectPhase.CANCELED),
        _project("p4", archived=True),
    ]
    result = plan_sync(projects, [], _manifest(_team()), [])
    hub = result.sme(TEAM_ID)
    assert (hub.status, hub.scope_ids, hub.name) == (SmeStatus.DORMANT, ("omni",), "Team hub OMNI")
    active = result.sme(_project_sme_id("p1"))
    assert (active.status, active.scope_ids) == (SmeStatus.DORMANT, ("omni--p1",))
    completed = result.sme(_project_sme_id("p2"))
    assert (completed.status, completed.scope_ids) == (SmeStatus.DORMANT, ("omni--p2",))
    listed = {sme.agent_id for sme in result.smes}
    assert _project_sme_id("p3") not in listed
    assert _project_sme_id("p4") not in listed
    assert [scope.id for scope in result.derived] == ["omni--p1", "omni--p2"]
    assert result.orphaned_scopes == ()


def test_completing_a_project_keeps_its_sme_as_a_consultant() -> None:
    """A Completed project stays covered, so its SME stays dormant and its scope is marked."""
    manifest = _manifest(_team())
    first = plan_sync([_project("p1")], [], manifest, [])
    done = plan_sync([_project("p1", ProjectPhase.COMPLETED)], [], manifest, first.smes)
    sme = done.sme(_project_sme_id("p1"))
    assert (sme.status, sme.scope_ids) == (SmeStatus.DORMANT, ("omni--p1",))
    assert [(scope.id, scope.completed) for scope in done.derived] == [("omni--p1", True)]


@pytest.mark.parametrize(
    "gone",
    [
        [_project("p1", ProjectPhase.CANCELED)],
        [_project("p1", archived=True)],
        [_project("p1", ProjectPhase.COMPLETED, archived=True)],
        [],
    ],
)
def test_canceling_archiving_or_dropping_a_project_retires_its_sme(
    gone: list[TrackerProject],
) -> None:
    """A canceled, archived or unlisted project loses its scope and its SME is retired."""
    manifest = _manifest(_team())
    first = plan_sync([_project("p1", ProjectPhase.COMPLETED)], [], manifest, [])
    after = plan_sync(gone, [], manifest, first.smes)
    assert after.sme(_project_sme_id("p1")).status is SmeStatus.RETIRED
    assert after.derived == ()


def test_a_completed_project_labelled_out_is_retired() -> None:
    """The opt-out label removes coverage, so a closed project's SME is retired."""
    manifest = _manifest(_team())
    first = plan_sync([_project("p1", ProjectPhase.COMPLETED)], [], manifest, [])
    labelled = _project("p1", ProjectPhase.COMPLETED, labels=frozenset({OPT_OUT_LABEL}))
    after = plan_sync([labelled], [], manifest, first.smes)
    assert after.sme(_project_sme_id("p1")).status is SmeStatus.RETIRED


def test_a_completed_project_sme_is_told_to_act_as_a_consultant() -> None:
    """Only a completed project's derived scope gets the completed-project section."""
    manifest = derive_project_scopes(
        _manifest(_team()), [_project("p1"), _project("p2", ProjectPhase.COMPLETED)]
    )
    completed = build_sme_prompt(manifest, "omni--p2")
    assert "# Completed project" in completed
    assert "Tracker project p2 is completed." in completed
    assert "Start no new build work" in completed
    assert "# Completed project" not in build_sme_prompt(manifest, "omni--p1")
    assert "# Completed project" not in build_sme_prompt(manifest, "omni--p2", PromptVersion.V2)


def test_labelling_a_project_out_pauses_its_sme_and_unlabelling_resumes_it() -> None:
    """The opt-out label pauses the SME by the manifest; removing it lifts the pause."""
    manifest = _manifest(_team())
    p1 = sme_id(TrackerScope(TrackerScopeKind.PROJECT, "p1"))
    first = plan_sync([_project("p1")], [], manifest, [])
    labelled = _project("p1", labels=frozenset({OPT_OUT_LABEL}))
    second = plan_sync([labelled], [], manifest, first.smes)
    paused = second.sme(p1)
    assert (paused.status, paused.paused_by) == (SmeStatus.PAUSED, PauseOrigin.MANIFEST)
    third = plan_sync([_project("p1")], [], manifest, second.smes)
    assert third.sme(p1).status is SmeStatus.DORMANT


def test_a_second_team_parses_and_a_second_scope_on_one_team_is_refused() -> None:
    """A manifest takes a scope per team, and refuses a second scope on the same team."""
    text = """
version: 1
scopes:
  - id: omni
    tracker: {kind: team, id: OMNI}
    repos:
      - repo: acme/omni
        paths: ["**"]
    checks: []
    model: claude-opus-5-5
"""
    assert parse_manifest(text).scope("omni").tracker == TEAM
    entry = (
        "  - id: web\n    tracker: {kind: team, id: KEY}\n    repos:\n"
        '      - repo: acme/web\n        paths: ["**"]\n'
        "    checks: []\n    model: claude-opus-5-5\n"
    )
    second = parse_manifest(text + entry.replace("KEY", "WEB"))
    assert second.scope("web").tracker.id == "WEB"
    with pytest.raises(ManifestError, match="a manifest holds one team scope per team"):
        parse_manifest(text + entry.replace("KEY", "OMNI"))


def test_a_team_family_owns_its_repositories_together() -> None:
    """A derived scope owns the team's paths, and others see one owner: the team scope."""
    manifest = derive_project_scopes(_manifest(_team(), _web()), [_project("p1"), _project("p2")])
    derived = manifest.scope("omni--p1")
    mine = ownership(manifest, REPO, ["src/a.py"], [derived])
    assert mine.own == frozenset({"omni", "omni--p1", "omni--p2"})
    assert mine.foreign == ()
    theirs = ownership(manifest, REPO, ["src/a.py"], [manifest.scope("web")])
    assert theirs.others == frozenset({"omni"})
    crossing = ownership(manifest, "acme/web", ["index.ts"], [derived])
    assert crossing.others == frozenset({"web"})


def test_pull_requests_on_team_repositories_wake_only_the_team_hub() -> None:
    """Derived co-owners collapse to the team hub SME when routing a pull request."""
    manifest = derive_project_scopes(_manifest(_team()), [_project("p1"), _project("p2")])
    route = manifest_router(manifest)
    assert route(RepoRef("acme", "omni"), ["src/a.py"]) == frozenset({TEAM_ID})


def test_an_issue_in_no_project_goes_to_its_team_hub() -> None:
    """A team issue with no project wakes the team hub unless the hub is off."""
    smes = plan_sync([_project("p1")], [], _manifest(_team()), []).smes
    loose = Issue(IssueKey("OMNI-1"), "work", TODO)
    assert team_owner(loose, smes) == TEAM_ID
    assert team_owner(replace(loose, project_id="p1"), smes) is None
    assert team_owner(Issue(IssueKey("WEB-1"), "work", TODO), smes) is None
    paused = [
        replace(sme, status=SmeStatus.PAUSED, paused_by=PauseOrigin.MANIFEST)
        if sme.agent_id == TEAM_ID
        else sme
        for sme in smes
    ]
    assert team_owner(loose, paused) is None


async def test_the_sync_poller_rewires_when_the_derived_scopes_change(tmp_path: Path) -> None:
    """A project joining, completing or leaving triggers a rewire, and a quiet sync does not."""
    tracker = InMemoryTracker(BOT)
    tracker.add_project(_project("p1"))
    store = SqliteRegistryStore(tmp_path)
    manifest = _manifest(_team())
    wired = derived_scopes(derive_project_scopes(manifest, [_project("p1")]))
    poller = RegistrySyncPoller(tracker, store, manifest, wired=wired)
    rewires: list[None] = []
    poller.on_rescoped = lambda: rewires.append(None)
    await poller.poll_once()
    assert rewires == []
    tracker.add_project(_project("p2"))
    await poller.poll_once()
    assert len(rewires) == 1
    await poller.poll_once()
    assert len(rewires) == 1
    tracker.add_project(_project("p2", ProjectPhase.COMPLETED))
    await poller.poll_once()
    assert len(rewires) == 2
    tracker.add_project(_project("p2", ProjectPhase.CANCELED))
    await poller.poll_once()
    assert len(rewires) == 3


async def test_the_sync_poller_rewires_when_a_listed_scope_s_project_completes(
    tmp_path: Path,
) -> None:
    """A listed project scope turning consultant rewires local mode."""
    tracker = InMemoryTracker(BOT)
    tracker.add_project(_project("p1"))
    store = SqliteRegistryStore(tmp_path)
    manifest = _manifest(_team(), _explicit("p1"))
    wired = covered_scopes(derive_project_scopes(manifest, [_project("p1")]))
    poller = RegistrySyncPoller(tracker, store, manifest, wired=wired)
    rewires: list[None] = []
    poller.on_rescoped = lambda: rewires.append(None)
    await poller.poll_once()
    assert rewires == []
    tracker.add_project(_project("p1", ProjectPhase.COMPLETED))
    await poller.poll_once()
    assert len(rewires) == 1
