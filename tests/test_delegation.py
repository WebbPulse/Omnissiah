"""Tests for delegation between SMEs: the guardrails, events, tools and local path."""

from __future__ import annotations

import asyncio
import itertools
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

import pytest

from omnissiah.core.ask import ASK_HEADING, TurnEvent, TurnEventKind, ask_event
from omnissiah.core.delegation import (
    ASK_SME_TOOL,
    DELEGATE_TOOL,
    DELEGATION_HEADING,
    DELEGATION_REPLY_HEADING,
    DELEGATION_SOURCE,
    MAX_CLOSEST_TARGETS,
    MAX_DELEGATION_DEPTH,
    MAX_DELEGATION_WAIT,
    MAX_LISTED_TARGETS,
    QUESTION_PREFIX,
    Delegation,
    DelegationAnswer,
    DelegationChain,
    DelegationDirectory,
    DelegationFailedError,
    DelegationHandle,
    DelegationKind,
    DelegationOutcome,
    DelegationRefusedError,
    DelegationTarget,
    WaitingTurns,
    delegate,
    delegating_sme,
    delegation_directory,
    delegator_actor,
    is_delegated,
    is_delegation_reply,
    is_operator_asked,
    reply_event,
    resolve_scope,
    unknown_sme,
)
from omnissiah.core.manifest import (
    Autonomy,
    Model,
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
    TurnOutcome,
    TurnResult,
    Wake,
    WakeReason,
)
from omnissiah.core.prompt import build_sme_prompt
from omnissiah.core.registry import (
    ChangeKind,
    Sme,
    SmeChange,
    SmeStatus,
    TrackerInitiative,
    TrackerProject,
    sme_id,
    sync_registry,
)
from omnissiah.core.sme_tree import NodeKind, NodeState, build_sme_tree, with_issue_teams
from omnissiah.core.team_scopes import ProjectPhase, TrackerScopeState, derive_project_scopes
from omnissiah.core.turn import render_wake
from omnissiah.local.audit_store import SqliteAuditSink
from omnissiah.local.delegate import LocalDelegations, LocalDelegator, TreeDirectory
from omnissiah.local.delegation_store import DelegationStatus, SqliteDelegationStore
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.turn_stream import SqliteTurnStream
from omnissiah.tools import SmeToolset, ToolContext, delegated_issues
from tests.fakes import (
    InMemoryAuditSink,
    InMemoryAutonomyOverrides,
    InMemoryRegistryStore,
    InMemoryTracker,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from omnissiah.core.models import Event, RuntimeStatus, SessionRef

pytestmark = [pytest.mark.anyio, pytest.mark.component]

BOT: Final = Actor("app-1", "omnissiah", ActorKind.APP)
ROOT: Final = AgentId("workspace-acme")
TEAM: Final = AgentId("team-OMNI")
MODULES: Final = AgentId("project-P1")
SHOP: Final = AgentId("project-P2")
CHAT: Final = AgentId("project-P12")
NOW: Final = datetime(2026, 12, 11, 12, tzinfo=UTC)
FAST: Final = timedelta(milliseconds=10)
TODO: Final = Status("Todo", StatusCategory.UNSTARTED)


def _scope(scope_id: str, kind: str, tracker_id: str, extra: str = "") -> str:
    """Render one manifest scope as YAML."""
    repos = "[]" if kind == "workspace" else f'[{{repo: acme/{scope_id}, paths: ["**"]}}]'
    return (
        f"  - id: {scope_id}\n"
        f"    tracker: {{kind: {kind}, id: {tracker_id}}}\n"
        f"    repos: {repos}\n"
        "    checks: []\n"
        "    model: claude-opus-5-5\n"
        f"{extra}"
    )


MANIFEST_TEXT: Final = "version: 1\nscopes:\n" + "".join(
    [
        _scope("hub", "workspace", "acme"),
        _scope("omni-team", "team", "OMNI"),
        _scope("modules", "project", "P1"),
        _scope("shop", "project", "P2"),
        _scope("legacy", "project", "P3", "    enabled: false\n"),
        _scope("chat", "project", "P12"),
    ]
)
PROJECTS: Final = (
    TrackerProject("P1", "Modules", team_keys=frozenset({"PLAT"})),
    TrackerProject("P2", "Shop", team_keys=frozenset({"SHOP"})),
    TrackerProject("P3", "Legacy", team_keys=frozenset({"SHOP"})),
    TrackerProject("P12", "Chat backend", team_keys=frozenset({"OMNI"})),
)
MANIFEST: Final = derive_project_scopes(parse_manifest(MANIFEST_TEXT), PROJECTS)
DIRECTORY: Final = delegation_directory(build_sme_tree(MANIFEST, PROJECTS), MANIFEST)


@dataclass(slots=True)
class _Delegator:
    """A delegator that records each request and hands back a scripted answer.

    Attributes:
        answers: The answer each target gives, or None for one that never answers.
        refusal: Why every send is refused, or None to accept them.
        sends: Each request sent, as caller, target, request and chain.
        kinds: The kind of each request sent.
        issues: The issue each request sent names, if any.
        served: The asks each request sent names as served.
        waited: Each answer waited for, as target, ask ID and wait.
    """

    answers: dict[AgentId, DelegationAnswer | None] = field(
        default_factory=dict[AgentId, DelegationAnswer | None]
    )
    refusal: str | None = None
    sends: list[tuple[AgentId, AgentId, str, DelegationChain]] = field(
        default_factory=list[tuple[AgentId, AgentId, str, DelegationChain]]
    )
    kinds: list[DelegationKind] = field(default_factory=list[DelegationKind])
    issues: list[IssueKey | None] = field(default_factory=list[IssueKey | None])
    served: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])
    waited: list[tuple[AgentId, str, timedelta]] = field(
        default_factory=list[tuple[AgentId, str, timedelta]]
    )

    async def send(  # noqa: PLR0913
        self,
        caller: AgentId,
        target: AgentId,
        request: str,
        chain: DelegationChain,
        kind: DelegationKind,
        *,
        issue: IssueKey | None = None,
        serves: Sequence[str] = (),
    ) -> str:
        """Record a request.

        Args:
            caller: The delegating SME.
            target: The SME asked.
            request: What it is asked.
            chain: The chain the target's turn runs under.
            kind: What it asks of the target.
            issue: The issue the request names, if any.
            serves: The asks the request names as served.

        Returns:
            The ask's ID.

        Raises:
            DelegationRefusedError: If the delegator refuses every send.
        """
        if self.refusal is not None:
            raise DelegationRefusedError(self.refusal)
        self.sends.append((caller, target, request, chain))
        self.kinds.append(kind)
        self.issues.append(issue)
        self.served.append(tuple(serves))
        return f"ask-{len(self.sends)}"

    async def answer(
        self, target: AgentId, ask_id: str, max_wait: timedelta
    ) -> DelegationAnswer | None:
        """Give the target's scripted answer.

        Args:
            target: The SME asked.
            ask_id: The ask's ID.
            max_wait: How long to wait.

        Returns:
            The scripted answer, or a completed default.
        """
        self.waited.append((target, ask_id, max_wait))
        return self.answers.get(target, DelegationAnswer(ok=True, text=f"{target} answers"))


@dataclass(slots=True)
class _Observer:
    """A turn observer that keeps every event.

    Attributes:
        events: The events, in order.
    """

    events: list[TurnEvent] = field(default_factory=list[TurnEvent])

    async def emit(self, event: TurnEvent) -> None:
        """Keep one event.

        Args:
            event: The event.
        """
        self.events.append(event)

    @property
    def bodies(self) -> list[tuple[TurnEventKind, dict[str, Any]]]:
        """Each event's kind and parsed body."""
        return [(event.kind, json.loads(event.text)) for event in self.events]


@dataclass(slots=True)
class _Ticker:
    """A monotonic clock that moves a fixed step each read.

    Attributes:
        now: The current reading.
        step: How far each read moves it.
    """

    now: float = 0.0
    step: float = 1.5

    def __call__(self) -> float:
        """Read and advance the clock.

        Returns:
            The reading before the advance.
        """
        reading = self.now
        self.now += self.step
        return reading


async def _directory() -> DelegationDirectory:
    """Read the test tree's directory."""
    return DIRECTORY


def _delegation(
    delegator: _Delegator,
    observer: _Observer | None = None,
    chain: DelegationChain | None = None,
) -> Delegation:
    """Build a delegation over the test tree."""
    return Delegation(
        delegator=delegator,
        directory=_directory,
        chain=DelegationChain() if chain is None else chain,
        observer=observer,
        max_wait=timedelta(minutes=2),
        clock=_Ticker(),
    )


async def test_a_delegation_returns_its_handle_at_once_without_waiting() -> None:
    """By default the request is sent under the caller's chain and only its handle returns."""
    delegator = _Delegator(answers={MODULES: DelegationAnswer(ok=True, text="v2 ships Friday")})
    result = await delegate(_delegation(delegator), ROOT, "modules", "when does v2 ship?")
    assert result.handle == DelegationHandle(
        "ask-1", MODULES, DelegationKind.DELEGATE, Autonomy.OBSERVE
    )
    assert result.answer is None
    assert delegator.sends == [(ROOT, MODULES, "when does v2 ship?", DelegationChain((ROOT,)))]
    assert delegator.kinds == [DelegationKind.DELEGATE]
    assert delegator.waited == []
    described = result.describe()
    assert "ask-1" in described
    assert "delegation_replied" in described


