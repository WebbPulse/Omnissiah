"""Tests for local mode's summons wiring: routing, the ledger, and no wake on scope entry."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from omnissiah.adapters.polling import lock_queue_sink
from omnissiah.core.events import event_key
from omnissiah.core.manifest import (
    Autonomy,
    Manifest,
    Model,
    RepoRule,
    Scope,
    TrackerScope,
    TrackerScopeKind,
)
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentId,
    Event,
    Issue,
    IssueKey,
    Status,
    StatusCategory,
    WakeReason,
)
from omnissiah.core.ownership import OwnershipConfig, parse_ownership
from omnissiah.core.registry import (
    ADHOC_AGENT_ID,
    ChangeKind,
    PauseOrigin,
    Sme,
    SmeChange,
    SmeStatus,
    TrackerProject,
    plan_sync,
    sync_registry,
)
from omnissiah.core.summons import Summons, SummonsKind, SummonsRouter
from omnissiah.local.app import SmeTools, summons_only_sink, summons_owners, summons_router
from omnissiah.local.autonomy import FileAutonomyOverrides, overrides_path
from tests.fakes import (
    InMemoryAuditSink,
    InMemoryLockQueue,
    InMemoryRegistryStore,
    InMemorySummonsLedger,
    InMemoryTracker,
    ManualClock,
)

pytestmark = [pytest.mark.anyio, pytest.mark.component]

NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
PERSON = Actor("user-1", "tyler", ActorKind.HUMAN)
TODO = Status("Todo", StatusCategory.UNSTARTED)
OMNI = AgentId("project-OMNI")
ROADMAP = AgentId("initiative-ROADMAP")
EMPTY = Manifest(version=1, scopes=())


def _sme(
    agent_id: AgentId,
    kind: TrackerScopeKind = TrackerScopeKind.PROJECT,
    *,
    children: tuple[AgentId, ...] = (),
    paused_by: PauseOrigin | None = None,
) -> Sme:
    """Build a scope SME.

    Args:
        agent_id: Its agent ID.
        kind: Whether it owns a project or an initiative.
        children: Its child SMEs.
        paused_by: Why it is paused, or None for a dormant, listed SME.

    Returns:
        The SME.
    """
    return Sme(
        agent_id=agent_id,
        tracker=TrackerScope(kind, agent_id.split("-", 1)[1]),
        name=agent_id,
        status=SmeStatus.DORMANT if paused_by is None else SmeStatus.PAUSED,
        autonomy=Autonomy.OBSERVE,
        model=Model.OPUS,
        scope_ids=("scope",) if paused_by is None else (),
        children=children,
        paused_by=paused_by,
    )


async def _registry(*smes: Sme) -> InMemoryRegistryStore:
    """Build a registry holding the ad-hoc SME and the given SMEs.

    Args:
        *smes: The scope SMEs.

    Returns:
        The registry.
    """
    store = InMemoryRegistryStore()
    adhoc = plan_sync([], [], EMPTY, []).sme(ADHOC_AGENT_ID)
    await store.apply([SmeChange(ChangeKind.CREATED, sme) for sme in (adhoc, *smes)])
    return store


def _summons(
    key: str,
    project_id: str | None,
    kind: SummonsKind = SummonsKind.MENTION,
    actor: Actor = PERSON,
) -> Summons:
    """Build a summons on an issue.

    Args:
        key: The issue key.
        project_id: The issue's project.
        kind: How the agent was summoned.
        actor: Who summoned it.

    Returns:
        The summons.
    """
    issue = Issue(IssueKey(key), "help", TODO, project_id=project_id)
    return Summons(kind, issue, f"up-{key}", NOW, "standupless", actor=actor)


def test_summons_owners_prefer_projects_and_skip_unlisted_and_adhoc_smes() -> None:
    """Project SMEs come before initiatives; unlisted and ad-hoc SMEs own nothing."""
    adhoc = plan_sync([], [], EMPTY, []).sme(ADHOC_AGENT_ID)
    owners = summons_owners(
        [
            adhoc,
            _sme(ROADMAP, TrackerScopeKind.INITIATIVE, children=(OMNI,)),
            _sme(OMNI),
            _sme(AgentId("project-WEB"), paused_by=PauseOrigin.MANIFEST),
        ]
    )
    assert [agent_id for agent_id, _ in owners] == [OMNI, ROADMAP]


async def test_router_sends_in_scope_summons_to_the_scope_sme_and_records_it() -> None:
    """A summons on an enabled scope's issue wakes its SME and is remembered for it."""
    store = await _registry(
        _sme(ROADMAP, TrackerScopeKind.INITIATIVE, children=(OMNI,)), _sme(OMNI)
    )
    ledger = InMemorySummonsLedger()
    event = await summons_router(store, ledger)(_summons("OMNI-1", "OMNI"))
    assert event.agent_id == OMNI
    assert event.reason is WakeReason.MENTION
    assert await ledger.summoned(OMNI) == {"OMNI-1"}
    assert await ledger.summoned(ADHOC_AGENT_ID) == frozenset()


