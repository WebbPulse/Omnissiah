"""Tests for the SME registry: deriving, syncing and updating SMEs."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.core.manifest import (
    AdhocSettings,
    Autonomy,
    Manifest,
    Model,
    RepoRule,
    Scope,
    TrackerScope,
    TrackerScopeKind,
)
from omnissiah.core.models import Actor, ActorKind, AgentId, SessionRef
from omnissiah.core.registry import (
    ADHOC_AGENT_ID,
    DEFAULT_AUTONOMY,
    DEFAULT_MODEL,
    ChangeKind,
    PauseOrigin,
    Sme,
    SmeChange,
    SmeStatus,
    TrackerInitiative,
    TrackerProject,
    TrackerScopeState,
    combined_autonomy,
    combined_model,
    effective_autonomy,
    merge_change,
    plan_sync,
    sme_id,
    sme_tracker,
    sync_registry,
    with_status,
    with_wake,
)
from tests.fakes import InMemoryAutonomyOverrides, InMemoryRegistryStore, InMemoryTracker

if TYPE_CHECKING:
    from omnissiah.core.interfaces import RegistryStore

pytestmark = [pytest.mark.anyio, pytest.mark.component]

BOT = Actor("app-1", "omnissiah", ActorKind.APP)
WOKE = datetime(2026, 12, 8, 12, tzinfo=UTC)
EMPTY = Manifest(version=1, scopes=())
OMNI = AgentId("project-OMNI")
WEB = AgentId("project-WEB")
PLATFORM = AgentId("initiative-PLATFORM")


def _scope(
    scope_id: str,
    tracker: TrackerScope,
    autonomy: Autonomy = Autonomy.ACT,
    model: Model = Model.OPUS,
) -> Scope:
    """Build a manifest scope that reports to a tracker scope.

    Args:
        scope_id: The scope's id.
        tracker: The tracker scope it reports to.
        autonomy: Its autonomy.
        model: Its model.

    Returns:
        The scope.
    """
    return Scope(
        id=scope_id,
        tracker=tracker,
        repos=(RepoRule("WebbPulse/web", ("**",)),),
        checks=(),
        autonomy=autonomy,
        model=model,
    )


def _scope_changes(changes: tuple[SmeChange, ...]) -> list[SmeChange]:
    """Keep the changes to project and initiative SMEs, dropping the ad-hoc SME's.

    Args:
        changes: The changes a sync planned.

    Returns:
        The other changes, in order.
    """
    return [change for change in changes if change.agent_id != ADHOC_AGENT_ID]


def _project(key: str, state: TrackerScopeState = TrackerScopeState.OPEN) -> TrackerProject:
    """Build a tracker project.

    Args:
        key: The project's id, also used for its name.
        state: Its state.

    Returns:
        The project.
    """
    return TrackerProject(key, f"{key} project", state)


def _session(agent_id: AgentId, session_id: str = "s1") -> SessionRef:
    """Build a session pointer for an agent.

    Args:
        agent_id: The owning agent.
        session_id: The session id.

    Returns:
        The session pointer.
    """
    return SessionRef(agent_id, "omni", session_id)


def _tracker(
    *projects: TrackerProject, initiatives: tuple[TrackerInitiative, ...] = ()
) -> InMemoryTracker:
    """Build a fake tracker holding projects and initiatives.

    Args:
        projects: The projects to hold.
        initiatives: The initiatives to hold.

    Returns:
        The tracker.
    """
    tracker = InMemoryTracker(BOT)
    for project in projects:
        tracker.add_project(project)
    for initiative in initiatives:
        tracker.add_initiative(initiative)
    return tracker


def _listing(*keys: str) -> Manifest:
    """Build a manifest with one scope per named tracker project.

    Args:
        keys: The tracker project ids the manifest names.

    Returns:
        The manifest.
    """
    scopes = tuple(
        _scope(key.lower(), TrackerScope(TrackerScopeKind.PROJECT, key), Autonomy.OBSERVE)
        for key in keys
    )
    return Manifest(version=1, scopes=scopes)


def test_fake_store_satisfies_protocol() -> None:
    """Pyright checks the fake registry store against its Protocol."""
    store: RegistryStore = InMemoryRegistryStore()
    assert isinstance(store, InMemoryRegistryStore)


def test_sme_id_is_unique_per_kind_and_id() -> None:
    """A project and an initiative with the same id get different agent IDs."""
    project = sme_id(TrackerScope(TrackerScopeKind.PROJECT, "OMNI"))
    initiative = sme_id(TrackerScope(TrackerScopeKind.INITIATIVE, "OMNI"))
    assert project == AgentId("project-OMNI")
    assert initiative == AgentId("initiative-OMNI")


@pytest.mark.parametrize("kind", list(TrackerScopeKind))
def test_sme_tracker_inverts_sme_id(kind: TrackerScopeKind) -> None:
    """An SME's agent ID gives back its tracker scope, even when the id has dashes."""
    tracker = TrackerScope(kind, "web-site")
    assert sme_tracker(sme_id(tracker)) == tracker