async def test_a_short_wait_returns_an_answer_that_arrives_in_time() -> None:
    """A caller that asks to wait gets the answer back within its turn."""
    delegator = _Delegator(answers={MODULES: DelegationAnswer(ok=True, text="v2 ships Friday")})
    delegation = _delegation(delegator)
    result = await delegate(delegation, ROOT, "modules", "when?", wait=timedelta(seconds=5))
    assert result.answer == DelegationAnswer(ok=True, text="v2 ships Friday")
    assert result.describe().startswith("v2 ships Friday\n\n")
    assert f"{MODULES} runs at autonomy observe" in result.describe()
    assert delegator.waited == [(MODULES, "ask-1", timedelta(seconds=5))]


async def test_the_wait_is_capped_at_the_delegation_s_maximum() -> None:
    """A wait longer than the delegation allows is cut to its maximum."""
    delegator = _Delegator()
    delegation = Delegation(delegator=delegator, directory=_directory, clock=_Ticker())
    await delegate(delegation, ROOT, "modules", "when?", wait=timedelta(hours=1))
    assert delegator.waited == [(MODULES, "ask-1", MAX_DELEGATION_WAIT)]


async def test_an_ask_sends_a_question_only() -> None:
    """An ask is marked as a question so the target takes on no work for it."""
    delegator = _Delegator()
    result = await delegate(
        _delegation(delegator), ROOT, "shop", "who owns checkout?", kind=DelegationKind.ASK
    )
    assert delegator.sends[0][2] == f"{QUESTION_PREFIX}who owns checkout?"
    assert delegator.kinds == [DelegationKind.ASK]
    assert result.handle.kind is DelegationKind.ASK
    assert "question ask-1" in result.describe()


async def test_a_target_may_be_named_by_agent_id() -> None:
    """The agent ID resolves the same SME as its scope id."""
    delegator = _Delegator()
    await delegate(_delegation(delegator), ROOT, str(TEAM), "status?")
    assert [send[1] for send in delegator.sends] == [TEAM]


async def test_events_are_emitted_started_then_completed() -> None:
    """A delegation streams started, then completed with its duration and outcome."""
    observer = _Observer()
    await delegate(_delegation(_Delegator(), observer), ROOT, "omni-team", "plan?")
    assert [event.tool for event in observer.events] == [DELEGATE_TOOL, DELEGATE_TOOL]
    (first, started), (second, completed) = observer.bodies
    assert (first, second) == (TurnEventKind.DELEGATION_STARTED, TurnEventKind.DELEGATION_COMPLETED)
    assert started == {
        "caller": ROOT,
        "target": TEAM,
        "scope": "omni-team",
        "name": "OMNI",
        "kind": "team",
        "ask_id": "ask-1",
        "request": "plan?",
    }
    assert completed["outcome"] == DelegationOutcome.SENT
    assert completed["duration_ms"] == 1500
    assert completed["ask_id"] == "ask-1"


async def test_self_delegation_is_refused_before_anything_is_sent() -> None:
    """An SME cannot delegate to itself, and the refusal lists where it can."""
    delegator = _Delegator()
    observer = _Observer()
    with pytest.raises(DelegationRefusedError, match="is this SME") as refused:
        await delegate(_delegation(delegator, observer), ROOT, "hub", "anything?")
    assert "Valid targets" in str(refused.value)
    assert delegator.sends == []
    assert observer.events == []


async def test_an_unknown_target_is_refused_with_the_closest_candidates() -> None:
    """An unknown target names the closest SMEs the caller may ask and never says one is down."""
    delegator = _Delegator()
    with pytest.raises(DelegationRefusedError, match="unknown target 'shopp'") as refused:
        await delegate(_delegation(delegator), ROOT, "shopp", "anything?")
    message = str(refused.value)
    candidates = [line for line in message.splitlines() if line.startswith("- ")]
    assert candidates[0].startswith("- shop (")
    assert len(candidates) <= MAX_CLOSEST_TARGETS
    assert "- legacy (" not in message
    assert "- hub (" not in message
    assert "running" not in message
    assert delegator.sends == []


def test_a_target_resolves_by_exact_id() -> None:
    """An agent ID or scope id resolves to its SME alone."""
    assert DIRECTORY.resolve(str(MODULES)) == DIRECTORY.resolve("modules")
    (found,) = DIRECTORY.resolve("modules")
    assert found.agent_id == MODULES


@pytest.mark.parametrize(
    ("name", "agent_id"),
    [
        ("CHAT BACKEND", CHAT),
        ("chat-backend", CHAT),
        ("Chat", CHAT),
        ("backend", CHAT),
        ("shop", SHOP),
        ("PROJECT-p12", CHAT),
        ("OMNI-TEAM", TEAM),
    ],
)
def test_a_target_resolves_by_name_case_insensitively(name: str, agent_id: AgentId) -> None:
    """A name, slug, prefix or substring resolves whatever its case."""
    assert [found.agent_id for found in DIRECTORY.resolve(name)] == [agent_id]


@pytest.mark.parametrize(("key", "agent_id"), [("omni", TEAM), ("p12", CHAT), ("P2", SHOP)])
def test_a_target_resolves_by_tracker_key(key: str, agent_id: AgentId) -> None:
    """A team key or project key resolves to the SME that serves it."""
    assert [found.agent_id for found in DIRECTORY.resolve(key)] == [agent_id]


def test_an_unknown_name_resolves_to_nothing() -> None:
    """A name no SME carries resolves to no target."""
    assert DIRECTORY.resolve("nowhere") == ()
    assert DIRECTORY.resolve("  ") == ()


FOUNDATIONS: Final = AgentId("project-01ABC")
FOUNDATION_DOCS: Final = AgentId("project-01DEF")


def _named_directory(*projects: tuple[AgentId, str, str]) -> DelegationDirectory:
    """Build a directory of a root, a team hub and projects under it by id, scope and name."""
    return DelegationDirectory(
        (
            DelegationTarget(
                ROOT, "hub", "Workspace", NodeKind.ROOT, NodeState.ACTIVE, None, "acme"
            ),
            DelegationTarget(TEAM, "omni", "OMNI", NodeKind.TEAM, NodeState.ACTIVE, "hub", "OMNI"),
            *(
                DelegationTarget(
                    agent_id,
                    scope_id,
                    name,
                    NodeKind.PROJECT,
                    NodeState.ACTIVE,
                    "omni",
                    agent_id.removeprefix("project-"),
                )
                for agent_id, scope_id, name in projects
            ),
        )
    )


@pytest.mark.parametrize("name", ["foundations", "Foundations and repo setup", "01abc"])
async def test_a_project_is_reached_by_name_in_one_delegation(name: str) -> None:
    """The root reaches a project under a team hub by its name or key, without the hub."""
    directory = _named_directory((FOUNDATIONS, "omni--01abc", "Foundations and repo setup"))
    delegator = _Delegator()
    await delegate(_over(directory, delegator), ROOT, name, "file a ticket")
    assert [(send[0], send[1]) for send in delegator.sends] == [(ROOT, FOUNDATIONS)]


async def test_an_ambiguous_name_resolves_nothing_and_lists_the_candidates() -> None:
    """A name matching several SMEs is refused with each one's id and name."""
    directory = _named_directory(
        (FOUNDATIONS, "omni--01abc", "Foundations and repo setup"),
        (FOUNDATION_DOCS, "omni--01def", "Foundations docs"),
    )
    assert {found.agent_id for found in directory.resolve("foundations")} == {
        FOUNDATIONS,
        FOUNDATION_DOCS,
    }
    delegator = _Delegator()
    with pytest.raises(DelegationRefusedError, match="'foundations' is ambiguous") as refused:
        await delegate(_over(directory, delegator), ROOT, "foundations", "file a ticket")
    message = str(refused.value)
    assert f"omni--01abc ({FOUNDATIONS}, project: Foundations and repo setup)" in message
    assert f"omni--01def ({FOUNDATION_DOCS}, project: Foundations docs)" in message
    assert delegator.sends == []
    await delegate(_over(directory, delegator), ROOT, "foundations docs", "file a ticket")
    assert [send[1] for send in delegator.sends] == [FOUNDATION_DOCS]


async def test_an_opted_out_target_is_refused() -> None:
    """An opted-out scope's SME takes no requests."""
    with pytest.raises(DelegationRefusedError, match="opted_out and takes no requests"):
        await delegate(_delegation(_Delegator()), ROOT, "legacy", "anything?")


def test_valid_targets_put_a_caller_s_children_first() -> None:
    """The team's own project comes first, the caller itself never."""
    valid = [target.agent_id for target in DIRECTORY.valid_for(TEAM)]
    assert valid[0] == CHAT
    assert TEAM not in valid
    assert set(valid) == {ROOT, MODULES, SHOP, CHAT}


def _registered(agent_id: AgentId, status: SmeStatus) -> Sme:
    """Build a registry entry for one SME in a status."""
    tracker = TrackerScope(TrackerScopeKind.PROJECT, agent_id.removeprefix("project-"))
    return Sme(agent_id, tracker, str(agent_id), status, Autonomy.PROPOSE, Model.OPUS)