@pytest.mark.parametrize("kind", list(SummonsKind))
async def test_router_sends_out_of_scope_summons_to_the_adhoc_sme(kind: SummonsKind) -> None:
    """A summons on an issue outside every enabled scope wakes the ad-hoc SME."""
    store = await _registry(
        _sme(OMNI), _sme(AgentId("project-CAR"), paused_by=PauseOrigin.MANIFEST)
    )
    ledger = InMemorySummonsLedger()
    event = await summons_router(store, ledger)(_summons("CAR-4", "CAR", kind))
    assert event.agent_id == ADHOC_AGENT_ID
    assert await ledger.summoned(ADHOC_AGENT_ID) == {"CAR-4"}


async def test_router_reads_the_registry_afresh_for_each_summons() -> None:
    """A scope opted in after the router was built owns the next summons on its issues."""
    store = await _registry()
    route = summons_router(store, InMemorySummonsLedger())
    assert (await route(_summons("OMNI-1", "OMNI"))).agent_id == ADHOC_AGENT_ID
    await store.apply([SmeChange(ChangeKind.CREATED, _sme(OMNI))])
    assert (await route(_summons("OMNI-2", "OMNI"))).agent_id == OMNI


AREAS = parse_ownership("version: 1\nowner: alice\nareas:\n  - id: platform\n    teams: [PLAT]\n")


def _scope(scope_id: str, kind: TrackerScopeKind, tracker_id: str) -> Scope:
    """Build a manifest scope reporting to one tracker team or project."""
    return Scope(
        id=scope_id,
        tracker=TrackerScope(kind, tracker_id),
        repos=(RepoRule(repo="example/x", paths=("**",)),),
        checks=(),
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
    )


AREA_MANIFEST = Manifest(
    version=1,
    scopes=(
        _scope("scope", TrackerScopeKind.TEAM, "PLAT"),
        _scope("shop", TrackerScopeKind.TEAM, "SHOP"),
        _scope("lib", TrackerScopeKind.PROJECT, "proj-lib"),
    ),
)


async def _areas() -> OwnershipConfig:
    """Read the area config in force."""
    return AREAS


async def test_router_sends_a_loose_area_team_ticket_to_the_team_scope_sme() -> None:
    """A summons on an area team's issue in no scope wakes the SME of the team scope."""
    store = await _registry(_sme(OMNI))
    ledger = InMemorySummonsLedger()
    event = await summons_router(store, ledger, _areas, AREA_MANIFEST)(_summons("PLAT-3", None))
    assert event.agent_id == OMNI
    assert await ledger.summoned(OMNI) == {"PLAT-3"}


async def test_router_keeps_the_adhoc_sme_for_teams_no_area_owns() -> None:
    """A summons on a team outside every area still wakes the ad-hoc SME."""
    store = await _registry(_sme(OMNI))
    route = summons_router(store, InMemorySummonsLedger(), _areas, AREA_MANIFEST)
    assert (await route(_summons("CAR-4", None))).agent_id == ADHOC_AGENT_ID


async def test_router_keeps_the_adhoc_sme_when_the_team_scope_sme_is_not_enabled() -> None:
    """An area whose team scope has no enabled SME leaves the summons to the ad-hoc SME."""
    store = await _registry(_sme(OMNI, paused_by=PauseOrigin.MANIFEST))
    route = summons_router(store, InMemorySummonsLedger(), _areas, AREA_MANIFEST)
    assert (await route(_summons("PLAT-3", None))).agent_id == ADHOC_AGENT_ID


LIB = AgentId("project-LIB")


async def test_router_sends_an_area_ticket_to_the_scope_of_its_project() -> None:
    """An area ticket goes to the scope on its project, and to the team scope without one."""
    store = await _registry(_sme(OMNI), replace(_sme(LIB), scope_ids=("lib",)))
    route = summons_router(store, InMemorySummonsLedger(), _areas, AREA_MANIFEST)
    assert (await route(_summons("PLAT-5", "proj-lib"))).agent_id == LIB
    assert (await route(_summons("PLAT-6", None))).agent_id == OMNI
    without_manifest = summons_router(store, InMemorySummonsLedger(), _areas)
    assert (await without_manifest(_summons("PLAT-7", "proj-lib"))).agent_id == ADHOC_AGENT_ID