@pytest.mark.parametrize("agent_id", ["OMNI", "team-OMNI", "project-", "subagent-x-1"])
def test_sme_tracker_rejects_ids_sme_id_never_makes(agent_id: str) -> None:
    """An ID that does not start with a tracker scope kind names no tracker scope."""
    assert sme_tracker(AgentId(agent_id)) is None


def test_every_open_project_and_initiative_gets_one_sme_with_safe_defaults() -> None:
    """Each open tracker scope yields exactly one new SME with safe defaults."""
    initiative = TrackerInitiative("PLATFORM", "Platform", project_ids=frozenset({"OMNI"}))
    result = plan_sync([_project("OMNI"), _project("WEB")], [initiative], EMPTY, [])
    assert [sme.agent_id for sme in result.smes] == [ADHOC_AGENT_ID, PLATFORM, OMNI, WEB]
    assert all(change.kind is ChangeKind.CREATED for change in result.changes)
    omni = result.sme(OMNI)
    assert omni.name == "OMNI project"
    assert omni.autonomy is DEFAULT_AUTONOMY
    assert omni.model is DEFAULT_MODEL
    assert omni.session is None
    assert omni.last_wake is None


def test_closed_and_archived_projects_get_no_sme() -> None:
    """Only open tracker scopes are given SMEs."""
    projects = [
        _project("OMNI"),
        _project("OLD", TrackerScopeState.CLOSED),
        _project("GONE", TrackerScopeState.ARCHIVED),
    ]
    result = plan_sync(projects, [], EMPTY, [])
    assert [sme.agent_id for sme in result.smes] == [ADHOC_AGENT_ID, OMNI]


def test_manifest_scopes_attach_to_their_tracker_scope() -> None:
    """Manifest scopes set the SME's scope ids, least autonomy and preferred model."""
    tracker = TrackerScope(TrackerScopeKind.PROJECT, "WEB")
    manifest = Manifest(
        version=1,
        scopes=(
            _scope("web", tracker, Autonomy.ACT, Model.FABLE),
            _scope("web-docs", tracker, Autonomy.PROPOSE, Model.OPUS),
        ),
    )
    result = plan_sync([_project("WEB")], [], manifest, [])
    web = result.sme(WEB)
    assert web.scope_ids == ("web", "web-docs")
    assert web.autonomy is Autonomy.PROPOSE
    assert web.model is Model.OPUS


def test_manifest_adds_initiative_scopes() -> None:
    """A manifest scope reporting to an initiative attaches to the initiative SME."""
    platform = TrackerScope(TrackerScopeKind.INITIATIVE, "PLATFORM")
    manifest = Manifest(version=1, scopes=(_scope("shared-ui", platform),))
    initiative = TrackerInitiative("PLATFORM", "Platform")
    result = plan_sync([], [initiative], manifest, [])
    assert result.sme(PLATFORM).scope_ids == ("shared-ui",)
    assert result.orphaned_scopes == ()


def test_manifest_scope_for_unknown_tracker_scope_is_orphaned() -> None:
    """A manifest scope whose tracker scope is not open creates no SME and is reported."""
    missing = TrackerScope(TrackerScopeKind.PROJECT, "NOPE")
    manifest = Manifest(version=1, scopes=(_scope("nope", missing),))
    result = plan_sync([_project("OMNI")], [], manifest, [])
    assert [sme.agent_id for sme in result.smes] == [ADHOC_AGENT_ID, OMNI]
    assert result.orphaned_scopes == ("nope",)