def test_the_directory_with_the_registry_lists_only_smes_that_could_take_a_turn() -> None:
    """Unregistered, retired and paused SMEs are left out of the directory."""
    smes = [
        _registered(ROOT, SmeStatus.DORMANT),
        _registered(TEAM, SmeStatus.RUNNING),
        _registered(MODULES, SmeStatus.DORMANT),
        _registered(SHOP, SmeStatus.RETIRED),
        _registered(CHAT, SmeStatus.PAUSED),
    ]
    tree = build_sme_tree(MANIFEST, PROJECTS)
    directory = delegation_directory(tree, MANIFEST, smes)
    assert {target.agent_id for target in directory.targets} == {ROOT, TEAM, MODULES}
    everything = delegation_directory(tree, MANIFEST)
    assert {target.scope_id for target in everything.targets} >= {"shop", "chat", "legacy"}


def _section(prompt: str, start: str) -> str:
    """Cut a prompt from a section's opening text to the next heading."""
    return prompt.split(start, 1)[1].split("\n# ", 1)[0]


COMPLETED_TEXT: Final = "version: 1\nscopes:\n" + "".join(
    [
        _scope("hub", "workspace", "acme"),
        _scope("omni-team", "team", "OMNI"),
        _scope("foundations", "project", "P1"),
        _scope("old-shop", "project", "P2"),
    ]
)


async def test_a_completed_listed_project_under_a_team_is_offered_as_a_consultant() -> None:
    """A team-covered completed project keeps its SME; an uncovered closed one is not offered."""
    tracker = InMemoryTracker(BOT)
    for project_id, name, team in (("P1", "Foundations", "OMNI"), ("P2", "Old shop", "SHOP")):
        tracker.add_project(
            TrackerProject(
                project_id,
                name,
                TrackerScopeState.CLOSED,
                phase=ProjectPhase.COMPLETED,
                team_keys=frozenset({team}),
            )
        )
    store = InMemoryRegistryStore()
    listed = parse_manifest(COMPLETED_TEXT)
    result = await sync_registry(tracker, store, listed)
    foundations = sme_id(TrackerScope(TrackerScopeKind.PROJECT, "P1"))
    assert (await store.get(foundations)).status is SmeStatus.DORMANT
    assert result.orphaned_scopes == ("old-shop",)
    manifest = derive_project_scopes(listed, await tracker.list_projects())
    directory = await TreeDirectory(manifest, tracker, registry=store)()
    found = directory.find("foundations")
    assert found is not None
    assert (found.agent_id, found.state) == (foundations, NodeState.CONSULTANT)
    assert directory.find("old-shop") is None
    prompt = build_sme_prompt(manifest, "hub", delegates=directory)
    tree = _section(prompt, "The SMEs below you")
    line = f"foundations ({foundations}, project: Foundations, autonomy observe), consultant"
    assert line in tree
    assert "old-shop" not in tree
    hubs = _section(prompt, "# Team hubs")
    assert f"- {TEAM}: team OMNI, configured by scope omni-team" in hubs
    assert "old-shop" not in hubs
    delegator = _Delegator()
    await delegate(_over(directory, delegator), TEAM, "foundations", "what shipped?")
    assert [send[1] for send in delegator.sends] == [foundations]
    with pytest.raises(DelegationRefusedError, match="unknown target 'old-shop'"):
        await delegate(_over(directory, _Delegator()), ROOT, "old-shop", "status?")


async def test_a_paused_team_hub_is_not_listed_in_the_workspace_hub_s_prompt() -> None:
    """The team hubs section leaves out a hub the registry says cannot take a turn."""
    tracker = InMemoryTracker(BOT)
    store = InMemoryRegistryStore()
    listed = parse_manifest(COMPLETED_TEXT)
    await sync_registry(tracker, store, listed)
    await store.set_status(TEAM, SmeStatus.PAUSED)
    directory = await TreeDirectory(listed, tracker, registry=store)()
    prompt = build_sme_prompt(listed, "hub", delegates=directory)
    assert "# Team hubs" not in prompt
    assert str(TEAM) not in prompt


def test_root_and_team_hub_prompts_send_work_straight_to_its_owner() -> None:
    """The root and team hubs are told to delegate to the owning SME, not relay via hubs."""
    root = build_sme_prompt(MANIFEST, "hub", delegates=DIRECTORY)
    assert "Name the deepest SME that clearly owns the work" in root
    assert "one level at a time" not in root
    hub = build_sme_prompt(MANIFEST, "omni-team", delegates=DIRECTORY)
    assert "# Routing as a team hub" in hub
    assert "not a required relay" in hub
    assert "# Routing as a team hub" not in build_sme_prompt(MANIFEST, "modules")


LINEAR_TEXT: Final = "version: 1\nscopes:\n" + "".join(
    [
        _scope("hub", "workspace", "webbpulse"),
        _scope("e2e-team", "team", "E2E"),
        _scope("sandbox", "project", "baad74f1-4cf2-41dd-946a-b7192c33b131"),
    ]
)
LINEAR_PROJECTS: Final = (
    TrackerProject("baad74f1-4cf2-41dd-946a-b7192c33b131", "Sandbox", team_keys=frozenset({"E2E"})),
)
STANDUPLESS_TEXT: Final = "version: 1\nscopes:\n" + "".join(
    [
        _scope("hub", "workspace", "webbpulse"),
        _scope("omni-team", "team", "OMNI"),
        _scope("live", "initiative", "INIT1"),
        _scope("sandbox", "project", "P1"),
    ]
)
STANDUPLESS_PROJECTS: Final = (TrackerProject("P1", "Sandbox", team_keys=frozenset({"OMNI"})),)
STANDUPLESS_INITIATIVES: Final = (
    TrackerInitiative("INIT1", "Live", project_ids=frozenset({"P1"}), lead_team_key="OMNI"),
)
LINEAR_DIRECTORY: Final = delegation_directory(
    build_sme_tree(parse_manifest(LINEAR_TEXT), LINEAR_PROJECTS), parse_manifest(LINEAR_TEXT)
)
STANDUPLESS_DIRECTORY: Final = delegation_directory(
    build_sme_tree(parse_manifest(STANDUPLESS_TEXT), STANDUPLESS_PROJECTS, STANDUPLESS_INITIATIVES),
    parse_manifest(STANDUPLESS_TEXT),
)
WORKSPACE: Final = AgentId("workspace-webbpulse")
E2E_HUB: Final = AgentId("team-E2E")
LINEAR_SANDBOX: Final = AgentId("project-baad74f1-4cf2-41dd-946a-b7192c33b131")
OMNI_HUB: Final = AgentId("team-OMNI")
LIVE: Final = AgentId("initiative-INIT1")
STANDUPLESS_SANDBOX: Final = AgentId("project-P1")


def _over(
    directory: DelegationDirectory,
    delegator: _Delegator,
    chain: DelegationChain | None = None,
) -> Delegation:
    """Build a delegation over another tree."""

    async def read() -> DelegationDirectory:
        """Read the tree's directory."""
        return directory

    return Delegation(
        delegator=delegator,
        directory=read,
        chain=chain or DelegationChain(),
        observer=None,
        max_wait=timedelta(minutes=2),
        clock=_Ticker(),
    )


def test_root_may_delegate_to_the_hub_or_its_project_on_a_linear_shaped_tree() -> None:
    """On a Linear-shaped tree the root may name the team hub or the project under it."""
    assert [target.agent_id for target in LINEAR_DIRECTORY.valid_for(WORKSPACE)] == [
        E2E_HUB,
        LINEAR_SANDBOX,
    ]
    assert [target.agent_id for target in LINEAR_DIRECTORY.valid_for(E2E_HUB)] == [
        LINEAR_SANDBOX,
        WORKSPACE,
    ]


async def test_root_naming_a_project_below_a_team_hub_reaches_it_directly() -> None:
    """Naming the project skips the team hub: one delegation reaches the owning SME."""
    delegator = _Delegator()
    delegation = _over(LINEAR_DIRECTORY, delegator)
    await delegate(delegation, WORKSPACE, "sandbox", "add is_even")
    await delegate(delegation, WORKSPACE, str(LINEAR_SANDBOX), "add is_even")
    await delegate(delegation, WORKSPACE, "e2e-team", "who owns is_even?")
    assert [(send[0], send[1]) for send in delegator.sends] == [
        (WORKSPACE, LINEAR_SANDBOX),
        (WORKSPACE, LINEAR_SANDBOX),
        (WORKSPACE, E2E_HUB),
    ]
    assert [send[3] for send in delegator.sends[:2]] == [DelegationChain((WORKSPACE,))] * 2


async def test_a_standupless_shaped_tree_reaches_any_level_directly() -> None:
    """The root and the hub reach the initiative and the project without relays."""
    directory = STANDUPLESS_DIRECTORY
    assert directory.valid_for(WORKSPACE)[0].agent_id == OMNI_HUB
    assert {LIVE, STANDUPLESS_SANDBOX} <= {t.agent_id for t in directory.valid_for(WORKSPACE)}
    assert directory.valid_for(OMNI_HUB)[0].agent_id == LIVE
    assert directory.valid_for(LIVE)[0].agent_id == STANDUPLESS_SANDBOX
    delegator = _Delegator()
    delegation = _over(directory, delegator)
    await delegate(delegation, WORKSPACE, "live", "status?")
    await delegate(delegation, WORKSPACE, "Sandbox", "status?")
    await delegate(delegation, OMNI_HUB, "sandbox", "status?")
    assert [send[1] for send in delegator.sends] == [LIVE, STANDUPLESS_SANDBOX, STANDUPLESS_SANDBOX]