HUB = AgentId("workspace-acme")
TWO_AREAS = parse_ownership(
    "version: 1\nowner: alice\nareas:\n  - id: platform\n    teams: [PLAT]\n"
    "  - id: shop\n    teams: [SHOP]\n"
)


async def _two_areas() -> OwnershipConfig:
    """Read an area config with two areas."""
    return TWO_AREAS


def _two_area_router(store: InMemoryRegistryStore, ledger: InMemorySummonsLedger) -> SummonsRouter:
    """Build a router over the two-area config and its manifest."""
    return summons_router(store, ledger, _two_areas, AREA_MANIFEST)


async def test_router_sends_a_cross_area_ticket_to_the_hub() -> None:
    """A shop ticket filed in the platform area's project wakes the hub, not the project SME."""
    store = await _registry(_sme(OMNI), _sme(HUB, TrackerScopeKind.WORKSPACE))
    ledger = InMemorySummonsLedger()
    event = await _two_area_router(store, ledger)(_summons("SHOP-5", "OMNI"))
    assert event.agent_id == HUB
    assert await ledger.summoned(HUB) == {"SHOP-5"}
    assert await ledger.summoned(OMNI) == frozenset()


async def test_router_sends_an_unowned_ticket_to_the_hub() -> None:
    """A ticket no area owns wakes the hub instead of the ad-hoc SME."""
    store = await _registry(_sme(OMNI), _sme(HUB, TrackerScopeKind.WORKSPACE))
    event = await _two_area_router(store, InMemorySummonsLedger())(_summons("CAR-4", None))
    assert event.agent_id == HUB


async def test_router_keeps_single_area_tickets_with_their_area() -> None:
    """An app's summons on a ticket one area owns still wakes that area's SME."""
    store = await _registry(_sme(OMNI), _sme(HUB, TrackerScopeKind.WORKSPACE))
    route = _two_area_router(store, InMemorySummonsLedger())
    assert (await route(_summons("PLAT-3", "OMNI", actor=BOT))).agent_id == OMNI
    assert (await route(_summons("PLAT-4", None, actor=BOT))).agent_id == OMNI


async def test_router_without_an_area_config_sends_unowned_work_to_the_hub() -> None:
    """With no ownership config, an issue no scope owns goes to the hub, not ad-hoc."""
    store = await _registry(_sme(OMNI), _sme(HUB, TrackerScopeKind.WORKSPACE))
    ledger = InMemorySummonsLedger()
    route = summons_router(store, ledger)
    assert (await route(_summons("CAR-4", None, actor=BOT))).agent_id == HUB
    assert (await route(_summons("CAR-5", "NOBODY", actor=BOT))).agent_id == HUB
    assert (await route(_summons("SHOP-5", "OMNI", actor=BOT))).agent_id == OMNI
    assert await ledger.summoned(HUB) == frozenset({IssueKey("CAR-4"), IssueKey("CAR-5")})


async def test_router_without_a_hub_leaves_unowned_work_to_the_adhoc_sme() -> None:
    """With no workspace hub, an issue no scope owns still goes to the ad-hoc SME."""
    store = await _registry(_sme(OMNI))
    route = summons_router(store, InMemorySummonsLedger())
    assert (await route(_summons("CAR-4", None, actor=BOT))).agent_id == ADHOC_AGENT_ID
    assert (await route(_summons("SHOP-5", "OMNI", actor=BOT))).agent_id == OMNI


@pytest.mark.parametrize("kind", list(SummonsKind))
async def test_router_sends_a_person_summons_to_the_root_and_records_both(
    kind: SummonsKind,
) -> None:
    """A person's summons wakes the root SME, and the owner routing picked is recorded too."""
    store = await _registry(_sme(OMNI), _sme(HUB, TrackerScopeKind.WORKSPACE))
    ledger = InMemorySummonsLedger()
    event = await summons_router(store, ledger)(_summons("OMNI-9", "OMNI", kind))
    assert event.agent_id == HUB
    assert event.actor == PERSON
    assert await ledger.summoned(HUB) == {"OMNI-9"}
    assert await ledger.summoned(OMNI) == {"OMNI-9"}


async def test_router_keeps_a_person_summons_with_the_owner_without_a_root() -> None:
    """With no workspace SME, a person's summons still wakes the SME routing picked."""
    paused = _sme(HUB, TrackerScopeKind.WORKSPACE, paused_by=PauseOrigin.MANIFEST)
    store = await _registry(_sme(OMNI), paused)
    ledger = InMemorySummonsLedger()
    event = await summons_router(store, ledger)(_summons("OMNI-9", "OMNI"))
    assert event.agent_id == OMNI
    assert await ledger.summoned(HUB) == frozenset()