def test_initiative_knows_its_open_child_projects() -> None:
    """An initiative SME lists the SMEs of its open projects only."""
    initiative = TrackerInitiative(
        "PLATFORM", "Platform", project_ids=frozenset({"WEB", "OMNI", "OLD", "UNLISTED"})
    )
    projects = [_project("WEB"), _project("OMNI"), _project("OLD", TrackerScopeState.CLOSED)]
    result = plan_sync(projects, [initiative], EMPTY, [])
    assert result.sme(PLATFORM).children == (OMNI, WEB)
    assert result.sme(OMNI).children == ()


def test_resync_without_changes_is_a_no_op() -> None:
    """A second sync over the same inputs changes nothing."""
    first = plan_sync([_project("OMNI")], [], EMPTY, [])
    second = plan_sync([_project("OMNI")], [], EMPTY, first.smes)
    assert second.changes == ()
    assert second.smes == first.smes


@pytest.mark.parametrize(
    "projects",
    [
        [_project("OMNI", TrackerScopeState.CLOSED)],
        [_project("OMNI", TrackerScopeState.ARCHIVED)],
        [],
    ],
)
def test_closed_archived_or_missing_project_retires_its_sme(
    projects: list[TrackerProject],
) -> None:
    """A project that closes, is archived or vanishes retires its SME, session kept."""
    session = _session(OMNI)
    current = [
        Sme(
            agent_id=OMNI,
            tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
            name="OMNI project",
            status=SmeStatus.DORMANT,
            autonomy=DEFAULT_AUTONOMY,
            model=DEFAULT_MODEL,
            session=session,
        )
    ]
    result = plan_sync(projects, [], EMPTY, current)
    (change,) = _scope_changes(result.changes)
    assert change.kind is ChangeKind.RETIRED
    assert result.sme(OMNI).status is SmeStatus.RETIRED
    assert result.sme(OMNI).session == session


def test_retired_sme_stays_retired_without_a_change() -> None:
    """A sync does not re-retire an already retired SME."""
    first = plan_sync([_project("OMNI")], [], EMPTY, [])
    retired = plan_sync([], [], EMPTY, first.smes)
    again = plan_sync([], [], EMPTY, retired.smes)
    assert again.changes == ()


def test_reopened_project_revives_its_sme_with_its_session() -> None:
    """Reopening a listed project revives the same SME as dormant, keeping its session."""
    session = _session(OMNI)
    listing = _listing("OMNI")
    first = plan_sync([_project("OMNI")], [], listing, [])
    woke = [with_wake(first.sme(OMNI), WOKE, session)]
    retired = plan_sync([], [], listing, woke)
    revived = plan_sync([_project("OMNI")], [], listing, retired.smes)
    (change,) = revived.changes
    assert change.kind is ChangeKind.REVIVED
    omni = revived.sme(OMNI)
    assert omni.status is SmeStatus.DORMANT
    assert omni.session == session
    assert omni.last_wake == WOKE


def test_definition_change_keeps_status_and_session() -> None:
    """Renaming a project updates the SME but leaves the runner's fields alone."""
    first = plan_sync([_project("OMNI")], [], EMPTY, [])
    running = with_wake(with_status(first.sme(OMNI), SmeStatus.RUNNING), WOKE, _session(OMNI))
    renamed = TrackerProject("OMNI", "Omnissiah")
    result = plan_sync([renamed], [], EMPTY, [running])
    (change,) = _scope_changes(result.changes)
    assert change.kind is ChangeKind.UPDATED
    assert change.before == running
    omni = result.sme(OMNI)
    assert omni.name == "Omnissiah"
    assert omni.status is SmeStatus.RUNNING
    assert omni.session == running.session
    assert omni.last_wake == WOKE


def test_combined_defaults_with_no_scopes() -> None:
    """With no attached scopes the safest autonomy and the default model are used."""
    assert combined_autonomy([]) is Autonomy.OBSERVE
    assert combined_model([]) is DEFAULT_MODEL


def test_with_status_moves_between_live_states() -> None:
    """A live SME moves between dormant, running and paused."""
    sme = plan_sync([_project("OMNI")], [], EMPTY, []).sme(OMNI)
    paused = with_status(sme, SmeStatus.PAUSED)
    assert paused.status is SmeStatus.PAUSED
    assert with_status(paused, SmeStatus.DORMANT).status is SmeStatus.DORMANT