def test_an_sme_below_an_opted_out_one_is_reached_past_it() -> None:
    """When no SME between the caller and a target takes work, the target is reachable."""
    text = "version: 1\nscopes:\n" + "".join(
        [
            _scope("hub", "workspace", "webbpulse"),
            _scope("e2e-team", "team", "E2E", "    enabled: false\n"),
            _scope("sandbox", "project", "baad74f1-4cf2-41dd-946a-b7192c33b131"),
        ]
    )
    manifest = parse_manifest(text)
    directory = delegation_directory(build_sme_tree(manifest, LINEAR_PROJECTS), manifest)
    assert [target.agent_id for target in directory.valid_for(WORKSPACE)] == [LINEAR_SANDBOX]


LOOSE_TEXT: Final = "version: 1\nscopes:\n" + "".join(
    [
        _scope("hub", "workspace", "webbpulse"),
        _scope("omni-team", "team", "OMNI"),
        _scope("platform", "initiative", "INIT1"),
        _scope("agents", "initiative", "INIT2"),
        _scope("deep", "project", "P1"),
        _scope("loose", "project", "P2"),
        _scope("orphan", "project", "P3"),
    ]
)
LOOSE_PROJECTS: Final = (
    TrackerProject("P1", "Deep"),
    TrackerProject("P2", "Loose", team_keys=frozenset({"OMNI"})),
    TrackerProject("P3", "Orphan"),
)
LOOSE_INITIATIVES: Final = (
    TrackerInitiative("INIT1", "Platform", lead_team_key="OMNI"),
    TrackerInitiative("INIT2", "Agents", project_ids=frozenset({"P1"}), parent_id="INIT1"),
)
PLATFORM: Final = AgentId("initiative-INIT1")
AGENTS: Final = AgentId("initiative-INIT2")
DEEP: Final = AgentId("project-P1")
LOOSE: Final = AgentId("project-P2")
ORPHAN: Final = AgentId("project-P3")


def _loose_directory() -> DelegationDirectory:
    """Build the directory of a loosely organised tree."""
    manifest = parse_manifest(LOOSE_TEXT)
    projects = with_issue_teams(LOOSE_PROJECTS, {"P3": {"OMNI"}})
    tree = build_sme_tree(manifest, projects, LOOSE_INITIATIVES)
    return delegation_directory(tree, manifest)


def _first(directory: DelegationDirectory, caller: AgentId) -> AgentId:
    """Name the first target a caller may delegate to."""
    return directory.valid_for(caller)[0].agent_id


async def test_a_sub_initiative_project_is_reached_directly() -> None:
    """Each SME lists its child first, and the root names the deep project straight away."""
    directory = _loose_directory()
    assert _first(directory, WORKSPACE) == OMNI_HUB
    assert _first(directory, OMNI_HUB) == PLATFORM
    assert _first(directory, PLATFORM) == AGENTS
    assert _first(directory, AGENTS) == DEEP
    delegator = _Delegator()
    await delegate(_over(directory, delegator), WORKSPACE, "deep", "status?")
    assert [(send[1], send[3].depth) for send in delegator.sends] == [(DEEP, 1)]
    deepest = _over(directory, delegator, DelegationChain((WORKSPACE, OMNI_HUB, PLATFORM)))
    await delegate(deepest, AGENTS, "deep", "status?")
    assert delegator.sends[-1][3].depth == MAX_DELEGATION_DEPTH


async def test_a_project_without_an_initiative_is_reached_without_its_team_hub() -> None:
    """A project no initiative holds sits under its team hub, and the root may still name it."""
    directory = _loose_directory()
    assert LOOSE in {target.agent_id for target in directory.valid_for(OMNI_HUB)}
    delegator = _Delegator()
    await delegate(_over(directory, delegator), WORKSPACE, "loose", "status?")
    assert [send[1] for send in delegator.sends] == [LOOSE]


async def test_a_project_whose_team_comes_only_from_its_issues_sits_under_the_hub() -> None:
    """A project the tracker gives no team takes its team from its open issues."""
    tracker = InMemoryTracker(BOT)
    for project in LOOSE_PROJECTS:
        tracker.add_project(project)
    for initiative in LOOSE_INITIATIVES:
        tracker.add_initiative(initiative)
    todo = Status("Todo", StatusCategory.UNSTARTED)
    tracker.add_issue(Issue(IssueKey("OMNI-7"), "Orphaned", todo, project_id="P3"))
    reader = TreeDirectory(parse_manifest(LOOSE_TEXT), tracker)
    directory = await reader()
    orphan = directory.find("orphan")
    assert orphan is not None
    assert orphan.parent_id == "omni-team"
    assert _first(directory, WORKSPACE) == OMNI_HUB
    assert ORPHAN in {target.agent_id for target in directory.valid_for(OMNI_HUB)}
    delegator = _Delegator()
    await delegate(_over(directory, delegator), WORKSPACE, "Orphan", "status?")
    assert [send[1] for send in delegator.sends] == [ORPHAN]


async def test_a_cycle_is_refused() -> None:
    """A target already waiting upstream in the chain is refused as a loop."""
    delegator = _Delegator()
    chain = DelegationChain((ROOT,))
    with pytest.raises(DelegationRefusedError, match="would loop"):
        await delegate(_delegation(delegator, chain=chain), TEAM, "hub", "what next?")
    assert delegator.sends == []


async def test_the_depth_limit_is_enforced() -> None:
    """A chain already at the limit cannot delegate further; one below it still can."""
    full = DelegationChain(tuple(AgentId(f"project-X{n}") for n in range(MAX_DELEGATION_DEPTH)))
    with pytest.raises(DelegationRefusedError, match="at most"):
        await delegate(_delegation(_Delegator(), chain=full), CHAT, "modules", "deeper?")
    below = DelegationChain(full.waiting[:-1])
    delegator = _Delegator()
    await delegate(_delegation(delegator, chain=below), CHAT, "modules", "deeper?")
    assert delegator.sends[0][3] == below.extend(CHAT)
    assert delegator.sends[0][3].depth == MAX_DELEGATION_DEPTH


async def test_a_refused_send_streams_a_refused_outcome() -> None:
    """When the target cannot take a turn, the events show the refusal."""
    observer = _Observer()
    delegator = _Delegator(refusal="project-P1 is paused")
    with pytest.raises(DelegationRefusedError, match="paused"):
        await delegate(_delegation(delegator, observer), ROOT, "modules", "status?")
    kinds = [kind for kind, _ in observer.bodies]
    assert kinds == [TurnEventKind.DELEGATION_STARTED, TurnEventKind.DELEGATION_COMPLETED]
    assert observer.bodies[1][1]["outcome"] == DelegationOutcome.REFUSED


async def test_no_answer_within_the_wait_leaves_the_delegation_open() -> None:
    """A target that does not answer within the wait leaves the caller with the handle."""
    observer = _Observer()
    delegator = _Delegator(answers={MODULES: None})
    delegation = _delegation(delegator, observer)
    result = await delegate(delegation, ROOT, "modules", "status?", wait=timedelta(seconds=5))
    assert result.answer is None
    assert result.handle.delegation_id == "ask-1"
    assert observer.bodies[-1][1]["outcome"] == DelegationOutcome.SENT


async def test_a_failed_turn_fails_the_delegation() -> None:
    """A target whose turn ended without completing fails the delegation."""
    observer = _Observer()
    delegator = _Delegator(answers={MODULES: DelegationAnswer(ok=False, text="capped")})
    delegation = _delegation(delegator, observer)
    with pytest.raises(DelegationFailedError, match="capped"):
        await delegate(delegation, ROOT, "modules", "status?", wait=timedelta(seconds=5))
    assert observer.bodies[-1][1]["outcome"] == DelegationOutcome.FAILED


def _toolset(
    delegation: Delegation | None,
    agent_id: AgentId = ROOT,
    tracker: InMemoryTracker | None = None,
) -> SmeToolset:
    """Build an observe-only toolset for an SME of the test tree."""
    context = ToolContext(
        agent_id=agent_id,
        autonomy=Autonomy.OBSERVE,
        tracker=InMemoryTracker(BOT) if tracker is None else tracker,
        manifest=MANIFEST,
        delegation=delegation,
    )
    return SmeToolset(context, InMemoryAuditSink())


async def _call(
    toolset: SmeToolset, name: str = DELEGATE_TOOL, **arguments: object
) -> tuple[str, bool]:
    """Call a delegation tool the way the SDK does."""
    (tool,) = [tool for tool in toolset.tools if tool.name == name]
    result: dict[str, Any] = await tool.handler(dict(arguments))
    (content,) = result["content"]
    return content["text"], bool(result.get("is_error", False))


def test_the_tools_are_offered_only_with_a_delegation() -> None:
    """A turn with nothing to delegate through has neither the delegate nor the ask tool."""
    tools = {DELEGATE_TOOL, ASK_SME_TOOL}
    assert not tools & {tool.name for tool in _toolset(None).tools}
    with_delegation = _toolset(_delegation(_Delegator()))
    assert tools <= {tool.name for tool in with_delegation.tools}


async def test_the_tool_returns_the_handle_without_waiting() -> None:
    """The delegate tool returns at once with the delegation's handle, even at observe."""
    delegator = _Delegator(answers={CHAT: DelegationAnswer(ok=True, text="chat is green")})
    toolset = _toolset(_delegation(delegator), TEAM)
    text, error = await _call(toolset, target="chat", request="health?")
    assert not error
    assert "ask-1" in text
    assert "delegation_replied" in text
    assert delegator.waited == []