async def test_router_skips_a_hub_the_manifest_paused() -> None:
    """A hub opted out in the manifest leaves unowned work to the ad-hoc SME."""
    hub = _sme(HUB, TrackerScopeKind.WORKSPACE, paused_by=PauseOrigin.MANIFEST)
    store = await _registry(_sme(OMNI), hub)
    event = await _two_area_router(store, InMemorySummonsLedger())(_summons("CAR-4", None))
    assert event.agent_id == ADHOC_AGENT_ID


def _event(reason: WakeReason, upstream_id: str, agent_id: AgentId = OMNI) -> Event:
    """Build a polled event.

    Args:
        reason: The wake reason.
        upstream_id: Its upstream ID.
        agent_id: The SME it is for.

    Returns:
        The event.
    """
    return Event(
        event_key(reason, "standupless", upstream_id),
        agent_id,
        reason,
        NOW,
        issue=IssueKey("OMNI-1"),
        source="standupless",
    )


async def test_an_issue_entering_a_scope_wakes_nothing() -> None:
    """A page of only scope-entry events enqueues no wake at all."""
    queue = InMemoryLockQueue(ManualClock(NOW))
    sink = summons_only_sink(lock_queue_sink(queue))
    await sink([_event(WakeReason.ISSUE_ENTERED_SCOPE, "a")])
    assert await queue.claim("test", timedelta(minutes=1)) is None


async def test_summonses_still_wake_when_a_scope_entry_shares_their_page() -> None:
    """Delegations and mentions on the same page as a scope entry are enqueued without it."""
    queue = InMemoryLockQueue(ManualClock(NOW))
    sink = summons_only_sink(lock_queue_sink(queue))
    await sink(
        [
            _event(WakeReason.ISSUE_ENTERED_SCOPE, "a"),
            _event(WakeReason.DELEGATION, "b"),
            _event(WakeReason.MENTION, "c", ADHOC_AGENT_ID),
        ]
    )
    woken: dict[AgentId, list[WakeReason]] = {}
    while (lease := await queue.claim("test", timedelta(minutes=1))) is not None:
        woken[lease.wake.agent_id] = [event.reason for event in lease.wake.events]
    assert woken == {OMNI: [WakeReason.DELEGATION], ADHOC_AGENT_ID: [WakeReason.MENTION]}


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


async def test_routed_summons_lets_the_adhoc_sme_act_on_that_issue_only(tmp_path: Path) -> None:
    """After a summons is routed, the ad-hoc SME's next turn may comment there, not elsewhere."""
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject("CAR", "Cars"))
    tracker.add_issue(Issue(IssueKey("CAR-4"), "help", TODO, project_id="CAR"))
    tracker.add_issue(Issue(IssueKey("CAR-5"), "other", TODO, project_id="CAR"))
    store = await _registry()
    ledger = InMemorySummonsLedger()
    overrides = FileAutonomyOverrides(overrides_path(tmp_path))
    tools = SmeTools(store, tracker, EMPTY, InMemoryAuditSink(), overrides, ledger=ledger)
    refused = await _call(tools, ADHOC_AGENT_ID, "comment_on_issue", issue="CAR-4", body="hi")
    assert "CAR-4 is outside this SME's tracker scope" in refused
    await summons_router(store, ledger)(_summons("CAR-4", "CAR"))
    allowed = await _call(tools, ADHOC_AGENT_ID, "comment_on_issue", issue="CAR-4", body="on it")
    assert "outside" not in allowed
    assert [comment.body for comment in tracker.comments[IssueKey("CAR-4")]] == ["on it"]
    other = await _call(tools, ADHOC_AGENT_ID, "comment_on_issue", issue="CAR-5", body="hi")
    assert "CAR-5 is outside this SME's tracker scope" in other


async def test_summons_in_an_opted_out_scope_goes_to_the_adhoc_sme() -> None:
    """Opting a scope out sends the next summons on its issues to the ad-hoc SME."""
    scope = Scope(
        id="omnissiah",
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
        repos=(RepoRule("WebbPulse/Omnissiah", ("**",)),),
        checks=(),
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
    )
    tracker = InMemoryTracker(BOT)
    tracker.add_project(TrackerProject("OMNI", "Omnissiah"))
    store = InMemoryRegistryStore()
    route = summons_router(store, InMemorySummonsLedger())
    await sync_registry(tracker, store, Manifest(version=1, scopes=(scope,)))
    assert (await route(_summons("OMNI-1", "OMNI"))).agent_id == OMNI
    opted_out = Manifest(version=1, scopes=(replace(scope, enabled=False),))
    await sync_registry(tracker, store, opted_out)
    assert (await route(_summons("OMNI-2", "OMNI"))).agent_id == ADHOC_AGENT_ID