def test_with_status_refuses_retirement_and_revival() -> None:
    """Only a sync retires or revives an SME."""
    sme = plan_sync([_project("OMNI")], [], EMPTY, []).sme(OMNI)
    with pytest.raises(ValueError, match="only a registry sync retires"):
        with_status(sme, SmeStatus.RETIRED)
    retired = plan_sync([], [], EMPTY, [sme]).sme(OMNI)
    with pytest.raises(ValueError, match="only a registry sync revives"):
        with_status(retired, SmeStatus.DORMANT)


def test_with_wake_records_time_and_keeps_session_when_none() -> None:
    """A wake without a new session keeps the existing pointer."""
    sme = plan_sync([_project("OMNI")], [], EMPTY, []).sme(OMNI)
    first = with_wake(sme, WOKE, _session(OMNI))
    later = WOKE + timedelta(hours=1)
    second = with_wake(first, later, None)
    assert second.last_wake == later
    assert second.session == _session(OMNI)


def test_with_wake_rejects_naive_time_and_foreign_session() -> None:
    """A naive wake time or another agent's session is refused."""
    sme = plan_sync([_project("OMNI")], [], EMPTY, []).sme(OMNI)
    with pytest.raises(ValueError, match="timezone-aware"):
        with_wake(sme, datetime(2026, 12, 8, 12), None)  # noqa: DTZ001
    with pytest.raises(ValueError, match="session belongs to"):
        with_wake(sme, WOKE, _session(WEB))


async def test_new_tracker_project_yields_dormant_sme_on_next_sync() -> None:
    """Adding a listed project to the tracker creates its dormant SME on the next sync."""
    tracker = _tracker(_project("OMNI"))
    store = InMemoryRegistryStore()
    listing = _listing("OMNI", "WEB")
    await sync_registry(tracker, store, listing)
    tracker.add_project(_project("WEB"))
    result = await sync_registry(tracker, store, listing)
    assert [change.agent_id for change in result.changes] == [WEB]
    assert (await store.get(WEB)).status is SmeStatus.DORMANT
    assert [sme.agent_id for sme in await store.list_smes()] == [ADHOC_AGENT_ID, OMNI, WEB]


async def test_archived_tracker_project_retires_sme_in_store() -> None:
    """Archiving a project retires its stored SME on the next sync."""
    tracker = _tracker(_project("OMNI"))
    store = InMemoryRegistryStore()
    await sync_registry(tracker, store, EMPTY)
    tracker.add_project(_project("OMNI", TrackerScopeState.ARCHIVED))
    await sync_registry(tracker, store, EMPTY)
    assert (await store.get(OMNI)).status is SmeStatus.RETIRED


async def test_store_keeps_runner_fields_written_after_sync_read() -> None:
    """A stale sync's update does not clobber a status or wake the runner wrote since."""
    tracker = _tracker(_project("OMNI"))
    store = InMemoryRegistryStore()
    await sync_registry(tracker, store, EMPTY)
    stale = await store.list_smes()
    await store.set_status(OMNI, SmeStatus.RUNNING)
    await store.record_wake(OMNI, WOKE, _session(OMNI))
    tracker.add_project(TrackerProject("OMNI", "Omnissiah"))
    plan = plan_sync(await tracker.list_projects(), [], EMPTY, stale)
    await store.apply(plan.changes)
    omni = await store.get(OMNI)
    assert omni.name == "Omnissiah"
    assert omni.status is SmeStatus.RUNNING
    assert omni.session == _session(OMNI)
    assert omni.last_wake == WOKE


async def test_initiative_children_follow_the_tracker() -> None:
    """An initiative SME's children update when a child project closes."""
    initiative = TrackerInitiative("PLATFORM", "Platform", project_ids=frozenset({"OMNI", "WEB"}))
    tracker = _tracker(_project("OMNI"), _project("WEB"), initiatives=(initiative,))
    store = InMemoryRegistryStore()
    await sync_registry(tracker, store, EMPTY)
    assert (await store.get(PLATFORM)).children == (OMNI, WEB)
    tracker.add_project(_project("WEB", TrackerScopeState.CLOSED))
    await sync_registry(tracker, store, EMPTY)
    assert (await store.get(PLATFORM)).children == (OMNI,)


def test_overrides_replace_a_scope_level_in_either_direction() -> None:
    """A runtime override raises or lowers its scope, and the SME takes the least level."""
    tracker = TrackerScope(TrackerScopeKind.PROJECT, "OMNI")
    core = _scope("core", tracker, Autonomy.PROPOSE)
    docs = _scope("docs", tracker, Autonomy.ACT)
    assert combined_autonomy([core, docs]) is Autonomy.PROPOSE
    assert combined_autonomy([core, docs], {"core": Autonomy.ACT}) is Autonomy.ACT
    assert combined_autonomy([core, docs], {"docs": Autonomy.SHADOW}) is Autonomy.SHADOW
    assert combined_autonomy([core], {"other": Autonomy.SHADOW}) is Autonomy.PROPOSE