async def test_the_tool_returns_an_answer_that_arrives_within_its_wait() -> None:
    """Asked to wait, the delegate tool's result is the target's answer."""
    delegator = _Delegator(answers={CHAT: DelegationAnswer(ok=True, text="chat is green")})
    toolset = _toolset(_delegation(delegator), TEAM)
    text, error = await _call(toolset, target="chat", request="health?", wait_seconds=5)
    assert not error
    assert text.startswith("chat is green\n\n")
    assert "runs at autonomy observe" in text
    assert delegator.waited == [(CHAT, "ask-1", timedelta(seconds=5))]


async def test_the_delegate_tool_names_an_issue_the_caller_can_read() -> None:
    """The delegate tool sends the issue it names, and no issue when it names none."""
    tracker = InMemoryTracker(BOT)
    tracker.add_issue(Issue(IssueKey("OMNI-7"), "Chat", TODO, project_id="P12"))
    delegator = _Delegator()
    toolset = _toolset(_delegation(delegator), TEAM, tracker)
    _, error = await _call(toolset, target="chat", request="fix it", issue="OMNI-7")
    assert not error
    _, error = await _call(toolset, target="chat", request="look")
    assert not error
    assert delegator.issues == [IssueKey("OMNI-7"), None]


async def test_the_delegate_tool_refuses_an_issue_the_caller_cannot_read() -> None:
    """A delegation naming an issue outside the caller's scope is never sent."""
    tracker = InMemoryTracker(BOT)
    tracker.add_issue(Issue(IssueKey("SHOP-1"), "Cart", TODO, project_id="P2"))
    delegator = _Delegator()
    toolset = _toolset(_delegation(delegator), TEAM, tracker)
    text, error = await _call(toolset, target="chat", request="fix it", issue="SHOP-1")
    assert error
    assert "outside this SME's tracker scope" in text
    assert delegator.sends == []


async def test_the_ask_tool_sends_a_question() -> None:
    """The ask tool sends a question by name and returns its handle."""
    delegator = _Delegator()
    toolset = _toolset(_delegation(delegator), TEAM)
    text, error = await _call(toolset, ASK_SME_TOOL, target="Shop", question="who owns it?")
    assert not error
    assert "question ask-1" in text
    assert delegator.sends[0][1:3] == (SHOP, f"{QUESTION_PREFIX}who owns it?")
    assert delegator.kinds == [DelegationKind.ASK]


async def test_the_tool_denies_a_refused_target_with_the_reason() -> None:
    """A guardrail refusal comes back as a denied tool error the model can act on."""
    text, error = await _call(_toolset(_delegation(_Delegator())), target="hub", request="hi")
    assert error
    assert text.startswith("denied: ")
    assert "is this SME" in text


ID_FORMS: Final = [
    ("omni", TEAM),
    ("team-OMNI", TEAM),
    ("TEAM-omni", TEAM),
    ("OMNI", TEAM),
    ("omni--01abc", FOUNDATIONS),
    ("project-01ABC", FOUNDATIONS),
    ("PROJECT-01abc", FOUNDATIONS),
    ("01ABC", FOUNDATIONS),
    ("01abc", FOUNDATIONS),
]
ASKED: Final = {DELEGATE_TOOL: "request", ASK_SME_TOOL: "question"}


def _ids_directory() -> DelegationDirectory:
    """Build a directory of a root, a team hub and two projects under it."""
    return _named_directory(
        (FOUNDATIONS, "omni--01abc", "Foundations and repo setup"),
        (FOUNDATION_DOCS, "omni--01def", "Foundations docs"),
    )


@pytest.mark.parametrize("tool", list(ASKED))
@pytest.mark.parametrize(("name", "agent_id"), ID_FORMS)
async def test_the_tools_name_a_target_by_any_of_its_ids(
    tool: str, name: str, agent_id: AgentId
) -> None:
    """Delegate and ask reach the team hub or a sibling by scope id, agent ID, key or id."""
    delegator = _Delegator()
    toolset = _toolset(_over(_ids_directory(), delegator), FOUNDATION_DOCS)
    text, error = await _call(toolset, tool, target=name, **{ASKED[tool]: "status?"})
    assert not error, text
    assert [(send[0], send[1]) for send in delegator.sends] == [(FOUNDATION_DOCS, agent_id)]


@pytest.mark.parametrize("tool", list(ASKED))
async def test_an_upstream_hub_stays_refused_under_any_of_its_ids(tool: str) -> None:
    """Naming an upstream SME by another id still refuses it as a loop."""
    delegator = _Delegator()
    delegation = _over(_ids_directory(), delegator, DelegationChain((TEAM,)))
    for name in ("omni", "team-OMNI", "OMNI"):
        text, error = await _call(
            _toolset(delegation, FOUNDATION_DOCS), tool, target=name, **{ASKED[tool]: "x"}
        )
        assert error
        assert "would loop" in text
    assert delegator.sends == []


@pytest.mark.parametrize("tool", list(ASKED))
async def test_an_unresolvable_target_is_refused_with_the_valid_ids(tool: str) -> None:
    """A name that gives no SME is refused, listing the ids of the SMEs the caller may ask."""
    delegator = _Delegator()
    toolset = _toolset(_over(_ids_directory(), delegator), FOUNDATION_DOCS)
    text, error = await _call(toolset, tool, target="nowhere", **{ASKED[tool]: "x"})
    assert error
    assert "unknown target 'nowhere'" in text
    for line in (f"- hub ({ROOT}", f"- omni ({TEAM}", f"- omni--01abc ({FOUNDATIONS}"):
        assert line in text
    assert f"({FOUNDATION_DOCS}" not in text
    assert delegator.sends == []


def test_an_id_of_an_opted_out_node_gives_its_sme_s_working_node() -> None:
    """A scope id whose node is opted out reaches the node where the same SME takes work."""
    directory = DelegationDirectory(
        (
            DelegationTarget(
                ROOT, "hub", "Workspace", NodeKind.ROOT, NodeState.ACTIVE, None, "acme"
            ),
            DelegationTarget(
                FOUNDATIONS, "foundations", "F", NodeKind.PROJECT, NodeState.OPTED_OUT, "hub"
            ),
            DelegationTarget(
                FOUNDATIONS, "omni--01abc", "F", NodeKind.PROJECT, NodeState.ACTIVE, "hub"
            ),
        )
    )
    for name in ("foundations", "Foundations", str(FOUNDATIONS)):
        (found,) = directory.resolve(name)
        assert (found.scope_id, found.state) == ("omni--01abc", NodeState.ACTIVE)


def test_an_id_rank_puts_an_exact_id_before_a_folded_one() -> None:
    """An id as given beats the same letters in another case, which beat a name."""
    directory = DelegationDirectory(
        (
            DelegationTarget(TEAM, "omni", "OMNI", NodeKind.TEAM, NodeState.ACTIVE, None, "OMNI"),
            DelegationTarget(MODULES, "Omni", "Modules", NodeKind.PROJECT, NodeState.ACTIVE, None),
            DelegationTarget(SHOP, "shop", "omni", NodeKind.PROJECT, NodeState.ACTIVE, None),
        )
    )
    assert [found.agent_id for found in directory.resolve("omni")] == [TEAM]
    assert [found.agent_id for found in directory.resolve("Omni")] == [MODULES]
    assert [found.agent_id for found in directory.resolve("OMNI")] == [TEAM, MODULES]


SCOPES_TEXT: Final = "version: 1\nscopes:\n" + "".join(
    [
        _scope("omni", "team", "OMNI"),
        _scope("foundations", "project", "01ABC", "    enabled: false\n"),
        _scope("foundations-next", "project", "01ABC"),
    ]
)
SOLO_TEXT: Final = "version: 1\nscopes:\n" + _scope("omni", "team", "OMNI")


@pytest.mark.parametrize(
    ("name", "scope_id"),
    [
        ("omni", "omni"),
        ("team-OMNI", "omni"),
        ("Team-Omni", "omni"),
        ("omni ", "omni"),
        ("foundations", "foundations"),
        ("project-01ABC", "foundations-next"),
        ("01abc", "foundations-next"),
    ],
)
def test_a_manifest_scope_resolves_by_any_of_its_ids(name: str, scope_id: str) -> None:
    """A scope id is taken as given; another id gives the first enabled scope of its SME."""
    found = resolve_scope(parse_manifest(SCOPES_TEXT), name)
    assert found is not None
    assert found.id == scope_id


@pytest.mark.parametrize("name", ["nowhere", "", "  ", "Foundations and repo setup"])
def test_a_name_that_gives_no_ids_resolves_no_scope(name: str) -> None:
    """Only an id resolves a manifest scope; a name or nothing gives none."""
    assert resolve_scope(parse_manifest(SCOPES_TEXT), name) is None


def test_an_unknown_sme_lists_every_other_sme_s_ids() -> None:
    """The refusal lists each other scope's id and agent ID, capped, never the caller's."""
    message = unknown_sme("nowhere", parse_manifest(SCOPES_TEXT), TEAM)
    assert message.startswith("'nowhere' is not an SME")
    assert "- foundations (project-01ABC)\n- foundations-next (project-01ABC)" in message
    assert "- omni (" not in message
    many = "version: 1\nscopes:\n" + "".join(
        _scope(f"p{index}", "project", f"P{index}") for index in range(MAX_LISTED_TARGETS + 2)
    )
    capped = unknown_sme("nowhere", parse_manifest(many), TEAM).splitlines()
    assert capped[-1] == "- and 2 more"
    assert len([line for line in capped if line.startswith("- p")]) == MAX_LISTED_TARGETS
    alone = unknown_sme("nowhere", parse_manifest(SOLO_TEXT), TEAM)
    assert alone.endswith("- none: there are no other SMEs")


async def test_waiting_turns_count_and_signal_changes() -> None:
    """Entering and leaving changes the count and wakes whoever waits on a change."""
    waiting = WaitingTurns()
    generation = waiting.generation
    watcher = asyncio.create_task(waiting.changed(generation))
    await asyncio.sleep(0)
    assert not watcher.done()
    waiting.enter()
    await asyncio.wait_for(watcher, 1)
    assert waiting.count == 1
    waiting.leave()
    waiting.leave()
    assert waiting.count == 0
    await asyncio.wait_for(waiting.changed(generation), 1)


def test_a_delegated_ask_renders_the_delegation_heading_not_the_operator_s() -> None:
    """A wake from another SME says it was delegated; an operator's ask keeps its heading."""
    delegated = ask_event(MODULES, NOW, "status?", delegator_actor(ROOT))
    wake = Wake(agent_id=MODULES, events=(delegated,))
    assert delegating_sme(delegated) == ROOT
    assert is_delegated(wake)
    assert not is_operator_asked(wake)
    rendered = render_wake(wake)
    assert DELEGATION_HEADING in rendered
    assert ASK_HEADING not in rendered
    operator = Wake(agent_id=MODULES, events=(ask_event(MODULES, NOW, "hi"),))
    assert ASK_HEADING in render_wake(operator)
    assert DELEGATION_HEADING not in render_wake(operator)


class _Answering:
    """A runtime whose every turn completes with one final message."""

    def __init__(self, summary: str) -> None:
        """Create the runtime.

        Args:
            summary: The final message.
        """
        self.summary = summary

    async def preflight(self) -> RuntimeStatus:
        """Refuse a preflight, which these tests never run.

        Raises:
            NotImplementedError: Always.
        """
        raise NotImplementedError

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Complete the turn.

        Args:
            wake: The wake.
            session: The session to resume.

        Returns:
            A completed result with the final message.
        """
        return TurnResult(
            agent_id=wake.agent_id,
            outcome=TurnOutcome.COMPLETED,
            session=session,
            cost_micro_usd=0,
            summary=self.summary,
        )


async def _register(
    store: SqliteRegistryStore,
    status: SmeStatus = SmeStatus.DORMANT,
    agent_id: AgentId = MODULES,
) -> None:
    """Register an SME of the test tree."""
    sme = Sme(
        agent_id=agent_id,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "P1"),
        name=str(agent_id),
        status=status,
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        scope_ids=("modules",),
    )
    await store.apply([SmeChange(kind=ChangeKind.CREATED, after=sme)])


async def _claim_all(queue: SqliteLockQueue) -> dict[AgentId, Wake]:
    """Claim and complete every wake now claimable, by the SME it wakes."""
    wakes: dict[AgentId, Wake] = {}
    while (lease := await queue.claim("worker", timedelta(minutes=1))) is not None:
        wakes[lease.wake.agent_id] = lease.wake
        await queue.complete(lease)
    return wakes


async def _ended(wake: Wake, summary: str) -> TurnResult:
    """End a turn on a wake with a final message."""
    return await _Answering(summary).run_turn(wake, None)


async def test_local_delegation_hands_a_waiting_caller_the_reply(tmp_path: Path) -> None:
    """A caller waiting within its turn gets the reply, and no reply wake is queued."""
    registry = SqliteRegistryStore(tmp_path)
    queue = SqliteLockQueue(tmp_path)
    stream = SqliteTurnStream(tmp_path)
    audit = SqliteAuditSink(tmp_path)
    delegations = SqliteDelegationStore(tmp_path)
    waiting = WaitingTurns()
    try:
        await _register(registry)
        delegator = LocalDelegator(
            registry=registry,
            queue=queue,
            stream=stream,
            audit=audit,
            store=delegations,
            waiting=waiting,
        )
        chain = DelegationChain((ROOT,))
        ask_id = await delegator.send(ROOT, MODULES, "when?", chain, DelegationKind.DELEGATE)
        wake = (await _claim_all(queue))[MODULES]
        assert [event.event_id for event in wake.events] == [ask_id]
        assert await delegator.chain_for(wake) == chain
        assert DELEGATION_HEADING in render_wake(wake)
        waiter = asyncio.create_task(delegator.answer(MODULES, ask_id, timedelta(seconds=5)))
        await asyncio.sleep(FAST.total_seconds())
        assert waiting.count == 1
        assert await delegator.settle(wake, await _ended(wake, "v2 ships Friday")) == ()
        answer = await asyncio.wait_for(waiter, 5)
        assert answer is not None
        assert answer.ok
        assert "v2 ships Friday" in answer.text
        assert waiting.count == 0
        assert await _claim_all(queue) == {}
        entry = await delegations.get(ask_id)
        assert entry is not None
        assert entry.status is DelegationStatus.ANSWERED
    finally:
        registry.close()
        queue.close()
        stream.close()
        audit.close()
        delegations.close()


async def test_local_delegation_opens_its_issue_until_answered(tmp_path: Path) -> None:
    """The ask carries the issue it names to its target, and only until it is answered."""
    registry = SqliteRegistryStore(tmp_path)
    queue = SqliteLockQueue(tmp_path)
    stream = SqliteTurnStream(tmp_path)
    audit = SqliteAuditSink(tmp_path)
    delegations = SqliteDelegationStore(tmp_path)
    issue = IssueKey("OMNI-7")
    try:
        await _register(registry)
        delegator = LocalDelegator(
            registry=registry,
            queue=queue,
            stream=stream,
            audit=audit,
            store=delegations,
            waiting=WaitingTurns(),
        )
        chain = DelegationChain((ROOT,))
        ask_id = await delegator.send(
            ROOT, MODULES, "fix it", chain, DelegationKind.DELEGATE, issue=issue
        )
        wake = (await _claim_all(queue))[MODULES]
        (event,) = wake.events
        assert event.issue == issue
        assert delegated_issues(wake) == {issue}
        await delegator.settle(wake, await _ended(wake, "fixed"))
        entry = await delegations.get(ask_id)
        assert entry is not None
        assert entry.status is DelegationStatus.ANSWERED
        later = await _claim_all(queue)
        assert all(delegated_issues(queued) == frozenset() for queued in later.values())
    finally:
        registry.close()
        queue.close()
        stream.close()
        audit.close()
        delegations.close()


async def test_a_reply_nobody_waits_for_comes_back_as_a_wake(tmp_path: Path) -> None:
    """With no caller waiting, the reply is queued to the caller as a reply wake, once."""
    registry = SqliteRegistryStore(tmp_path)
    queue = SqliteLockQueue(tmp_path)
    stream = SqliteTurnStream(tmp_path)
    delegations = SqliteDelegationStore(tmp_path)
    try:
        await _register(registry)
        delegator = LocalDelegator(
            registry=registry,
            queue=queue,
            stream=stream,
            audit=InMemoryAuditSink(),
            store=delegations,
        )
        chain = DelegationChain((ROOT,))
        ask_id = await delegator.send(ROOT, MODULES, "who owns it?", chain, DelegationKind.ASK)
        wake = (await _claim_all(queue))[MODULES]
        result = await _ended(wake, "the modules team")
        (settled,) = await delegator.settle(wake, result)
        assert settled.entry.delegation_id == ask_id
        assert settled.entry.status is DelegationStatus.ANSWERED
        assert not settled.further
        reply = (await _claim_all(queue))[ROOT]
        assert is_delegation_reply(reply)
        (event,) = reply.events
        assert event.event_id == settled.event_id
        assert event.reason is WakeReason.DELEGATION_REPLIED
        assert event.source == DELEGATION_SOURCE
        assert f"replied to question {ask_id}" in event.subject
        assert "the modules team" in event.subject
        assert DELEGATION_REPLY_HEADING in render_wake(reply)
        assert await delegator.settle(wake, result) == ()
        assert await _claim_all(queue) == {}
    finally:
        registry.close()
        queue.close()
        stream.close()
        delegations.close()


async def test_a_passed_on_request_s_outcome_reaches_the_original_caller(tmp_path: Path) -> None:
    """An SME that passes a request on relays what came of it upstream as a further reply."""
    registry = SqliteRegistryStore(tmp_path)
    queue = SqliteLockQueue(tmp_path)
    stream = SqliteTurnStream(tmp_path)
    delegations = SqliteDelegationStore(tmp_path)
    try:
        await _register(registry)
        await _register(registry, agent_id=TEAM)
        delegator = LocalDelegator(
            registry=registry,
            queue=queue,
            stream=stream,
            audit=InMemoryAuditSink(),
            store=delegations,
        )
        first = await delegator.send(
            ROOT, TEAM, "ship v2", DelegationChain((ROOT,)), DelegationKind.DELEGATE
        )
        team_wake = (await _claim_all(queue))[TEAM]
        team_turn = await LocalDelegations(delegator, _directory)(team_wake)
        assert team_turn.chain == DelegationChain((ROOT,))
        sent = await delegate(team_turn, TEAM, "modules", "ship v2")
        second = sent.handle.delegation_id
        stored = await delegations.get(second)
        assert stored is not None
        assert stored.parents == (first,)
        assert stored.cause == (first,)
        await delegator.settle(team_wake, await _ended(team_wake, "asked modules"))
        woken = await _claim_all(queue)
        assert set(woken) == {ROOT, MODULES}
        modules_wake = woken[MODULES]
        await delegator.settle(modules_wake, await _ended(modules_wake, "v2 shipped"))
        reply = (await _claim_all(queue))[TEAM]
        assert await delegator.chain_for(reply) == DelegationChain((ROOT,))
        assert await delegator.parents_for(reply) == (first,)
        (passed,) = await delegator.settle(reply, await _ended(reply, "modules shipped v2"))
        assert passed.further
        assert passed.entry.delegation_id == first
        further = (await _claim_all(queue))[ROOT]
        (event,) = further.events
        assert event.event_id == passed.event_id
        assert f"sent more on delegation {first}" in event.subject
        assert "modules shipped v2" in event.subject
    finally:
        registry.close()
        queue.close()
        stream.close()
        delegations.close()


async def test_work_started_for_a_delegation_reports_back_to_its_caller(tmp_path: Path) -> None:
    """A turn woken by work a delegation started passes its reply on to that caller."""
    registry = SqliteRegistryStore(tmp_path)
    queue = SqliteLockQueue(tmp_path)
    stream = SqliteTurnStream(tmp_path)
    delegations = SqliteDelegationStore(tmp_path)
    try:
        await _register(registry, agent_id=TEAM)
        delegator = LocalDelegator(
            registry=registry,
            queue=queue,
            stream=stream,
            audit=InMemoryAuditSink(),
            store=delegations,
        )
        first = await delegator.send(
            ROOT, TEAM, "ship v2", DelegationChain((ROOT,)), DelegationKind.DELEGATE
        )
        team_wake = (await _claim_all(queue))[TEAM]
        await delegator.settle(team_wake, await _ended(team_wake, "a subagent is on it"))
        assert set(await _claim_all(queue)) == {ROOT}
        finished = Wake(agent_id=TEAM, events=(ask_event(TEAM, NOW, "subagent finished"),))
        result = await _ended(finished, "v2 is merged")
        assert await delegator.settle(finished, result) == ()
        (passed,) = await delegator.settle(finished, result, (first,))
        assert passed.further
        assert passed.entry.delegation_id == first
        (event,) = (await _claim_all(queue))[ROOT].events
        assert "v2 is merged" in event.subject
    finally:
        registry.close()
        queue.close()
        stream.close()
        delegations.close()


def _ticking() -> Callable[[], datetime]:
    """Return a clock that advances a millisecond on every read."""
    ticks = itertools.count()
    return lambda: NOW + timedelta(milliseconds=next(ticks))


async def _claim_events(queue: SqliteLockQueue) -> dict[AgentId, list[Event]]:
    """Claim and complete every wake now claimable, gathering each SME's events in order."""
    events: dict[AgentId, list[Event]] = {}
    while (lease := await queue.claim("worker", timedelta(minutes=1))) is not None:
        events.setdefault(lease.wake.agent_id, []).extend(lease.wake.events)
        await queue.complete(lease)
    return events