async def test_effective_autonomy_follows_overrides_without_a_sync() -> None:
    """An override set after the sync changes the level the next turn enforces."""
    tracker = TrackerScope(TrackerScopeKind.PROJECT, "OMNI")
    manifest = Manifest(version=1, scopes=(_scope("core", tracker, Autonomy.PROPOSE),))
    sme = plan_sync([_project("OMNI")], [], manifest, []).sme(OMNI)
    overrides = InMemoryAutonomyOverrides()
    assert effective_autonomy(sme, manifest, await overrides.levels()) is Autonomy.PROPOSE
    await overrides.set_level("core", Autonomy.SHADOW)
    assert effective_autonomy(sme, manifest, await overrides.levels()) is Autonomy.SHADOW
    await overrides.set_level("core", None)
    assert effective_autonomy(sme, manifest, await overrides.levels()) is Autonomy.PROPOSE


def test_effective_autonomy_keeps_the_synced_level_for_unknown_scopes() -> None:
    """An SME whose scopes left the manifest keeps the autonomy it was synced with."""
    sme = plan_sync([_project("OMNI")], [], EMPTY, []).sme(OMNI)
    assert effective_autonomy(sme, EMPTY, {"core": Autonomy.ACT}) is DEFAULT_AUTONOMY


async def test_sync_creates_only_manifest_scopes_active() -> None:
    """Of many discovered scopes, only the one the manifest names is created dormant."""
    initiative = TrackerInitiative("PLATFORM", "Platform", project_ids=frozenset({"OMNI"}))
    keys = ("OMNI", "WEB", "CAR", "PORT", "STUP")
    tracker = _tracker(*(_project(key) for key in keys), initiatives=(initiative,))
    store = InMemoryRegistryStore()
    await sync_registry(tracker, store, _listing("OMNI"))
    smes = await store.list_smes()
    assert len(smes) == len(keys) + 2
    active = [sme.agent_id for sme in smes if sme.status is not SmeStatus.PAUSED]
    assert active == [ADHOC_AGENT_ID, OMNI]
    assert (await store.get(OMNI)).paused_by is None
    paused = [sme for sme in smes if sme.agent_id not in {OMNI, ADHOC_AGENT_ID}]
    assert all(sme.paused_by is PauseOrigin.MANIFEST for sme in paused)


async def test_resync_leaves_operator_resumed_sme_active() -> None:
    """An unlisted SME an operator resumed stays dormant across later syncs."""
    tracker = _tracker(_project("OMNI"), _project("WEB"))
    store = InMemoryRegistryStore()
    listing = _listing("OMNI")
    await sync_registry(tracker, store, listing)
    await store.set_status(WEB, SmeStatus.DORMANT)
    tracker.add_project(TrackerProject("WEB", "Web renamed"))
    await sync_registry(tracker, store, listing)
    await sync_registry(tracker, store, listing)
    web = await store.get(WEB)
    assert web.name == "Web renamed"
    assert web.status is SmeStatus.DORMANT
    assert web.paused_by is None


async def test_resync_leaves_operator_paused_listed_sme_paused() -> None:
    """A listed SME an operator paused stays paused, by the operator, across syncs."""
    tracker = _tracker(_project("OMNI"))
    store = InMemoryRegistryStore()
    await sync_registry(tracker, store, _listing("OMNI"))
    await store.set_status(OMNI, SmeStatus.PAUSED)
    await sync_registry(tracker, store, _listing("OMNI"))
    omni = await store.get(OMNI)
    assert omni.status is SmeStatus.PAUSED
    assert omni.paused_by is PauseOrigin.OPERATOR


async def test_listing_a_scope_lifts_its_manifest_pause() -> None:
    """Adding an unlisted scope to the manifest makes its paused SME dormant."""
    tracker = _tracker(_project("WEB"))
    store = InMemoryRegistryStore()
    await sync_registry(tracker, store, EMPTY)
    assert (await store.get(WEB)).paused_by is PauseOrigin.MANIFEST
    result = await sync_registry(tracker, store, _listing("WEB"))
    assert [change.kind for change in result.changes] == [ChangeKind.UPDATED]
    web = await store.get(WEB)
    assert web.status is SmeStatus.DORMANT
    assert web.paused_by is None