def _by_heading(events: Sequence[Event]) -> dict[str, str]:
    """Key reply events' subjects by what precedes the reply text."""
    return {event.subject.split(": ", 1)[0]: event.subject for event in events}


async def _two_delegations_to_team(
    delegator: LocalDelegator, queue: SqliteLockQueue
) -> tuple[str, str, Wake]:
    """Send two delegations from the root to the team and take them in one team turn."""
    chain = DelegationChain((ROOT,))
    first = await delegator.send(ROOT, TEAM, "ship v2", chain, DelegationKind.DELEGATE)
    second = await delegator.send(ROOT, TEAM, "fix the docs", chain, DelegationKind.DELEGATE)
    team_wake = Wake(agent_id=TEAM, events=tuple((await _claim_events(queue))[TEAM]))
    assert [event.event_id for event in team_wake.events] == [first, second]
    return first, second, team_wake


async def test_a_downstream_reply_reaches_only_the_delegation_it_was_sent_for(
    tmp_path: Path,
) -> None:
    """Of two open delegations from one caller, a downstream reply reaches only its own."""
    registry = SqliteRegistryStore(tmp_path)
    queue = SqliteLockQueue(tmp_path)
    stream = SqliteTurnStream(tmp_path)
    delegations = SqliteDelegationStore(tmp_path)
    try:
        await _register(registry)
        await _register(registry, agent_id=TEAM)
        delegator = LocalDelegator(
            registry=registry,
            queue=queue,
            stream=stream,
            audit=InMemoryAuditSink(),
            store=delegations,
            clock=_ticking(),
        )
        first, second, team_wake = await _two_delegations_to_team(delegator, queue)
        team_turn = await LocalDelegations(delegator, _directory)(team_wake)
        with pytest.raises(DelegationRefusedError, match="for_asks"):
            await delegate(team_turn, TEAM, "modules", "ship v2")
        assert await _claim_events(queue) == {}
        sent = await delegate(team_turn, TEAM, "modules", "ship v2", serves=(first,))
        stored = await delegations.get(sent.handle.delegation_id)
        assert stored is not None
        assert stored.parents == (first,)
        await delegator.settle(team_wake, await _ended(team_wake, "on both"))
        woken = await _claim_events(queue)
        assert len(woken[ROOT]) == 2
        modules_wake = Wake(agent_id=MODULES, events=tuple(woken[MODULES]))
        await delegator.settle(modules_wake, await _ended(modules_wake, "v2 shipped"))
        reply = Wake(agent_id=TEAM, events=tuple((await _claim_events(queue))[TEAM]))
        assert await delegator.parents_for(reply) == (first,)
        (passed,) = await delegator.settle(reply, await _ended(reply, "modules shipped v2"))
        assert passed.further
        assert passed.entry.delegation_id == first
        (event,) = (await _claim_events(queue))[ROOT]
        assert f"sent more on delegation {first}" in event.subject
        assert second not in event.subject
    finally:
        registry.close()
        queue.close()
        stream.close()
        delegations.close()


async def test_a_reply_for_several_delegations_gives_each_its_own_part(tmp_path: Path) -> None:
    """A turn serving two delegations answers, and later passes on, each its own block."""
    registry = SqliteRegistryStore(tmp_path)
    queue = SqliteLockQueue(tmp_path)
    stream = SqliteTurnStream(tmp_path)
    delegations = SqliteDelegationStore(tmp_path)
    try:
        await _register(registry)
        await _register(registry, agent_id=TEAM)
        delegator = LocalDelegator(
            registry=registry,
            queue=queue,
            stream=stream,
            audit=InMemoryAuditSink(),
            store=delegations,
            clock=_ticking(),
        )
        first, second, team_wake = await _two_delegations_to_team(delegator, queue)
        team_turn = await LocalDelegations(delegator, _directory)(team_wake)
        await delegate(team_turn, TEAM, "modules", "ship v2, fix docs", serves=(first, second))
        blocks = (
            f'<reply ask="{first}">v2 is underway</reply><reply ask="{second}">docs too</reply>'
        )
        await delegator.settle(team_wake, await _ended(team_wake, blocks))
        woken = await _claim_events(queue)
        replies = _by_heading(woken[ROOT])
        own = replies[f"{TEAM} replied to delegation {first}"]
        assert "v2 is underway" in own
        assert "docs too" not in own
        modules_wake = Wake(agent_id=MODULES, events=tuple(woken[MODULES]))
        await delegator.settle(modules_wake, await _ended(modules_wake, "both done"))
        reply = Wake(agent_id=TEAM, events=tuple((await _claim_events(queue))[TEAM]))
        relayed = f'<reply ask="{first}">v2 shipped</reply><reply ask="{second}">docs fixed</reply>'
        passed = await delegator.settle(reply, await _ended(reply, relayed))
        assert [queued.entry.delegation_id for queued in passed] == [first, second]
        further = _by_heading((await _claim_events(queue))[ROOT])
        on_first = further[f"{TEAM} sent more on delegation {first}"]
        on_second = further[f"{TEAM} sent more on delegation {second}"]
        assert "v2 shipped" in on_first
        assert "docs fixed" not in on_first
        assert "docs fixed" in on_second
        assert "v2 shipped" not in on_second
        assert "together with 1 other request" in on_second
    finally:
        registry.close()
        queue.close()
        stream.close()
        delegations.close()