async def test_listing_a_scope_keeps_an_operator_pause() -> None:
    """Listing a scope an operator paused leaves it paused."""
    tracker = _tracker(_project("WEB"))
    store = InMemoryRegistryStore()
    await sync_registry(tracker, store, EMPTY)
    await store.set_status(WEB, SmeStatus.PAUSED)
    await sync_registry(tracker, store, _listing("WEB"))
    web = await store.get(WEB)
    assert web.status is SmeStatus.PAUSED
    assert web.paused_by is PauseOrigin.OPERATOR


async def test_dropping_a_scope_from_the_manifest_pauses_its_dormant_sme() -> None:
    """A dormant SME whose last manifest scope is removed is paused by the manifest."""
    tracker = _tracker(_project("OMNI"))
    store = InMemoryRegistryStore()
    await sync_registry(tracker, store, _listing("OMNI"))
    await sync_registry(tracker, store, EMPTY)
    omni = await store.get(OMNI)
    assert omni.status is SmeStatus.PAUSED
    assert omni.paused_by is PauseOrigin.MANIFEST


async def test_dropping_a_scope_leaves_a_running_sme_to_finish() -> None:
    """A sync does not pause an SME mid-turn when its scope leaves the manifest."""
    tracker = _tracker(_project("OMNI"))
    store = InMemoryRegistryStore()
    await sync_registry(tracker, store, _listing("OMNI"))
    await store.set_status(OMNI, SmeStatus.RUNNING)
    await sync_registry(tracker, store, EMPTY)
    assert (await store.get(OMNI)).status is SmeStatus.RUNNING


async def test_stale_manifest_pause_does_not_override_operator_resume() -> None:
    """A sync planned before an operator resume does not re-pause the SME."""
    tracker = _tracker(_project("OMNI"))
    store = InMemoryRegistryStore()
    await sync_registry(tracker, store, _listing("OMNI"))
    stale = await store.list_smes()
    await store.set_status(OMNI, SmeStatus.PAUSED)
    await store.set_status(OMNI, SmeStatus.DORMANT)
    await store.set_status(OMNI, SmeStatus.RUNNING)
    plan = plan_sync(await tracker.list_projects(), [], EMPTY, stale)
    await store.apply(plan.changes)
    assert (await store.get(OMNI)).status is SmeStatus.RUNNING


def test_reopened_unlisted_project_revives_paused_by_the_manifest() -> None:
    """Reopening an unlisted project revives its SME paused by the manifest."""
    first = plan_sync([_project("WEB")], [], EMPTY, [])
    retired = plan_sync([], [], EMPTY, first.smes)
    revived = plan_sync([_project("WEB")], [], EMPTY, retired.smes)
    web = revived.sme(WEB)
    assert web.status is SmeStatus.PAUSED
    assert web.paused_by is PauseOrigin.MANIFEST


def test_merge_change_without_before_keeps_stored_status() -> None:
    """An update with no prior entry to compare keeps what the store holds."""
    stored = with_status(plan_sync([_project("OMNI")], [], EMPTY, []).sme(OMNI), SmeStatus.RUNNING)
    listed = plan_sync([_project("OMNI")], [], _listing("OMNI"), []).sme(OMNI)
    merged = merge_change(stored, SmeChange(ChangeKind.UPDATED, listed))
    assert merged.status is SmeStatus.RUNNING
    assert merged.scope_ids == ("omni",)


def test_with_status_records_operator_pause_and_clears_it() -> None:
    """Pausing through `with_status` is the operator's; resuming clears the origin."""
    sme = plan_sync([_project("OMNI")], [], EMPTY, []).sme(OMNI)
    paused = with_status(sme, SmeStatus.PAUSED)
    assert paused.paused_by is PauseOrigin.OPERATOR
    assert with_status(paused, SmeStatus.DORMANT).paused_by is None


def test_sync_always_holds_a_dormant_adhoc_sme_with_manifest_settings() -> None:
    """The ad-hoc SME exists without scopes, is never manifest-paused, and takes `adhoc`."""
    manifest = Manifest(version=1, scopes=(), adhoc=AdhocSettings(Autonomy.ACT, Model.FABLE))
    result = plan_sync([_project("OMNI")], [], manifest, [])
    adhoc = result.sme(ADHOC_AGENT_ID)
    assert adhoc.tracker == TrackerScope(TrackerScopeKind.ADHOC, "summons")
    assert adhoc.status is SmeStatus.DORMANT
    assert adhoc.paused_by is None
    assert adhoc.scope_ids == ()
    assert adhoc.autonomy is Autonomy.ACT
    assert adhoc.model is Model.FABLE
    assert effective_autonomy(adhoc, manifest, {}) is Autonomy.ACT
    assert result.sme(OMNI).paused_by is PauseOrigin.MANIFEST


def test_adhoc_sme_is_never_retired_and_keeps_an_operator_pause() -> None:
    """With no tracker scopes left the ad-hoc SME stays, and an operator pause holds."""
    first = plan_sync([_project("OMNI")], [], EMPTY, [])
    paused = [
        sme if sme.agent_id != ADHOC_AGENT_ID else with_status(sme, SmeStatus.PAUSED)
        for sme in first.smes
    ]
    manifest = Manifest(version=1, scopes=(), adhoc=AdhocSettings(Autonomy.ACT))
    result = plan_sync([], [], manifest, paused)
    adhoc = result.sme(ADHOC_AGENT_ID)
    assert adhoc.status is SmeStatus.PAUSED
    assert adhoc.paused_by is PauseOrigin.OPERATOR
    assert adhoc.autonomy is Autonomy.ACT
    assert [change.kind for change in result.changes if change.agent_id == ADHOC_AGENT_ID] == [
        ChangeKind.UPDATED
    ]
    assert result.sme(OMNI).status is SmeStatus.RETIRED


def test_adhoc_sme_kind_round_trips_through_its_agent_id() -> None:
    """The ad-hoc agent ID names the ad-hoc tracker kind, as every other SME's does."""
    assert sme_tracker(ADHOC_AGENT_ID) == TrackerScope(TrackerScopeKind.ADHOC, "summons")


def test_opted_out_scope_attaches_to_nothing_and_is_not_orphaned() -> None:
    """An opted-out scope leaves its tracker scope's SME paused by the manifest."""
    web = TrackerScope(TrackerScopeKind.PROJECT, "WEB")
    missing = TrackerScope(TrackerScopeKind.PROJECT, "NOPE")
    manifest = Manifest(
        version=1,
        scopes=(
            replace(_scope("web", web), enabled=False),
            replace(_scope("nope", missing), enabled=False),
        ),
    )
    result = plan_sync([_project("WEB")], [], manifest, [])
    sme = result.sme(WEB)
    assert (sme.status, sme.paused_by, sme.scope_ids) == (
        SmeStatus.PAUSED,
        PauseOrigin.MANIFEST,
        (),
    )
    assert result.orphaned_scopes == ()


def test_opted_out_scope_leaves_its_opted_in_siblings_attached() -> None:
    """Only the opted-in scopes of a tracker scope attach, and set its autonomy."""
    web = TrackerScope(TrackerScopeKind.PROJECT, "WEB")
    manifest = Manifest(
        version=1,
        scopes=(
            _scope("web", web, Autonomy.ACT),
            replace(_scope("web-docs", web, Autonomy.OBSERVE), enabled=False),
        ),
    )
    sme = plan_sync([_project("WEB")], [], manifest, []).sme(WEB)
    assert (sme.status, sme.scope_ids, sme.autonomy) == (
        SmeStatus.DORMANT,
        ("web",),
        Autonomy.ACT,
    )


def test_opting_a_scope_out_and_back_in_pauses_and_resumes_its_sme() -> None:
    """A dormant SME is paused by the manifest when opted out and resumed when opted in."""
    listed = _listing("WEB")
    first = plan_sync([_project("WEB")], [], listed, [])
    opted_out = Manifest(version=1, scopes=(replace(listed.scopes[0], enabled=False),))
    second = plan_sync([_project("WEB")], [], opted_out, first.smes)
    paused = second.sme(WEB)
    assert (paused.status, paused.paused_by) == (SmeStatus.PAUSED, PauseOrigin.MANIFEST)
    third = plan_sync([_project("WEB")], [], listed, second.smes)
    resumed = third.sme(WEB)
    assert (resumed.status, resumed.paused_by, resumed.scope_ids) == (
        SmeStatus.DORMANT,
        None,
        ("web",),
    )