async def test_a_downstream_reply_traced_to_no_delegation_passes_nothing_on(
    tmp_path: Path,
) -> None:
    """A delegation sent only for an operator's ask relays nothing to an SME's delegation."""
    registry = SqliteRegistryStore(tmp_path)
    queue = SqliteLockQueue(tmp_path)
    stream = SqliteTurnStream(tmp_path)
    delegations = SqliteDelegationStore(tmp_path)
    try:
        await _register(registry)
        await _register(registry, agent_id=TEAM)
        delegator = LocalDelegator(
            registry=registry,
            queue=queue,
            stream=stream,
            audit=InMemoryAuditSink(),
            store=delegations,
            clock=_ticking(),
        )
        chain = DelegationChain((ROOT,))
        first = await delegator.send(ROOT, TEAM, "ship v2", chain, DelegationKind.DELEGATE)
        (asked,) = (await _claim_events(queue))[TEAM]
        operator = ask_event(TEAM, NOW + timedelta(seconds=1), "is CI green?")
        team_wake = Wake(agent_id=TEAM, events=(asked, operator))
        team_turn = await LocalDelegations(delegator, _directory)(team_wake)
        sent = await delegate(team_turn, TEAM, "modules", "CI?", serves=(operator.event_id,))
        stored = await delegations.get(sent.handle.delegation_id)
        assert stored is not None
        assert stored.parents == ()
        await delegator.settle(team_wake, await _ended(team_wake, "checking"))
        woken = await _claim_events(queue)
        (answered,) = woken[ROOT]
        assert f"{TEAM} replied to delegation {first}" in answered.subject
        modules_wake = Wake(agent_id=MODULES, events=tuple(woken[MODULES]))
        await delegator.settle(modules_wake, await _ended(modules_wake, "CI is green"))
        reply = Wake(agent_id=TEAM, events=tuple((await _claim_events(queue))[TEAM]))
        assert await delegator.settle(reply, await _ended(reply, "CI is green")) == ()
        assert await _claim_events(queue) == {}
    finally:
        registry.close()
        queue.close()
        stream.close()
        delegations.close()


async def test_local_delegation_refuses_a_paused_target(tmp_path: Path) -> None:
    """A paused target is refused before anything is queued or kept open."""
    registry = SqliteRegistryStore(tmp_path)
    queue = SqliteLockQueue(tmp_path)
    stream = SqliteTurnStream(tmp_path)
    delegations = SqliteDelegationStore(tmp_path)
    try:
        await _register(registry, SmeStatus.PAUSED)
        delegator = LocalDelegator(
            registry=registry,
            queue=queue,
            stream=stream,
            audit=InMemoryAuditSink(),
            store=delegations,
        )
        chain = DelegationChain((ROOT,))
        with pytest.raises(DelegationRefusedError, match="paused"):
            await delegator.send(ROOT, MODULES, "status?", chain, DelegationKind.DELEGATE)
        assert await queue.claim("worker", timedelta(minutes=1)) is None
    finally:
        registry.close()
        queue.close()
        stream.close()
        delegations.close()


async def test_a_wake_the_store_does_not_know_falls_back_to_its_caller(tmp_path: Path) -> None:
    """A delegated ask with no stored delegation still runs under its caller."""
    registry = SqliteRegistryStore(tmp_path)
    queue = SqliteLockQueue(tmp_path)
    stream = SqliteTurnStream(tmp_path)
    delegations = SqliteDelegationStore(tmp_path)
    try:
        delegator = LocalDelegator(
            registry=registry,
            queue=queue,
            stream=stream,
            audit=InMemoryAuditSink(),
            store=delegations,
        )
        lost = ask_event(MODULES, NOW, "hi", delegator_actor(TEAM))
        wake = Wake(agent_id=MODULES, events=(lost,))
        assert await delegator.chain_for(wake) == DelegationChain((TEAM,))
        operator = Wake(agent_id=MODULES, events=(ask_event(MODULES, NOW, "hi"),))
        assert await delegator.chain_for(operator) == DelegationChain()
    finally:
        registry.close()
        queue.close()
        stream.close()
        delegations.close()


def test_a_reply_event_keys_a_first_reply_once_and_further_ones_by_time() -> None:
    """A first reply is keyed by its delegation alone; further replies also by time."""
    answer = DelegationAnswer(ok=True, text="done")
    first = reply_event(
        caller=ROOT, target=TEAM, handle="d-1", kind=DelegationKind.DELEGATE, answer=answer, at=NOW
    )
    again = reply_event(
        caller=ROOT, target=TEAM, handle="d-1", kind=DelegationKind.DELEGATE, answer=answer, at=NOW
    )
    later = NOW + timedelta(minutes=1)
    further = reply_event(
        caller=ROOT,
        target=TEAM,
        handle="d-1",
        kind=DelegationKind.DELEGATE,
        answer=answer,
        at=later,
        further=True,
    )
    assert first.event_id == again.event_id
    assert further.event_id != first.event_id
    assert first.agent_id == ROOT
    assert delegating_sme(first) is None
    failed = reply_event(
        caller=ROOT,
        target=TEAM,
        handle="d-1",
        kind=DelegationKind.ASK,
        answer=DelegationAnswer(ok=False, text="capped"),
        at=NOW,
    )
    assert "question d-1 ended without a reply" in failed.subject


AUTONOMY_TEXT: Final = "version: 1\nscopes:\n" + "".join(
    [
        _scope("hub", "workspace", "acme", "    autonomy: propose\n"),
        _scope("omni-team", "team", "OMNI", "    autonomy: act\n"),
        _scope("watch", "project", "P2", "    autonomy: observe\n"),
    ]
)
AUTONOMY_PROJECTS: Final = (
    TrackerProject("P12", "Chat backend", team_keys=frozenset({"OMNI"})),
    TrackerProject("P2", "Shop", team_keys=frozenset({"SHOP"})),
)
AUTONOMY_MANIFEST: Final = derive_project_scopes(parse_manifest(AUTONOMY_TEXT), AUTONOMY_PROJECTS)
AUTONOMY_DIRECTORY: Final = delegation_directory(
    build_sme_tree(AUTONOMY_MANIFEST, AUTONOMY_PROJECTS), AUTONOMY_MANIFEST
)


def _level(directory: DelegationDirectory, agent_id: AgentId) -> Autonomy | None:
    """Read the autonomy a directory lists for one SME."""
    found = directory.find(agent_id)
    assert found is not None
    return found.autonomy


def test_the_directory_lists_each_sme_at_its_own_autonomy() -> None:
    """Each SME carries its own scope's level, a derived project its team's, not the root's."""
    assert _level(AUTONOMY_DIRECTORY, ROOT) is Autonomy.PROPOSE
    assert _level(AUTONOMY_DIRECTORY, TEAM) is Autonomy.ACT
    assert _level(AUTONOMY_DIRECTORY, CHAT) is Autonomy.ACT
    assert _level(AUTONOMY_DIRECTORY, SHOP) is Autonomy.OBSERVE


def test_the_directory_applies_runtime_overrides() -> None:
    """An operator's override replaces a scope's manifest level in the directory."""
    tree = build_sme_tree(AUTONOMY_MANIFEST, AUTONOMY_PROJECTS)
    directory = delegation_directory(
        tree, AUTONOMY_MANIFEST, overrides={"omni-team": Autonomy.PROPOSE}
    )
    assert _level(directory, TEAM) is Autonomy.PROPOSE
    assert _level(directory, CHAT) is Autonomy.ACT


async def test_the_tree_directory_reads_the_overrides_on_each_refresh() -> None:
    """The local tree directory lists each SME at the level its tools enforce now."""
    tracker = InMemoryTracker(BOT)
    for project in AUTONOMY_PROJECTS:
        tracker.add_project(project)
    overrides = InMemoryAutonomyOverrides()
    await overrides.set_level("omni-team", Autonomy.OBSERVE)
    directory = await TreeDirectory(AUTONOMY_MANIFEST, tracker, overrides=overrides)()
    assert _level(directory, TEAM) is Autonomy.OBSERVE
    assert _level(directory, ROOT) is Autonomy.PROPOSE


def test_the_root_prompt_lists_each_delegate_s_autonomy_apart_from_its_own() -> None:
    """The root reads every SME's own level and what it means for merging."""
    prompt = build_sme_prompt(AUTONOMY_MANIFEST, "hub", delegates=AUTONOMY_DIRECTORY)
    tree = _section(prompt, "The SMEs below you")
    assert f"({TEAM}, team: OMNI, autonomy act)" in tree
    assert f"({CHAT}, project: Chat backend, autonomy act)" in tree
    assert f"({SHOP}, project: Shop, autonomy observe)" in tree
    assert "yours does not carry down the tree" in tree
    assert "- act: it merges its own pull requests once the required checks pass" in tree
    assert "- observe: it reads and comments" in tree
    assert "- propose:" not in tree
    hubs = _section(prompt, "# Team hubs")
    assert f"- {TEAM}: team OMNI, configured by scope omni-team, autonomy act" in hubs
    assert "Autonomy: propose" in prompt
    assert "This limit is yours alone" in prompt


async def test_the_delegate_result_names_the_target_s_autonomy() -> None:
    """A propose root delegating to an act project is told the project merges its own work."""
    result = await delegate(
        _over(AUTONOMY_DIRECTORY, _Delegator()), ROOT, "Chat backend", "ship the fix"
    )
    assert result.handle.autonomy is Autonomy.ACT
    described = result.describe()
    assert f"{CHAT} runs at autonomy act: it merges its own pull requests" in described
    assert "waits for that scope's sign-off first" in described
    assert "not yours" in described


async def test_an_ask_result_names_the_target_s_autonomy_too() -> None:
    """An ask's handle carries the target's level like a delegation's."""
    result = await delegate(
        _over(AUTONOMY_DIRECTORY, _Delegator()),
        ROOT,
        "Shop",
        "who merges?",
        kind=DelegationKind.ASK,
    )
    assert f"{SHOP} runs at autonomy observe" in result.describe()


def test_a_delegated_wake_keeps_the_caller_s_autonomy_apart() -> None:
    """The target is told its own autonomy, not the caller's, decides whether it merges."""
    assert "not the caller's" in DELEGATION_HEADING
