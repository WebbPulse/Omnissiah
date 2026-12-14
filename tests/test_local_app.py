"""Tests for the wiring `omnissiah up` runs on."""

import asyncio
import json
import subprocess  # nosec B404
from collections.abc import Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import httpx
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from omnissiah.adapters.github import GitHubAppAuth, GitHubForge, GitIdentity, RepoRef
from omnissiah.adapters.github.normalize import source_of
from omnissiah.adapters.linear import LinearClient
from omnissiah.adapters.polling import PollLoop, lock_queue_sink
from omnissiah.adapters.standupless import E2eUserConfig
from omnissiah.core import Runtime, Tracker
from omnissiah.core.ask import ask_event
from omnissiah.core.charter import QaAccount, SecretRef, SecretStore
from omnissiah.core.manifest import (
    Autonomy,
    Manifest,
    Model,
    TrackerScope,
    TrackerScopeKind,
    parse_manifest,
)
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentId,
    AuditEvent,
    AuditOutcome,
    AuthMode,
    Event,
    Issue,
    IssueKey,
    RuntimeConfig,
    RuntimeStatus,
    Secret,
    SessionRef,
    Status,
    StatusCategory,
    TurnOutcome,
    TurnResult,
    Wake,
    WakeReason,
)
from omnissiah.core.ownership import OwnershipConfig, parse_ownership
from omnissiah.core.prompt import ConventionsFile, with_repo_conventions
from omnissiah.core.qa_accounts import ProvisioningError, provisioned_accounts
from omnissiah.core.registry import (
    ADHOC_AGENT_ID,
    ChangeKind,
    PauseOrigin,
    Sme,
    SmeChange,
    SmeStatus,
    TrackerInitiative,
    TrackerProject,
)
from omnissiah.core.rewake import Rewake
from omnissiah.core.stop import StopBoard
from omnissiah.core.subagents import SubagentLauncher, SubagentPool, SubagentSpec
from omnissiah.core.traffic import TrafficPolicy
from omnissiah.core.worktrees import WorktreeManager
from omnissiah.local import control
from omnissiah.local.app import (
    AwsClients,
    CredentialCache,
    DeferredReload,
    FollowUpRuntime,
    KeychainCredentials,
    LauncherInputs,
    LocalSubagents,
    LogAuditSink,
    OpeningInbox,
    PollerInputs,
    RuntimeInputs,
    SmeTools,
    SyncingWorkspace,
    UpError,
    UpInputs,
    agent_identity_problem,
    assemble,
    aws_clients,
    build_pollers,
    check_sandbox,
    clone_conventions,
    clone_path,
    github_app,
    log_path,
    open_tracker,
    overridden_manifest,
    overridden_profiles,
    qa_provisioner,
    registry_scopes,
    run_up,
    start_logging,
    stop_logging,
    tracker_open_work,
    tracker_scopes,
    traffic_policies,
)
from omnissiah.local.autonomy import FileAutonomyOverrides, overrides_path
from omnissiah.local.chat_follow_ups import ChatFollowUps
from omnissiah.local.chat_store import ChatTurn, SqliteChatStore, TurnState
from omnissiah.local.config import LocalConfig, load_config
from omnissiah.local.lock_queue import QueueEntry, SqliteLockQueue
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.subagent_launches import SubagentLaunch, SubagentLaunches
from omnissiah.local.summons_store import SqliteSummonsLedger
from omnissiah.local.traffic_store import SqliteTrafficStore
from omnissiah.observability import Redactor
from omnissiah.observability.redaction import redact_text
from omnissiah.tools import ADVICE_SOURCE, SmeToolset
from omnissiah.verification.sandbox import BubblewrapSandbox, SandboxLayout, SeatbeltSandbox
from tests.fakes import (
    InMemoryAuditSink,
    InMemoryKeychain,
    InMemoryLockQueue,
    InMemoryTracker,
    InMemoryWorktreeBackend,
    ManualClock,
    ScriptedRuntime,
    ScriptedSubagentLauncher,
    ScriptedVerifier,
    StaticCredentialProvider,
)
from tests.qa_account_fakes import FakeKms, FakeSecretsManager, ephemeral_account

if TYPE_CHECKING:
    from omnissiah.local.app import LauncherFactory, WorkspaceFactory
    from omnissiah.local.supervisor import Supervisor

pytestmark = [pytest.mark.anyio, pytest.mark.functional]

CORE = AgentId("project-OMNI")
REPO = "WebbPulse/Omnissiah"
NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
BOT_USER: dict[str, object] = {"login": "omnissiah[bot]", "id": 7, "type": "Bot"}
MANIFEST = """\
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
    checks: [pytest]
    autonomy: observe
    model: claude-opus-5-5
"""


def _sme(
    agent_id: AgentId,
    kind: TrackerScopeKind = TrackerScopeKind.PROJECT,
    *,
    children: tuple[AgentId, ...] = (),
    status: SmeStatus = SmeStatus.DORMANT,
    paused_by: PauseOrigin | None = None,
) -> Sme:
    """Build an SME on the test manifest's scope.

    Args:
        agent_id: Its agent ID.
        kind: Whether it owns a project or an initiative.
        children: Its child SMEs.
        status: Its status.
        paused_by: Why it is paused, when it is.

    Returns:
        The SME.
    """
    return Sme(
        agent_id=agent_id,
        tracker=TrackerScope(kind, agent_id.split("-", 1)[1]),
        name=agent_id,
        status=status,
        autonomy=Autonomy.OBSERVE,
        model=Model.OPUS,
        scope_ids=("omnissiah",) if paused_by is not PauseOrigin.MANIFEST else (),
        children=children,
        paused_by=paused_by,
    )


async def _tools(tmp_path: Path) -> tuple[SmeTools, FileAutonomyOverrides, SqliteRegistryStore]:
    """Build an SmeTools factory over a registry holding the core SME.

    Args:
        tmp_path: The data directory.

    Returns:
        The factory, the overrides it reads and the registry.
    """
    store = SqliteRegistryStore(tmp_path)
    await store.apply([SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE))])
    overrides = FileAutonomyOverrides(overrides_path(tmp_path))
    manifest: Manifest = parse_manifest(MANIFEST)
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    return SmeTools(store, tracker, manifest, InMemoryAuditSink(), overrides), overrides, store


async def _call(tools: SmeTools, name: str, /, **arguments: object) -> str:
    """Build a turn's toolset for the core SME and call one tool the way the SDK does.

    Args:
        tools: The toolset factory.
        name: The tool's name.
        **arguments: The model's arguments.

    Returns:
        The result's text.
    """
    return await _call_as(tools, CORE, name, **arguments)


async def _call_as(tools: SmeTools, agent_id: AgentId, name: str, /, **arguments: object) -> str:
    """Build a turn's toolset for an SME and call one tool the way the SDK does.

    Args:
        tools: The toolset factory.
        agent_id: The SME whose turn calls it.
        name: The tool's name.
        **arguments: The model's arguments.

    Returns:
        The result's text.
    """
    return await _invoke(await tools(agent_id), name, **arguments)


async def _invoke(toolset: SmeToolset, name: str, /, **arguments: object) -> str:
    """Call one tool of a turn's toolset the way the SDK does.

    Args:
        toolset: The turn's toolset.
        name: The tool's name.
        **arguments: The model's arguments.

    Returns:
        The result's text.
    """
    (tool,) = [tool for tool in toolset.tools if tool.name == name]
    result: dict[str, Any] = await tool.handler(dict(arguments))
    (content,) = result["content"]
    return str(content["text"])


async def test_tools_apply_the_override_in_force_at_each_turn(tmp_path: Path) -> None:
    """Each turn's tools run at the effective autonomy, read afresh from the overrides file."""
    tools, overrides, store = await _tools(tmp_path)
    arguments = {"issue": "OMNI-1", "category": "started"}
    assert "this SME has observe" in await _call(tools, "set_issue_status", **arguments)
    await control.set_autonomy(overrides, parse_manifest(MANIFEST), "omnissiah", Autonomy.SHADOW)
    assert "recorded, not performed" in await _call(tools, "set_issue_status", **arguments)
    store.close()


async def test_an_advice_request_opens_its_issue_for_that_turn_only(tmp_path: Path) -> None:
    """An SME woken for advice reads the issue in that turn and is refused in the next."""
    store = SqliteRegistryStore(tmp_path)
    await store.apply([SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE))])
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    consulted = IssueKey("WEB-1")
    tracker.add_issue(
        Issue(consulted, "Elsewhere", Status("Todo", StatusCategory.UNSTARTED), project_id="WEB")
    )
    overrides = FileAutonomyOverrides(overrides_path(tmp_path))
    tools = SmeTools(store, tracker, parse_manifest(MANIFEST), InMemoryAuditSink(), overrides)
    event = Event(
        "advice:1", CORE, WakeReason.ADVICE_REQUESTED, NOW, issue=consulted, source=ADVICE_SOURCE
    )
    tools.expect(Wake(CORE, (event,)))
    assert '"WEB-1"' in await _call(tools, "get_issue", issue="WEB-1")
    assert "outside this SME's tracker scope" in await _call(tools, "get_issue", issue="WEB-1")
    store.close()


HUB = AgentId("workspace-acme")
PERSON = Actor("user-1", "tyler", ActorKind.HUMAN)
OUTSIDE = "outside this SME's tracker scope"


def _elsewhere(number: int, project_id: str | None = "WEB") -> Issue:
    """Build an issue outside the core SME's project.

    Args:
        number: Its number in the WEB team.
        project_id: The project it is in, or None for none.

    Returns:
        The issue.
    """
    return Issue(
        IssueKey(f"WEB-{number}"),
        "Elsewhere",
        Status("Todo", StatusCategory.UNSTARTED),
        project_id=project_id,
    )


@dataclass
class _Arrivals:
    """A turn inbox holding one wake that arrives while a turn runs.

    Attributes:
        waiting: The wake not yet taken, or None.
    """

    waiting: Wake | None

    async def take(self, agent_id: AgentId) -> Wake | None:
        """Hand over the waiting wake once, if it is for the SME.

        Args:
            agent_id: The SME whose turn is running.

        Returns:
            The wake, or None.
        """
        wake = self.waiting
        if wake is None or wake.agent_id != agent_id:
            return None
        self.waiting = None
        return wake


async def test_an_advice_request_reaching_a_running_turn_opens_its_issue(tmp_path: Path) -> None:
    """An advice request taken mid-turn lets that turn read and answer on its issue alone."""
    store = SqliteRegistryStore(tmp_path)
    await store.apply([SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE))])
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_issue(_elsewhere(1))
    tracker.add_issue(_elsewhere(2))
    overrides = FileAutonomyOverrides(overrides_path(tmp_path))
    tools = SmeTools(store, tracker, parse_manifest(MANIFEST), InMemoryAuditSink(), overrides)
    toolset = await tools(CORE)
    event = Event(
        "advice:1",
        CORE,
        WakeReason.ADVICE_REQUESTED,
        NOW,
        issue=IssueKey("WEB-1"),
        source=ADVICE_SOURCE,
    )
    inbox = OpeningInbox(_Arrivals(Wake(CORE, (event,))), tools)
    assert OUTSIDE in await _invoke(toolset, "get_issue", issue="WEB-1")
    assert await inbox.take(CORE) == Wake(CORE, (event,))
    assert '"WEB-1"' in await _invoke(toolset, "get_issue", issue="WEB-1")
    assert OUTSIDE not in await _invoke(toolset, "list_comments", issue="WEB-1")
    await _invoke(toolset, "comment_on_issue", issue="WEB-1", body="use the deploy role")
    (posted,) = tracker.comments[IssueKey("WEB-1")]
    assert posted.body == "use the deploy role"
    assert OUTSIDE in await _invoke(toolset, "get_issue", issue="WEB-2")
    assert await inbox.take(CORE) is None
    store.close()


async def _hub_tools(
    tmp_path: Path, manifest: str
) -> tuple[SmeTools, InMemoryTracker, SqliteRegistryStore]:
    """Build an SmeTools factory over a registry holding the core SME and the hub.

    Args:
        tmp_path: The data directory.
        manifest: The scope manifest's text.

    Returns:
        The factory, the tracker it acts on and the registry.
    """
    store = SqliteRegistryStore(tmp_path)
    await store.apply(
        [
            SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE)),
            SmeChange(kind=ChangeKind.CREATED, after=_sme(HUB, TrackerScopeKind.WORKSPACE)),
        ]
    )
    overrides = FileAutonomyOverrides(overrides_path(tmp_path))
    parsed = parse_manifest(manifest)
    await control.set_autonomy(overrides, parsed, "omnissiah", Autonomy.ACT)
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    return SmeTools(store, tracker, parsed, InMemoryAuditSink(), overrides), tracker, store


async def test_the_hub_routes_an_issue_a_person_woke_it_on(tmp_path: Path) -> None:
    """The hub woken by a comment on an issue in no project routes it, and reads any other."""
    tools, tracker, store = await _hub_tools(tmp_path, MANIFEST)
    tracker.add_issue(_elsewhere(1, None))
    tracker.add_issue(_elsewhere(2, None))
    comment = Event(
        "comment:1", HUB, WakeReason.COMMENT, NOW, actor=PERSON, issue=IssueKey("WEB-1")
    )
    tools.expect(Wake(HUB, (comment,)))
    toolset = await tools(HUB)
    assert '"WEB-1"' in await _invoke(toolset, "get_issue", issue="WEB-1")
    routed = await _invoke(
        toolset, "route_issue", issue="WEB-1", project_id="OMNI", reason="Omnissiah work"
    )
    assert '"project-OMNI"' in routed
    assert tracker.issues[IssueKey("WEB-1")].project_id == "OMNI"
    (woken,) = toolset.requests
    assert (woken.agent_id, woken.reason, woken.issue) == (
        AgentId("project-OMNI"),
        WakeReason.ISSUE_ENTERED_SCOPE,
        IssueKey("WEB-1"),
    )
    assert '"WEB-2"' in await _invoke(toolset, "get_issue", issue="WEB-2")
    store.close()


AREA_OWNERSHIP = """\
version: 1
owner: tyler
areas:
  - id: core
    teams: [OMNI]
"""


async def test_the_hub_routes_into_a_listed_project_scope_of_an_area(tmp_path: Path) -> None:
    """The hub routes into an area team's project whose scope the manifest lists itself."""
    store = SqliteRegistryStore(tmp_path)
    await store.apply(
        [
            SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE)),
            SmeChange(kind=ChangeKind.CREATED, after=_sme(HUB, TrackerScopeKind.WORKSPACE)),
        ]
    )
    overrides = FileAutonomyOverrides(overrides_path(tmp_path))
    manifest = parse_manifest(MANIFEST)
    await control.set_autonomy(overrides, manifest, "omnissiah", Autonomy.ACT)
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(
        TrackerProject(project_id="OMNI", name="Omnissiah", team_keys=frozenset({"OMNI"}))
    )
    tracker.add_issue(_elsewhere(1, None))
    ownership = parse_ownership(AREA_OWNERSHIP, manifest)

    async def areas() -> OwnershipConfig:
        """Read the ownership config in force.

        Returns:
            The config.
        """
        return ownership

    tools = SmeTools(store, tracker, manifest, InMemoryAuditSink(), overrides, areas=areas)
    comment = Event(
        "comment:1", HUB, WakeReason.COMMENT, NOW, actor=PERSON, issue=IssueKey("WEB-1")
    )
    tools.expect(Wake(HUB, (comment,)))
    toolset = await tools(HUB)
    routed = await _invoke(
        toolset, "route_issue", issue="WEB-1", project_id="omnissiah", reason="Core owns it"
    )
    assert '"project-OMNI"' in routed
    assert tracker.issues[IssueKey("WEB-1")].project_id == "OMNI"
    store.close()


def test_overridden_manifest_changes_only_overridden_scopes() -> None:
    """The prompt's manifest view carries the override for the overridden scope alone."""
    manifest = parse_manifest(MANIFEST)
    assert overridden_manifest(manifest, {}) == manifest
    (scope,) = overridden_manifest(manifest, {"omnissiah": Autonomy.ACT}).scopes
    assert scope.autonomy is Autonomy.ACT


async def test_follow_up_runtime_schedules_rewakes(tmp_path: Path) -> None:
    """A re-wake the SME asked for during its turn is queued once the turn ends."""
    tools, _, store = await _tools(tmp_path)
    clock = ManualClock(NOW)
    queue = InMemoryLockQueue(clock)
    config = RuntimeConfig(model="claude-opus-5-5", auth_mode=AuthMode.SUBSCRIPTION)
    inner = ScriptedRuntime(config, StaticCredentialProvider(AuthMode.SUBSCRIPTION, Secret("x")))
    runtime = FollowUpRuntime(inner, tools, queue)
    assert "due_at" in await _call(tools, "wake_me_in", duration="1h", reason="check CI")
    wake = Wake(agent_id=CORE, events=(control.manual_event(CORE, NOW),))
    await runtime.run_turn(wake, None)
    assert tools.take(CORE) is None
    assert CORE in queue.pending
    store.close()


async def test_follow_up_runtime_posts_a_chat_turns_follow_up_into_its_thread(
    tmp_path: Path,
) -> None:
    """A re-wake asked for while answering a chat ask reports its turn's reply to the thread."""
    tools, _, store = await _tools(tmp_path)
    chat = SqliteChatStore(tmp_path)
    thread = await chat.create_thread(None)
    ask = ask_event(CORE, NOW, "merge once CI passes")
    await chat.start_turn(
        ChatTurn(
            turn_id=ask.event_id,
            thread_id=thread.id,
            agent_id=CORE,
            message="merge once CI passes",
            asked_at=NOW,
            state=TurnState.RUNNING,
            stream_seq=0,
        )
    )
    config = RuntimeConfig(model="claude-opus-5-5", auth_mode=AuthMode.SUBSCRIPTION)
    green = TurnResult(
        agent_id=CORE,
        outcome=TurnOutcome.COMPLETED,
        session=None,
        cost_micro_usd=0,
        summary="CI is green",
    )
    inner = ScriptedRuntime(
        config, StaticCredentialProvider(AuthMode.SUBSCRIPTION, Secret("x")), (green, green)
    )
    queue = InMemoryLockQueue(ManualClock(NOW))
    runtime = FollowUpRuntime(inner, tools, queue, chat=ChatFollowUps(chat, lambda: NOW))
    answered = await _call(tools, "wake_me_in", duration="1h", reason="check CI")
    due_at = datetime.fromisoformat(json.loads(answered)["due_at"])
    await runtime.run_turn(Wake(agent_id=CORE, events=(ask,)), None)
    rewake = Rewake(agent_id=CORE, due_at=due_at, note="check CI")
    await runtime.run_turn(rewake.wake, None)
    (posted,) = [message for message in await chat.messages(thread.id) if message.role != "user"]
    assert posted.text == f"Follow-up from {CORE}: check CI\n\nCI is green"
    chat.close()
    store.close()


async def test_follow_up_runtime_reports_a_finished_subagent_into_its_launching_thread(
    tmp_path: Path,
) -> None:
    """The turn a finished subagent wakes posts its reply into the thread that launched it."""
    tools, _, store = await _tools(tmp_path)
    chat = SqliteChatStore(tmp_path)
    thread = await chat.create_thread(None)
    ask = ask_event(CORE, NOW, "fix the flaky test")
    await chat.start_turn(
        ChatTurn(
            turn_id=ask.event_id,
            thread_id=thread.id,
            agent_id=CORE,
            message="fix the flaky test",
            asked_at=NOW,
            state=TurnState.RUNNING,
            stream_seq=0,
        )
    )
    launches = SubagentLaunches()
    launches.launched(CORE, REPO, "fix", SubagentLaunch(origins=(ask.event_id,)))
    launches.finished(CORE, REPO, "fix", "finished-fix")
    finished = Event(
        event_id="finished-fix",
        agent_id=CORE,
        reason=WakeReason.SUBAGENT_FINISHED,
        occurred_at=NOW,
        subject="Subagent fix is done",
    )
    config = RuntimeConfig(model="claude-opus-5-5", auth_mode=AuthMode.SUBSCRIPTION)
    opened = TurnResult(
        agent_id=CORE,
        outcome=TurnOutcome.COMPLETED,
        session=None,
        cost_micro_usd=0,
        summary="PR #7 is open",
    )
    inner = ScriptedRuntime(
        config, StaticCredentialProvider(AuthMode.SUBSCRIPTION, Secret("x")), (opened,)
    )
    queue = InMemoryLockQueue(ManualClock(NOW))
    runtime = FollowUpRuntime(
        inner, tools, queue, chat=ChatFollowUps(chat, lambda: NOW), launches=launches
    )
    await runtime.run_turn(Wake(agent_id=CORE, events=(finished,)), None)
    (posted,) = [message for message in await chat.messages(thread.id) if message.role != "user"]
    assert posted.text == f"Follow-up from {CORE}: Subagent fix is done\n\nPR #7 is open"
    assert launches.take(["finished-fix"]) == ()
    chat.close()
    store.close()


def test_keychain_credentials_prefer_the_keychain() -> None:
    """The keychain entry wins over the variable, which is the fallback."""
    environ = {"TOKEN": "from-env"}
    keychain = InMemoryKeychain({("omnissiah", "acct"): "from-keychain"})
    found = KeychainCredentials(
        AuthMode.SUBSCRIPTION, keychain, "omnissiah", "acct", "TOKEN", environ
    ).lookup()
    assert found is not None
    assert found.reveal() == "from-keychain"
    fallback = KeychainCredentials(
        AuthMode.SUBSCRIPTION, InMemoryKeychain(), "omnissiah", "acct", "TOKEN", environ
    ).lookup()
    assert fallback is not None
    assert fallback.reveal() == "from-env"
    assert (
        KeychainCredentials(AuthMode.API_KEY, keychain, "omnissiah", None, "MISSING", {}).lookup()
        is None
    )


def test_cached_keychain_credentials_hold_the_value_until_invalidated() -> None:
    """A cached lookup reads the keychain once, re-reads after invalidate, and never holds None."""
    keychain = InMemoryKeychain()
    credentials = KeychainCredentials(
        AuthMode.API_KEY, keychain, "omnissiah", "acct", "MISSING", {}, CredentialCache()
    )
    assert credentials.lookup() is None
    keychain.entries[("omnissiah", "acct")] = "first"
    held = credentials.lookup()
    assert held is not None
    assert held.reveal() == "first"
    keychain.entries[("omnissiah", "acct")] = "second"
    still = credentials.lookup()
    assert still is not None
    assert still.reveal() == "first"
    credentials.invalidate()
    renewed = credentials.lookup()
    assert renewed is not None
    assert renewed.reveal() == "second"


async def test_audit_sink_writes_masked_json(tmp_path: Path) -> None:
    """Each tool call lands in the log file as JSON, with configured secrets masked."""
    handlers = start_logging(tmp_path, Redactor(["sk-secret-value"]), echo=None)
    try:
        await LogAuditSink().record(
            AuditEvent(
                agent_id=CORE,
                tool="set_issue_status",
                outcome=AuditOutcome.DENIED,
                at=NOW,
                target="OMNI-1",
                detail="token sk-secret-value",
            )
        )
    finally:
        stop_logging(handlers)
    (line,) = log_path(tmp_path).read_text().splitlines()
    record = json.loads(line)
    assert record["sme_id"] == CORE
    assert record["tool"] == "set_issue_status"
    assert record["outcome"] == "denied"
    assert "sk-secret-value" not in line


def test_tracker_scopes_route_initiatives_through_live_children() -> None:
    """A project owns its issues; an initiative owns its live child projects' issues."""
    child = AgentId("project-WEB")
    gone = AgentId("project-OLD")
    initiative = AgentId("initiative-I1")
    scopes = tracker_scopes(
        [
            _sme(CORE),
            _sme(child),
            _sme(gone, status=SmeStatus.RETIRED),
            _sme(initiative, TrackerScopeKind.INITIATIVE, children=(child, gone)),
            _sme(AgentId("initiative-I2"), TrackerScopeKind.INITIATIVE),
        ]
    )
    assert set(scopes) == {CORE, child, initiative}
    assert scopes[initiative].project_ids == frozenset({"WEB"})


def test_tracker_scopes_skip_smes_paused_by_the_manifest() -> None:
    """Only the listed SME and operator-paused SMEs are routed; unlisted SMEs get nothing."""
    unlisted = [AgentId(f"project-U{n}") for n in range(5)]
    held = AgentId("project-HELD")
    scopes = tracker_scopes(
        [
            _sme(CORE),
            _sme(held, status=SmeStatus.PAUSED, paused_by=PauseOrigin.OPERATOR),
            *(
                _sme(agent, status=SmeStatus.PAUSED, paused_by=PauseOrigin.MANIFEST)
                for agent in unlisted
            ),
        ]
    )
    assert set(scopes) == {CORE, held}


async def test_registry_scopes_route_an_unlisted_sme_once_resumed(tmp_path: Path) -> None:
    """Resuming a manifest-paused SME routes its scope from the next read on."""
    unlisted = AgentId("project-OPS")
    store = SqliteRegistryStore(tmp_path)
    await store.apply(
        [
            SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE)),
            SmeChange(
                kind=ChangeKind.CREATED,
                after=_sme(unlisted, status=SmeStatus.PAUSED, paused_by=PauseOrigin.MANIFEST),
            ),
        ]
    )
    scopes = registry_scopes(store)
    assert set(await scopes()) == {CORE}
    await store.set_status(unlisted, SmeStatus.DORMANT)
    routed = await scopes()
    assert set(routed) == {CORE, unlisted}
    assert routed[unlisted].project_ids == frozenset({"OPS"})


CONFIG = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "{kind}"
workspace_id = "ws-1"

[github]
app_id = "1"
app_slug = "omnissiah"
private_key_file = "key.pem"
workspace_dir = "repos"
"""


def _config(tmp_path: Path, kind: str = "standupless") -> LocalConfig:
    """Write and load a local config with a GitHub App.

    Args:
        tmp_path: The directory to write into.
        kind: The tracker kind.

    Returns:
        The loaded config.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    (tmp_path / "key.pem").write_text("not a real key")
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.format(kind=kind))
    return load_config(path, {})


def _credentials(value: str = "t") -> KeychainCredentials:
    """Build a credential provider that reads one variable.

    Args:
        value: The variable's value, or empty to leave it unset.

    Returns:
        The provider.
    """
    environ = {"TOKEN": value} if value else {}
    return KeychainCredentials(
        AuthMode.SUBSCRIPTION, InMemoryKeychain(), "omnissiah", None, "TOKEN", environ
    )


async def _assembled(  # noqa: PLR0913
    tmp_path: Path,
    tracker: InMemoryTracker,
    stack: AsyncExitStack,
    *,
    manifest: str = MANIFEST,
    redactor: Redactor | None = None,
    origin: Path | None = None,
    launcher: ScriptedSubagentLauncher | None = None,
) -> tuple["Supervisor", RuntimeInputs]:
    """Assemble local mode over an in-memory tracker and a scripted runtime.

    Args:
        tmp_path: The directory to write the config into.
        tracker: The tracker to open.
        stack: Closes what assembly opened.
        manifest: The scope manifest's text.
        redactor: Masks credential values, or None for one holding the test token.
        origin: A local repository every clone is made from, or None for GitHub.
        launcher: Runs every SME's subagents, or None for the Agent SDK.

    Returns:
        The supervisor and what its runtime was built from.
    """
    config = _config(tmp_path)
    captured: list[RuntimeInputs] = []

    async def opener(
        _config: LocalConfig,
        _token: KeychainCredentials,
        _stack: AsyncExitStack,
        _redactor: Redactor,
    ) -> tuple[Tracker, LinearClient | None]:
        """Hand over the in-memory tracker.

        Returns:
            The tracker, and no Linear client.
        """
        return tracker, None

    def factory(inputs: RuntimeInputs) -> Runtime:
        """Capture the runtime inputs and run turns on a scripted runtime.

        Args:
            inputs: What the runtime is built from.

        Returns:
            The scripted runtime.
        """
        captured.append(inputs)
        return ScriptedRuntime(inputs.config, inputs.credentials)

    inputs = UpInputs(
        config=config,
        manifest=parse_manifest(manifest),
        claude=_credentials(),
        tracker_token=_credentials(),
        redactor=redactor if redactor is not None else Redactor(["t"]),
        runtime_factory=factory,
        tracker_opener=opener,
    )
    if origin is not None:
        inputs = replace(inputs, workspace_factory=_cloning(origin))
    if launcher is not None:
        inputs = replace(inputs, launcher_factory=_launching(launcher))
    supervisor = await assemble(inputs, stack)
    (runtime_inputs,) = captured
    return supervisor, runtime_inputs


def _launching(launcher: ScriptedSubagentLauncher) -> "LauncherFactory":
    """Build a launcher factory that hands every SME the same scripted launcher.

    Args:
        launcher: The launcher.

    Returns:
        The factory.
    """

    def factory(_inputs: LauncherInputs, _agent: AgentId, _scope: str) -> SubagentLauncher:
        """Hand over the scripted launcher.

        Returns:
            The launcher.
        """
        return launcher

    return factory


def _cloning(origin: Path) -> "WorkspaceFactory":
    """Build workspaces that clone a local repository instead of GitHub.

    Args:
        origin: The repository to clone.

    Returns:
        The workspace factory.
    """

    async def token() -> Secret:
        """Hand git a token the local remote ignores.

        Returns:
            The token.
        """
        return Secret("unused")

    def factory(
        _repo: RepoRef, clone_dir: Path, _app: GitHubAppAuth, identity: GitIdentity
    ) -> SyncingWorkspace:
        """Clone the local repository, committing as the given identity.

        Args:
            clone_dir: Where the clone lives.
            identity: Who commits.

        Returns:
            The workspace.
        """
        return SyncingWorkspace(clone_dir, remote_url=str(origin), token=token, identity=identity)

    return factory


def _git(cwd: Path, *args: str) -> str:
    """Run git and return its trimmed output.

    Args:
        cwd: The directory to run in.
        *args: The git arguments.

    Returns:
        Standard output.
    """
    result = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _origin(tmp_path: Path) -> Path:
    """Create a bare repository with a `staging` branch holding one commit.

    Args:
        tmp_path: The directory to create it in.

    Returns:
        The bare repository.
    """
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    origin.mkdir()
    seed.mkdir()
    _git(origin, "init", "--quiet", "--bare", "--initial-branch=staging")
    _git(seed, "init", "--quiet", "--initial-branch=staging")
    (seed / "README").write_text("staging\n")
    _git(seed, "add", "README")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "seed")
    _git(seed, "push", "--quiet", str(origin), "staging")
    return origin


PROPOSING_MANIFEST = MANIFEST.replace("autonomy: observe", "autonomy: propose")


async def test_assembled_tools_check_out_an_sme_branch_from_its_manifest_repo(
    tmp_path: Path,
) -> None:
    """An SME's create_branch clones its repository and checks out a worktree of its own."""
    origin = _origin(tmp_path)
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    with respx.mock(base_url="https://api.github.com", assert_all_called=False) as github:
        _installed(github, "WebbPulse/Omnissiah")
        github.get("/repos/WebbPulse/Omnissiah/installation").respond(200, json={"id": 42})
        github.post("/app/installations/42/access_tokens").respond(
            201, json={"token": MINTED, "expires_at": "2099-01-01T00:00:00Z"}
        )
        bot = github.get("/users/omnissiah[bot]").respond(200, json=BOT_USER)
        async with AsyncExitStack() as stack:
            _, inputs = await _assembled(
                tmp_path, tracker, stack, manifest=PROPOSING_MANIFEST, origin=origin
            )
            _app_key(tmp_path / "key.pem")
            first = await _call(
                inputs.tools, "create_branch", repo="WebbPulse/Omnissiah", branch="tw/omni-1"
            )
            again = await _call(
                inputs.tools, "create_branch", repo="WebbPulse/Omnissiah", branch="tw/omni-2"
            )
    worktree = tmp_path / "repos" / "worktrees" / "WebbPulse" / "Omnissiah" / CORE / "tw-omni-1"
    assert json.loads(first)["worktree"] == str(worktree)
    assert "tw-omni-2" in again
    assert _git(worktree, "branch", "--show-current") == "tw/omni-1"
    assert (worktree / "README").read_text() == "staging\n"
    clone = tmp_path / "repos" / "clones" / "WebbPulse" / "Omnissiah"
    assert _git(clone, "config", "--get", "remote.origin.url") == str(origin)
    assert bot.call_count == 1


async def test_assembled_tools_reach_every_repo_the_app_is_installed_on(
    tmp_path: Path,
) -> None:
    """An installed repository outside the manifest is reachable; an uninstalled one is not."""
    origin = _origin(tmp_path)
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    with respx.mock(base_url="https://api.github.com", assert_all_called=False) as github:
        _installed(github, "WebbPulse/Omnissiah", "WebbPulse/Sandbox")
        github.post("/app/installations/42/access_tokens").respond(
            201, json={"token": MINTED, "expires_at": "2099-01-01T00:00:00Z"}
        )
        github.get("/users/omnissiah[bot]").respond(200, json=BOT_USER)
        async with AsyncExitStack() as stack:
            _, inputs = await _assembled(
                tmp_path, tracker, stack, manifest=PROPOSING_MANIFEST, origin=origin
            )
            _app_key(tmp_path / "key.pem")
            installed = await _call(
                inputs.tools, "create_branch", repo="WebbPulse/Sandbox", branch="tw/omni-1"
            )
            missing = await _call(
                inputs.tools, "create_branch", repo="WebbPulse/Elsewhere", branch="tw/omni-1"
            )
    assert "worktree" in json.loads(installed)
    prefix, _, body = missing.partition(": ")
    assert prefix == "missing access"
    assert json.loads(body)["missing_access"]["repo"] == "WebbPulse/Elsewhere"


async def test_missing_access_is_reported_on_the_ticket_the_turn_was_woken_for(
    tmp_path: Path,
) -> None:
    """The ticket an SME's wake concerns gets the missing-access comment, naming the App."""
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    tracker.add_issue(_issue(1))
    wake = Wake(
        agent_id=CORE,
        events=(
            Event(
                event_id="comment-1",
                agent_id=CORE,
                reason=WakeReason.COMMENT,
                occurred_at=NOW,
                subject="comment",
                issue=IssueKey("OMNI-1"),
            ),
        ),
    )
    with respx.mock(base_url="https://api.github.com", assert_all_called=False) as github:
        _installation(github)
        async with AsyncExitStack() as stack:
            _, inputs = await _assembled(tmp_path, tracker, stack, manifest=PROPOSING_MANIFEST)
            _app_key(tmp_path / "key.pem")
            inputs.tools.expect(wake)
            missing = await _call(
                inputs.tools, "create_branch", repo="WebbPulse/Elsewhere", branch="tw/omni-1"
            )
    assert json.loads(missing.partition(": ")[2])["missing_access"]["reported_on"] == "OMNI-1"
    (comment,) = tracker.comments[IssueKey("OMNI-1")]
    assert "`WebbPulse/Elsewhere`" in comment.body


async def test_assemble_wires_tools_runtime_and_pollers(tmp_path: Path) -> None:
    """`assemble` syncs the registry and hands the runtime the verifier-backed tools."""
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    async with AsyncExitStack() as stack:
        supervisor, runtime_inputs = await _assembled(tmp_path, tracker, stack)
        profile = await runtime_inputs.profiles(CORE)
        assert profile.model == "claude-opus-5-5"
        assert runtime_inputs.workdir(CORE) == tmp_path / "data" / "work" / CORE
        assert await _call(runtime_inputs.tools, "wake_me_in", duration="1h", reason="r")
        assert supervisor.paused_until is None


async def test_assemble_gives_an_opted_out_scope_no_active_sme(tmp_path: Path) -> None:
    """An opted-out scope's tracker scope SME is paused by the manifest from the first sync."""
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    opted_out = MANIFEST.replace("  - id: omnissiah\n", "  - id: omnissiah\n    enabled: false\n")
    async with AsyncExitStack() as stack:
        await _assembled(tmp_path, tracker, stack, manifest=opted_out)
        store = SqliteRegistryStore(tmp_path / "data")
        try:
            smes = {sme.agent_id: sme for sme in await store.list_smes()}
        finally:
            store.close()
    core = smes[CORE]
    assert (core.status, core.paused_by, core.scope_ids) == (
        SmeStatus.PAUSED,
        PauseOrigin.MANIFEST,
        (),
    )


ROADMAP = AgentId("initiative-INIT")
CONFINED_MANIFEST = (
    MANIFEST
    + """\
  - id: roadmap
    tracker: {kind: initiative, id: INIT}
    repos: [{repo: WebbPulse/roadmap, paths: ["**"]}]
    checks: []
    autonomy: observe
    model: claude-opus-5-5
"""
)


async def test_assembled_tools_confine_an_sme_to_the_projects_it_is_routed(
    tmp_path: Path,
) -> None:
    """An initiative SME reaches its child project's issues and is refused any other's."""
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    tracker.add_project(TrackerProject(project_id="WEB", name="Site"))
    tracker.add_initiative(
        TrackerInitiative(initiative_id="INIT", name="Roadmap", project_ids=frozenset({"OMNI"}))
    )
    tracker.add_issue(_issue(1))
    tracker.add_issue(replace(_issue(1), key=IssueKey("WEB-1"), project_id="WEB"))
    async with AsyncExitStack() as stack:
        _, runtime_inputs = await _assembled(tmp_path, tracker, stack, manifest=CONFINED_MANIFEST)
        tools = runtime_inputs.tools
        own = await _call_as(tools, ROADMAP, "get_issue", issue="OMNI-1")
        assert "outside" not in own
        assert "OMNI-1" in own
        refusal = await _call_as(tools, ROADMAP, "get_issue", issue="WEB-1")
        assert "WEB-1 is outside this SME's tracker scope" in refusal


MINTED = "installation-token-without-a-known-shape"


def _app_key(path: Path) -> None:
    """Write a fresh GitHub App private key readable only by its owner.

    Args:
        path: Where to write it.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)


def _installed(github: respx.MockRouter, *repos: str) -> None:
    """Answer the App's listing of the repositories its one installation covers.

    Args:
        github: The GitHub API mock.
        *repos: The installed repositories, as `owner/name`.
    """
    github.get("/app/installations").respond(200, json=[{"id": 42}])
    github.get("/installation/repositories").respond(
        200, json={"repositories": [{"full_name": repo} for repo in repos]}
    )


def _installation(github: respx.MockRouter) -> None:
    """Answer the App's installation listing and lookup, and its token mint.

    Args:
        github: The GitHub API mock.
    """
    _installed(github, "WebbPulse/Omnissiah")
    github.get("/repos/WebbPulse/Omnissiah/installation").respond(200, json={"id": 42})
    github.post("/app/installations/42/access_tokens").respond(
        201, json={"token": MINTED, "expires_at": "2099-01-01T00:00:00Z"}
    )
    github.get("/users/omnissiah[bot]").respond(200, json=BOT_USER)


async def test_a_subagent_spawned_through_the_tools_wakes_its_sme_when_it_finishes(
    tmp_path: Path,
) -> None:
    """spawn_subagent runs in the SME's worktree directory and enqueues subagent_finished."""
    origin = _origin(tmp_path)
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    launcher = ScriptedSubagentLauncher()
    manifest = PROPOSING_MANIFEST + "    traffic: {debounce_seconds: 0}\n"
    with respx.mock(base_url="https://api.github.com", assert_all_called=False) as github:
        _installation(github)
        async with AsyncExitStack() as stack:
            _, inputs = await _assembled(
                tmp_path, tracker, stack, manifest=manifest, origin=origin, launcher=launcher
            )
            _app_key(tmp_path / "key.pem")
            await _call(inputs.tools, "spawn_subagent", repo=REPO, name="omni-1", task="go")
            queue = SqliteLockQueue(tmp_path / "data")
            stack.callback(queue.close)
            lease = None
            for _ in range(500):
                lease = await queue.claim("test", timedelta(minutes=1))
                if lease is not None:
                    break
                await anyio.sleep(0.01)
    assert lease is not None
    (event,) = lease.wake.events
    assert (event.agent_id, event.reason) == (CORE, WakeReason.SUBAGENT_FINISHED)
    assert "omni-1" in event.subject
    ((_, worktree),) = launcher.launched
    subagents = tmp_path / "repos" / "worktrees" / "WebbPulse" / "Omnissiah" / CORE
    assert worktree.path.is_relative_to((subagents / ".subagents").resolve())


def _land(tmp_path: Path, origin: Path, branch: str, name: str) -> str:
    """Push a new commit to a branch of the origin made by `_origin`, creating the branch.

    Args:
        tmp_path: The directory `_origin` seeded from.
        origin: The bare repository.
        branch: The branch to land on; one not yet on the origin starts at the seed's HEAD.
        name: The file the commit adds.

    Returns:
        The new commit.
    """
    seed = tmp_path / "seed"
    _git(seed, "switch", "--quiet", "-C", branch)
    (seed / name).write_text(f"{name}\n")
    _git(seed, "add", name)
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", name)
    _git(seed, "push", "--quiet", str(origin), branch)
    return _git(seed, "rev-parse", "HEAD")


def _contains(worktree: Path, commit: str) -> bool:
    """Tell whether a worktree's HEAD contains a commit.

    Args:
        worktree: The worktree.
        commit: The commit.

    Returns:
        Whether the commit is an ancestor of, or is, the worktree's HEAD.
    """
    result = subprocess.run(  # noqa: S603
        ["git", "merge-base", "--is-ancestor", commit, "HEAD"],  # noqa: S607
        cwd=worktree,
        check=False,
        capture_output=True,
    )
    return result.returncode == 0


async def test_create_branch_cuts_from_the_remote_base_as_it_is_now(tmp_path: Path) -> None:
    """create_branch fetches each time, so a long-running clone still cuts from current heads."""
    origin = _origin(tmp_path)
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    with respx.mock(base_url="https://api.github.com", assert_all_called=False) as github:
        _installation(github)
        async with AsyncExitStack() as stack:
            _, inputs = await _assembled(
                tmp_path, tracker, stack, manifest=PROPOSING_MANIFEST, origin=origin
            )
            _app_key(tmp_path / "key.pem")
            await _call(inputs.tools, "create_branch", repo=REPO, branch="tw/omni-1")
            moved = _land(tmp_path, origin, "staging", "moved.txt")
            default = json.loads(
                await _call(inputs.tools, "create_branch", repo=REPO, branch="tw/omni-2")
            )
            released = _land(tmp_path, origin, "release", "release.txt")
            explicit = json.loads(
                await _call(
                    inputs.tools, "create_branch", repo=REPO, branch="tw/omni-3", base="release"
                )
            )
    assert _git(Path(default["worktree"]), "rev-parse", "HEAD") == moved
    assert _git(Path(explicit["worktree"]), "rev-parse", "HEAD") == released


async def test_spawn_subagent_cuts_from_the_remote_base_as_it_is_now(tmp_path: Path) -> None:
    """A subagent's worktree has the commits its base gained after the clone was set up."""
    origin = _origin(tmp_path)
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    launcher = ScriptedSubagentLauncher()
    manifest = PROPOSING_MANIFEST + "    traffic: {debounce_seconds: 0}\n"
    with respx.mock(base_url="https://api.github.com", assert_all_called=False) as github:
        _installation(github)
        async with AsyncExitStack() as stack:
            _, inputs = await _assembled(
                tmp_path, tracker, stack, manifest=manifest, origin=origin, launcher=launcher
            )
            _app_key(tmp_path / "key.pem")
            await _call(inputs.tools, "create_branch", repo=REPO, branch="tw/omni-1")
            moved = _land(tmp_path, origin, "staging", "moved.txt")
            await _call(inputs.tools, "spawn_subagent", repo=REPO, name="omni-2", task="go")
            for _ in range(500):
                if launcher.launched:
                    break
                await anyio.sleep(0.01)
            released = _land(tmp_path, origin, "release", "release.txt")
            await _call(
                inputs.tools,
                "spawn_subagent",
                repo=REPO,
                name="omni-3",
                task="go",
                base="release",
            )
            for _ in range(500):
                if len(launcher.launched) > 1:
                    break
                await anyio.sleep(0.01)
            (_, default), (_, explicit) = launcher.launched
            assert _contains(default.path, moved)
            assert _contains(explicit.path, released)


async def test_a_reload_waits_for_running_subagents_to_finish() -> None:
    """A config or scope change rebuilds local mode only once no subagent is left running."""
    reloads: list[None] = []
    launcher = ScriptedSubagentLauncher(hold=True)
    manager = WorktreeManager(
        InMemoryWorktreeBackend(Path("/work/clone")), root=Path("/work/subagents"), owner=CORE
    )
    pool = SubagentPool(manager, launcher, verifier=None, snapshots=None)
    reload = DeferredReload(lambda: reloads.append(None), pool)
    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    for _ in range(50):
        await asyncio.sleep(0)

    reload()
    reload()
    for _ in range(50):
        await asyncio.sleep(0)

    assert reload.deferred
    assert reloads == []

    launcher.sessions["omni-1"].proceed()
    await pool.wait("omni-1")
    for _ in range(50):
        await asyncio.sleep(0)

    assert reloads == [None]
    assert not reload.deferred
    await reload.close()


async def test_a_reload_with_no_subagents_running_happens_at_once() -> None:
    """With nothing running, a reload is requested straight away."""
    reloads: list[None] = []
    manager = WorktreeManager(
        InMemoryWorktreeBackend(Path("/work/clone")), root=Path("/work/subagents"), owner=CORE
    )
    pool = SubagentPool(manager, ScriptedSubagentLauncher(), verifier=None, snapshots=None)
    reload = DeferredReload(lambda: reloads.append(None), pool)

    reload()

    assert reloads == [None]
    assert not reload.deferred
    await reload.close()


async def test_local_subagents_release_a_subagent_once_its_pull_request_merges(
    tmp_path: Path,
) -> None:
    """A finished subagent wakes its SME on its launch's issue; its merge releases it."""
    origin = _origin(tmp_path)
    config = _config(tmp_path)
    _app_key(tmp_path / "key.pem")
    assert config.github is not None
    repo = RepoRef.parse(REPO)
    woken: list[Event] = []

    async def sink(events: Sequence[Event]) -> None:
        """Collect each wake the pool delivers.

        Args:
            events: The events.
        """
        woken.extend(events)

    launcher = ScriptedSubagentLauncher()
    launchers = LauncherInputs(
        RuntimeConfig(model=Model.OPUS.value, auth_mode=AuthMode.API_KEY),
        _credentials(),
        parse_manifest(MANIFEST),
        InMemoryAuditSink(),
    )
    with respx.mock(base_url="https://api.github.com", assert_all_called=False) as github:
        _installation(github)
        async with httpx.AsyncClient() as http:
            app = github_app(config.github, http, None)
            launches = SubagentLaunches()
            subagents = LocalSubagents(
                _launching(launcher), launchers, ScriptedVerifier(), sink, launches=launches
            )
            clone = _cloning(origin)(repo, tmp_path / "clone", app, GitIdentity("t", "t@t"))
            forge = GitHubForge(repo, app, client=http)
            pool = await subagents.pool(CORE, repo, clone, tmp_path / "worktrees", forge)
            launch = SubagentLaunch(issue=IssueKey("OMNI-1"), origins=("ask-1",))
            launches.launched(CORE, repo.full_name.upper(), "omni-1", launch)
            pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
            report = await pool.wait("omni-1")
            assert report.worktree is not None
            github.get("/repos/WebbPulse/Omnissiah/pulls/7").respond(
                200, json=_merged_pull(7, report.worktree.branch)
            )
            merged = Event(
                event_id="merged-7",
                agent_id=CORE,
                reason=WakeReason.PR_MERGED,
                occurred_at=NOW,
                subject="merged",
                source=source_of(repo),
                pull_request=7,
            )
            await subagents.release_merged([merged])
            assert pool.reports == ()
            assert not report.worktree.path.exists()
            await subagents.close()
    (finished,) = woken
    assert finished.reason is WakeReason.SUBAGENT_FINISHED
    assert finished.issue == IssueKey("OMNI-1")
    assert launches.take([finished.event_id]) == (launch,)
    assert launches.take([finished.event_id]) == ()


def _merged_pull(number: int, head_ref: str) -> dict[str, object]:
    """Build a merged pull request payload.

    Args:
        number: Its number.
        head_ref: The branch it merged from.

    Returns:
        The payload.
    """
    repo = {"id": 1}
    return {
        "number": number,
        "title": "OMNI-1: Subagent work",
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "state": "closed",
        "merged_at": NOW.isoformat(),
        "user": BOT_USER,
        "head": {"ref": head_ref, "sha": "a" * 40, "repo": repo},
        "base": {"ref": "staging", "repo": repo},
    }


async def test_a_minted_github_token_is_masked_from_tool_writes(tmp_path: Path) -> None:
    """A token the GitHub poller minted never reaches the tracker through an SME's comment."""
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    tracker.add_issue(_issue(1))
    polled = anyio.Event()
    with respx.mock(base_url="https://api.github.com", assert_all_called=False) as github:
        _installed(github, "WebbPulse/Omnissiah")
        github.get("/repos/WebbPulse/Omnissiah/installation").respond(200, json={"id": 42})
        github.post("/app/installations/42/access_tokens").respond(
            201, json={"token": MINTED, "expires_at": "2099-01-01T00:00:00Z"}
        )

        def pulls(_request: httpx.Request) -> httpx.Response:
            """Serve no open pull requests and note that GitHub was polled.

            Returns:
                An empty page.
            """
            polled.set()
            return httpx.Response(200, json=[])

        github.get("/repos/WebbPulse/Omnissiah/pulls").mock(side_effect=pulls)
        github.get("/users/omnissiah[bot]").respond(200, json=BOT_USER)
        async with AsyncExitStack() as stack:
            supervisor, runtime_inputs = await _assembled(tmp_path, tracker, stack)
            _app_key(tmp_path / "key.pem")
            async with anyio.create_task_group() as group:
                group.start_soon(supervisor.run)
                with anyio.fail_after(10):
                    await polled.wait()
                supervisor.stop()
            body = f"debug: token={MINTED}"
            await _call(runtime_inputs.tools, "comment_on_issue", issue="OMNI-1", body=body)
    (comment,) = tracker.comments[IssueKey("OMNI-1")]
    assert MINTED not in comment.body
    assert "[REDACTED]" in comment.body


def _layout(tmp_path: Path) -> SandboxLayout:
    """Lay out a check run's throwaway directories under a test directory.

    Args:
        tmp_path: The directory to lay them out in.

    Returns:
        The layout.
    """
    root = tmp_path / "run"
    return SandboxLayout(root, root / "home", root / "tmp", root / "cache")


def test_check_sandbox_hides_the_key_and_data_dir_on_linux(tmp_path: Path) -> None:
    """Bubblewrap masks the GitHub App key file and the data directory from checks."""
    config = _config(tmp_path)
    config.data_dir.mkdir(parents=True)
    assert config.github is not None
    key = config.github.private_key_file.resolve()
    data_dir = config.data_dir.resolve()
    worktree = tmp_path / "worktree"

    sandbox = check_sandbox(config, {"HOME": str(tmp_path / "home")}, "Linux")

    assert isinstance(sandbox, BubblewrapSandbox)
    assert {key, data_dir} <= set(sandbox.policy.denied_paths)
    argv = sandbox.wrap(["true"], worktree=worktree, directory=worktree, layout=_layout(tmp_path))
    assert ("--ro-bind", "/dev/null", str(key)) in zip(argv, argv[1:], argv[2:], strict=False)
    assert ("--tmpfs", str(data_dir)) in pairwise(argv)


def test_check_sandbox_hides_the_key_and_data_dir_on_macos(tmp_path: Path) -> None:
    """Seatbelt denies checks any read or write of the key file and the data directory."""
    config = _config(tmp_path)
    assert config.github is not None
    key = config.github.private_key_file.resolve()
    data_dir = config.data_dir.resolve()

    sandbox = check_sandbox(config, {"HOME": str(tmp_path / "home")}, "Darwin")

    assert isinstance(sandbox, SeatbeltSandbox)
    profile = sandbox.profile(tmp_path / "worktree", _layout(tmp_path))
    denials = [line for line in profile.splitlines() if line.startswith("(deny file-")]
    for path in (key, data_dir):
        assert any(f'(subpath "{path}")' in line for line in denials if "read" in line)
        assert any(f'(subpath "{path}")' in line for line in denials if "write" in line)


async def test_build_pollers_for_linear_and_github(tmp_path: Path) -> None:
    """A Linear tracker gets the Linear loop, and a configured App adds the GitHub poller."""
    config = _config(tmp_path, "linear")
    store = SqliteRegistryStore(config.data_dir)
    await store.apply([SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE))])
    async with AsyncExitStack() as stack:
        http = await stack.enter_async_context(httpx.AsyncClient())
        linear = LinearClient(Secret("t"), http=http)
        inputs = PollerInputs(
            config,
            parse_manifest(MANIFEST),
            store,
            InMemoryLockQueue(ManualClock(NOW)),
            _credentials(),
            linear,
            http,
        )
        pollers = await build_pollers(inputs, stack)
    assert len(pollers) == 2
    assert all(poller.interval >= timedelta(0) for poller in pollers)
    store.close()


def _linear_answer(request: httpx.Request) -> httpx.Response:
    """Answer the Linear poller with one stop pressed in a session the app owns.

    Args:
        request: The GraphQL request.

    Returns:
        The response for its operation.
    """
    stamp = datetime.now(UTC).isoformat()
    person = {"id": "user-1", "displayName": "Operator", "app": False}
    session: dict[str, object] = {
        "id": "session-1",
        "createdAt": stamp,
        "updatedAt": stamp,
        "appUser": {"id": BOT.actor_id},
        "creator": person,
        "comment": None,
        "issue": {
            "id": "issue-1",
            "identifier": "OMNI-1",
            "title": "t",
            "description": "",
            "url": "",
            "state": {"name": "Todo", "type": "unstarted"},
            "assignee": None,
            "delegate": {"id": BOT.actor_id, "displayName": BOT.name, "app": True},
            "labels": {"nodes": []},
            "project": {"id": "OMNI"},
            "parent": None,
        },
    }
    stop: dict[str, object] = {
        "id": "activity-stop",
        "createdAt": stamp,
        "signal": "stop",
        "user": person,
        "content": {"body": ""},
        "agentSession": session,
    }
    nodes: dict[str, tuple[str, list[dict[str, object]]]] = {
        "UpdatedAgentSessions": ("agentSessions", []),
        "PromptActivities": ("agentActivities", [stop]),
        "Issues": ("issues", []),
        "UpdatedIssues": ("issues", []),
        "NewComments": ("comments", []),
    }
    operation = json.loads(request.content)["operationName"]
    if operation == "Viewer":
        viewer = {"id": BOT.actor_id, "displayName": BOT.name, "app": True, "url": None}
        return httpx.Response(200, json={"data": {"viewer": viewer}})
    field, found = nodes[operation]
    page = {"nodes": found, "pageInfo": {"hasNextPage": False, "endCursor": None}}
    return httpx.Response(200, json={"data": {field: page}})


async def test_build_pollers_stops_a_running_turn_when_linear_reports_a_stop(
    tmp_path: Path,
) -> None:
    """A stop on a polled Linear page signals the running turn before it is enqueued."""
    config = _config(tmp_path, "linear")
    store = SqliteRegistryStore(config.data_dir)
    await store.apply([SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE))])
    queue = InMemoryLockQueue(ManualClock(NOW))
    board = StopBoard()
    with respx.mock(assert_all_called=False) as linear:
        linear.post(LINEAR_GRAPHQL).mock(side_effect=_linear_answer)
        async with AsyncExitStack() as stack:
            http = await stack.enter_async_context(httpx.AsyncClient())
            client = LinearClient(Secret("t"), http=http)
            inputs = PollerInputs(
                config, parse_manifest(MANIFEST), store, queue, _credentials(), client, http
            )
            inputs = replace(inputs, stop=board)
            (poller, *_) = await build_pollers(inputs, stack)
            assert isinstance(poller, PollLoop)
            running = asyncio.ensure_future(board.stopped(CORE))
            await asyncio.sleep(0)
            await poller.poll_once()
            await asyncio.wait_for(running, 1)
    lease = await queue.claim("test", timedelta(minutes=1))
    assert lease is not None
    assert [event.reason for event in lease.wake.events] == [WakeReason.STOP]
    store.close()


@dataclass
class UnscopedLinear:
    """A Linear API with an issue outside every scope, delegated and then replied to."""

    comments: list[dict[str, object]] = field(default_factory=list[dict[str, object]])

    def issue(self) -> dict[str, object]:
        """Build the unscoped issue's node.

        Returns:
            The node of WEB-1, in a project no scope routes.
        """
        return {
            "id": "issue-web-1",
            "identifier": "WEB-1",
            "title": "t",
            "description": "",
            "url": "",
            "state": {"name": "Todo", "type": "unstarted"},
            "assignee": None,
            "delegate": {"id": BOT.actor_id, "displayName": BOT.name, "app": True},
            "labels": {"nodes": []},
            "project": {"id": "WEB"},
            "parent": None,
        }

    def reply(self) -> None:
        """Have a human reply on the issue with a plain comment."""
        self.comments.append(
            {
                "id": "comment-1",
                "body": "Any news?",
                "createdAt": datetime.now(UTC).isoformat(),
                "parent": None,
                "user": {"id": "user-1", "displayName": "Operator", "app": False},
                "botActor": None,
                "externalUser": None,
                "agentSession": None,
                "issue": self.issue(),
            }
        )

    def answer(self, request: httpx.Request) -> httpx.Response:
        """Answer the Linear poller.

        Args:
            request: The GraphQL request.

        Returns:
            The response for its operation.
        """
        stamp = datetime.now(UTC).isoformat()
        person = {"id": "user-1", "displayName": "Operator", "app": False}
        session: dict[str, object] = {
            "id": "session-1",
            "createdAt": stamp,
            "updatedAt": stamp,
            "appUser": {"id": BOT.actor_id},
            "creator": person,
            "comment": None,
            "issue": self.issue(),
        }
        sessions = [] if self.comments else [session]
        nodes: dict[str, tuple[str, list[dict[str, object]]]] = {
            "UpdatedAgentSessions": ("agentSessions", sessions),
            "PromptActivities": ("agentActivities", []),
            "Issues": ("issues", []),
            "UpdatedIssues": ("issues", []),
            "NewComments": ("comments", self.comments),
        }
        operation = json.loads(request.content)["operationName"]
        if operation == "Viewer":
            viewer = {"id": BOT.actor_id, "displayName": BOT.name, "app": True, "url": None}
            return httpx.Response(200, json={"data": {"viewer": viewer}})
        name, found = nodes[operation]
        page = {"nodes": found, "pageInfo": {"hasNextPage": False, "endCursor": None}}
        return httpx.Response(200, json={"data": {name: page}})


async def test_build_pollers_records_a_linear_summons_and_routes_its_follow_up(
    tmp_path: Path,
) -> None:
    """A delegation outside every scope is recorded for the ad-hoc SME, which gets replies."""
    config = _config(tmp_path, "linear")
    store = SqliteRegistryStore(config.data_dir)
    await store.apply([SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE))])
    ledger = SqliteSummonsLedger(config.data_dir)
    queue = InMemoryLockQueue(ManualClock(NOW))
    upstream = UnscopedLinear()
    with respx.mock(assert_all_called=False) as linear:
        linear.post(LINEAR_GRAPHQL).mock(side_effect=upstream.answer)
        async with AsyncExitStack() as stack:
            http = await stack.enter_async_context(httpx.AsyncClient())
            client = LinearClient(Secret("t"), http=http)
            inputs = PollerInputs(
                config, parse_manifest(MANIFEST), store, queue, _credentials(), client, http
            )
            inputs = replace(inputs, ledger=ledger)
            (poller, *_) = await build_pollers(inputs, stack)
            assert isinstance(poller, PollLoop)
            await poller.poll_once()
            summoned = await queue.claim("test", timedelta(minutes=1))
            assert summoned is not None
            await queue.complete(summoned)
            upstream.reply()
            await poller.poll_once()
    followed = await queue.claim("test", timedelta(minutes=1))
    assert summoned.wake.agent_id == ADHOC_AGENT_ID
    assert [e.reason for e in summoned.wake.events] == [WakeReason.DELEGATION]
    assert await ledger.summoned(ADHOC_AGENT_ID) == {IssueKey("WEB-1")}
    assert followed is not None
    assert followed.wake.agent_id == ADHOC_AGENT_ID
    assert [(e.reason, e.issue) for e in followed.wake.events] == [
        (WakeReason.COMMENT, IssueKey("WEB-1"))
    ]
    ledger.close()
    store.close()


STANDUPLESS_API = "https://api.standupless.dev"
STANDUPLESS_WS = "/api/workspaces/ws-1"


@dataclass
class UnscopedStandupless:
    """A Standupless workspace with an issue outside every scope, delegated, then replied to.

    Attributes:
        delegated: Whether the issue is delegated to the bot yet.
        comments: The comments on the issue.
    """

    delegated: bool = False
    comments: list[dict[str, object]] = field(default_factory=list[dict[str, object]])

    def issue(self) -> dict[str, object]:
        """Build the unscoped issue's row.

        Returns:
            The row of WEB-1, in no project any scope routes.
        """
        return {
            "id": "issue-web-1",
            "key": "WEB-1",
            "title": "t",
            "team_id": "team-web",
            "status_id": "st-todo",
            "body": "",
            "label_ids": [],
            "assignee_id": None,
            "delegate_id": BOT.actor_id if self.delegated else None,
            "project_id": None,
            "parent_key": None,
            "updated_at": datetime.now(UTC).isoformat(),
        }

    def delegate(self) -> None:
        """Delegate the issue to the bot."""
        self.delegated = True

    def reply(self) -> None:
        """Have a person comment on the issue."""
        self.comments.append(
            {
                "comment_id": "comment-1",
                "issue_id": "issue-web-1",
                "body": "Any news?",
                "parent_comment_id": None,
                "author_id": "user-1",
                "author": {"user_id": "user-1", "display_name": "Operator"},
                "mentions": [],
                "created_at": datetime.now(UTC).isoformat(),
            }
        )

    def issues(self, request: httpx.Request) -> httpx.Response:
        """Answer an issue list read.

        Args:
            request: The request.

        Returns:
            The open issues, all of them changed.
        """
        del request
        body = {
            "issues": [self.issue()],
            "removed_ids": [],
            "resync_required": False,
            "synced_at": datetime.now(UTC).isoformat(),
            "next_cursor": None,
        }
        return httpx.Response(200, json=body)

    def activity(self, request: httpx.Request) -> httpx.Response:
        """Answer the issue's activity read.

        Args:
            request: The request.

        Returns:
            The delegation by a person.
        """
        del request
        row = {
            "activity_id": "activity-1",
            "actor_id": "user-1",
            "actor_kind": "user",
            "created_at": datetime.now(UTC).isoformat(),
            "field": "delegate_id",
            "from": None,
            "to": BOT.actor_id,
            "kind": "field_changed",
        }
        return httpx.Response(200, json={"activity": [row], "next_cursor": None})

    def comment_page(self, request: httpx.Request) -> httpx.Response:
        """Answer the issue's comment read.

        Args:
            request: The request.

        Returns:
            The comments.
        """
        del request
        return httpx.Response(200, json={"comments": self.comments, "next_cursor": None})

    def mock(self, api: respx.MockRouter) -> None:
        """Route the workspace's reads to this fake.

        Args:
            api: The mock router.
        """
        statuses = [{"id": "st-todo", "name": "Todo", "category": "unstarted", "position": 1}]
        api.get(STANDUPLESS_WS).respond(json={"id": "ws-1", "slug": "acme", "name": "Acme"})
        api.get("/api/users/me").respond(json={"id": BOT.actor_id, "display_name": BOT.name})
        api.get(f"{STANDUPLESS_WS}/teams/team-web/statuses").respond(json={"statuses": statuses})
        api.get(f"{STANDUPLESS_WS}/teams/team-web/labels").respond(json={"labels": []})
        api.get(f"{STANDUPLESS_WS}/members").respond(
            json={"members": [{"user_id": "user-1", "display_name": "Operator"}]}
        )
        api.get(f"{STANDUPLESS_WS}/inbox").respond(json={"notifications": [], "next_cursor": None})
        api.get(f"{STANDUPLESS_WS}/agent-sessions").respond(json={"items": [], "next_cursor": None})
        api.get(f"{STANDUPLESS_WS}/issues").mock(side_effect=self.issues)
        api.get(f"{STANDUPLESS_WS}/issues/issue-web-1/activity").mock(side_effect=self.activity)
        api.get(f"{STANDUPLESS_WS}/issues/issue-web-1/comments").mock(side_effect=self.comment_page)


async def test_build_pollers_records_a_standupless_summons_and_routes_its_follow_up(
    tmp_path: Path,
) -> None:
    """A Standupless delegation outside every scope is recorded for the ad-hoc SME's replies."""
    config = _config(tmp_path)
    store = SqliteRegistryStore(config.data_dir)
    await store.apply([SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE))])
    ledger = SqliteSummonsLedger(config.data_dir)
    queue = InMemoryLockQueue(ManualClock(NOW))
    upstream = UnscopedStandupless()
    with respx.mock(base_url=STANDUPLESS_API, assert_all_called=False) as api:
        upstream.mock(api)
        async with AsyncExitStack() as stack:
            http = await stack.enter_async_context(httpx.AsyncClient())
            inputs = PollerInputs(
                config, parse_manifest(MANIFEST), store, queue, _credentials(), None, http
            )
            inputs = replace(inputs, ledger=ledger)
            (poller, *_) = await build_pollers(inputs, stack)
            assert isinstance(poller, PollLoop)
            await poller.poll_once()
            upstream.delegate()
            await poller.poll_once()
            summoned = await queue.claim("test", timedelta(minutes=1))
            assert summoned is not None
            await queue.complete(summoned)
            upstream.reply()
            await poller.poll_once()
    followed = await queue.claim("test", timedelta(minutes=1))
    assert summoned.wake.agent_id == ADHOC_AGENT_ID
    assert [(e.reason, e.actor) for e in summoned.wake.events] == [
        (WakeReason.DELEGATION, Actor("user-1", "Operator", ActorKind.HUMAN))
    ]
    assert await ledger.summoned(ADHOC_AGENT_ID) == {IssueKey("WEB-1")}
    assert followed is not None
    assert followed.wake.agent_id == ADHOC_AGENT_ID
    assert [(e.reason, e.issue) for e in followed.wake.events] == [
        (WakeReason.COMMENT, IssueKey("WEB-1"))
    ]
    ledger.close()
    store.close()


async def test_open_tracker_needs_a_linear_token(tmp_path: Path) -> None:
    """A Linear tracker with no token refuses to start; Standupless opens without a call."""
    async with AsyncExitStack() as stack:
        with pytest.raises(UpError, match="no Linear token"):
            await open_tracker(_config(tmp_path, "linear"), _credentials(""), stack)
        standupless_dir = tmp_path / "standupless"
        standupless_dir.mkdir()
        tracker, client = await open_tracker(_config(standupless_dir), _credentials(), stack)
        assert client is None
        assert tracker is not None


LINEAR_GRAPHQL = "https://api.linear.app/graphql"
LINEAR_OAUTH = "https://api.linear.app/oauth/token"
LINEAR_CLIENT_SECRET = "linear-client-secret-value"  # noqa: S105
LINEAR_MINTED = ("lin_oauth_first_minted", "lin_oauth_second_minted")
LINEAR_VIEWER = {"data": {"viewer": {"id": "app-1", "displayName": "Omnissiah", "app": True}}}


def _linear_app_config(tmp_path: Path) -> LocalConfig:
    """Write and load a Linear config that mints its own app-actor token.

    Args:
        tmp_path: The directory to write into.

    Returns:
        The loaded config.
    """
    _config(tmp_path, "linear")
    path = tmp_path / "config.toml"
    path.write_text(path.read_text().replace('workspace_id = "ws-1"', 'linear_auth = "app"'))
    return load_config(path, {})


def _linear_app_credentials(**environ: str) -> KeychainCredentials:
    """Build the Linear client secret's provider over the variables given.

    Args:
        environ: The process environment.

    Returns:
        The provider, reading `LINEAR_CLIENT_SECRET` as an app-mode config names it.
    """
    return KeychainCredentials(
        AuthMode.API_KEY,
        InMemoryKeychain(),
        "omnissiah",
        "linear-client-secret",
        "LINEAR_CLIENT_SECRET",
        environ,
    )


async def test_open_tracker_mints_the_linear_app_actor_token(tmp_path: Path) -> None:
    """App mode mints from the client ID and secret, acts as the app actor and redacts all."""
    redactor = Redactor([])
    credentials = _linear_app_credentials(
        LINEAR_CLIENT_ID="client-1", LINEAR_CLIENT_SECRET=LINEAR_CLIENT_SECRET
    )
    with respx.mock(assert_all_called=True) as linear:
        mint = linear.post(LINEAR_OAUTH).mock(
            side_effect=[
                httpx.Response(200, json={"access_token": token}) for token in LINEAR_MINTED
            ]
        )
        api = linear.post(LINEAR_GRAPHQL).mock(
            side_effect=[httpx.Response(401), httpx.Response(200, json=LINEAR_VIEWER)]
        )
        async with AsyncExitStack() as stack:
            tracker, client = await open_tracker(
                _linear_app_config(tmp_path), credentials, stack, redactor
            )
            assert mint.call_count == 1
            me = await tracker.whoami()
    assert client is not None
    assert me.kind is ActorKind.APP
    assert mint.call_count == 2
    assert api.calls.last.request.headers["Authorization"] == f"Bearer {LINEAR_MINTED[1]}"
    scrubbed = redactor.scrub(" ".join(LINEAR_MINTED))
    assert not any(token in scrubbed for token in LINEAR_MINTED)


async def test_open_tracker_in_linear_app_mode_needs_the_client_id(tmp_path: Path) -> None:
    """App mode refuses to start without a client ID, naming no secret."""
    credentials = _linear_app_credentials(LINEAR_CLIENT_SECRET=LINEAR_CLIENT_SECRET)
    async with AsyncExitStack() as stack:
        with pytest.raises(UpError, match="no Linear client ID and secret") as raised:
            await open_tracker(_linear_app_config(tmp_path), credentials, stack)
    assert LINEAR_CLIENT_SECRET not in str(raised.value)


async def test_open_tracker_reports_a_refused_linear_grant_without_the_secret(
    tmp_path: Path,
) -> None:
    """A refused grant stops `up` with Linear's error code and never the secret."""
    credentials = _linear_app_credentials(
        LINEAR_CLIENT_ID="client-1", LINEAR_CLIENT_SECRET=LINEAR_CLIENT_SECRET
    )
    with respx.mock() as linear:
        linear.post(LINEAR_OAUTH).respond(401, json={"error": "invalid_client"})
        async with AsyncExitStack() as stack:
            with pytest.raises(UpError, match="invalid_client") as raised:
                await open_tracker(_linear_app_config(tmp_path), credentials, stack)
    assert LINEAR_CLIENT_SECRET not in str(raised.value)


def test_agent_identity_problem_names_the_keychain_entry_for_a_person(tmp_path: Path) -> None:
    """A config that requires an agent refuses a person's key and says where the key goes."""
    config = _config(tmp_path)
    required = replace(config, tracker=replace(config.tracker, require_agent=True))
    problem = agent_identity_problem(required, PERSON)
    assert problem is not None
    assert "acts as 'tyler' (user-1), a human member" in problem
    assert f"omnissiah/{config.tracker.keychain_account}" in problem
    assert config.tracker.credential_env in problem
    assert agent_identity_problem(required, BOT) is None
    assert agent_identity_problem(config, PERSON) is None


async def test_up_refuses_a_person_key_when_an_agent_is_required(tmp_path: Path) -> None:
    """`up` stops before polling when the config requires an agent and the key is a person's."""
    config = _config(tmp_path)
    required = replace(config, tracker=replace(config.tracker, require_agent=True))
    tracker = InMemoryTracker(PERSON)

    async def opener(
        _config: LocalConfig,
        _token: KeychainCredentials,
        _stack: AsyncExitStack,
        _redactor: Redactor,
    ) -> tuple[Tracker, LinearClient | None]:
        """Hand over the in-memory tracker.

        Returns:
            The tracker, and no Linear client.
        """
        return tracker, None

    inputs = UpInputs(
        config=required,
        manifest=parse_manifest(MANIFEST),
        claude=_credentials(),
        tracker_token=_credentials(),
        redactor=Redactor(["t"]),
        runtime_factory=lambda runtime: ScriptedRuntime(runtime.config, runtime.credentials),
        tracker_opener=opener,
    )
    async with AsyncExitStack() as stack:
        with pytest.raises(UpError, match=r"tracker\.require_agent"):
            await assemble(inputs, stack)


async def test_run_up_refuses_an_unsupported_traces_exporter(tmp_path: Path) -> None:
    """`run_up` fails before opening anything when the traces exporter is unknown."""
    config = _config(tmp_path)
    with pytest.raises(UpError, match="'jaeger' is not supported"):
        await run_up(config, {"OMNISSIAH_TRACES_EXPORTER": "jaeger"}, InMemoryKeychain(), echo=None)
    assert not (config.data_dir / "logs").exists()


async def test_run_up_refuses_without_a_claude_credential(tmp_path: Path) -> None:
    """`run_up` fails before opening anything when no Claude credential is found."""
    config = _config(tmp_path)
    with pytest.raises(UpError, match="no Claude credential"):
        await run_up(config, {}, InMemoryKeychain(), echo=None)
    assert not config.data_dir.exists()


STARTED = Status("In Progress", StatusCategory.STARTED)
OTHER = Actor("user-1", "someone")
INITIATIVE = AgentId("initiative-PLAT")


def _issue(
    number: int,
    status: Status = STARTED,
    *,
    assignee: Actor | None = BOT,
    delegate: Actor | None = None,
) -> Issue:
    """Build an issue in the core SME's project.

    Args:
        number: Its number in the OMNI team.
        status: Its status.
        assignee: Who it is assigned to.
        delegate: The app it is delegated to.

    Returns:
        The issue.
    """
    return Issue(
        key=IssueKey(f"OMNI-{number}"),
        title="work",
        status=status,
        assignee=assignee,
        delegate=delegate,
        project_id="OMNI",
    )


async def _open_work(tmp_path: Path, *issues: Issue) -> dict[AgentId, bool]:
    """Run the tracker open-work check for a project SME and its initiative.

    Args:
        tmp_path: The data directory.
        *issues: The tracker's issues.

    Returns:
        Each SME's answer.
    """
    store = SqliteRegistryStore(tmp_path)
    await store.apply(
        [
            SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE)),
            SmeChange(
                kind=ChangeKind.CREATED,
                after=_sme(INITIATIVE, TrackerScopeKind.INITIATIVE, children=(CORE,)),
            ),
        ]
    )
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    for issue in issues:
        tracker.add_issue(issue)
    check = tracker_open_work(tracker, store)
    answers = {agent_id: await check(agent_id) for agent_id in (CORE, INITIATIVE)}
    store.close()
    return answers


async def test_open_work_is_started_work_held_by_omnissiah(tmp_path: Path) -> None:
    """A started issue assigned or delegated to Omnissiah is the project SME's open work."""
    assert await _open_work(tmp_path, _issue(1)) == {CORE: True, INITIATIVE: False}
    delegated = _issue(2, assignee=OTHER, delegate=BOT)
    assert (await _open_work(tmp_path, delegated))[CORE]


@pytest.mark.parametrize(
    "issue",
    [
        _issue(1, assignee=None),
        _issue(1, assignee=OTHER),
        _issue(1, Status("Todo", StatusCategory.UNSTARTED)),
        _issue(1, Status("Done", StatusCategory.COMPLETED)),
    ],
)
async def test_open_work_ignores_unheld_or_unstarted_issues(tmp_path: Path, issue: Issue) -> None:
    """Unassigned, someone else's, unstarted or finished issues leave no open work."""
    assert await _open_work(tmp_path, issue) == {CORE: False, INITIATIVE: False}


class StopAfterTurn:
    """A `Runtime` that runs one scripted turn and then stops the supervisor."""

    def __init__(self, inner: Runtime) -> None:
        """Wrap a runtime.

        Args:
            inner: The runtime that runs the turn.
        """
        self._inner = inner
        self.stop: list[Supervisor] = []

    async def preflight(self) -> RuntimeStatus:
        """Check the inner runtime.

        Returns:
            The inner runtime's status.
        """
        return await self._inner.preflight()

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Run the turn, then ask the supervisor to stop.

        Args:
            wake: The wake to handle.
            session: The session to resume, or None to start one.

        Returns:
            The inner runtime's result.
        """
        result = await self._inner.run_turn(wake, session)
        for supervisor in self.stop:
            supervisor.stop()
        return result


OFFLINE_CONFIG = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "standupless"
workspace_id = "ws-1"
api_url = "http://127.0.0.1:9"
"""


async def _pending_after_one_turn(
    tmp_path: Path, assignee: Actor | None, config_text: str = OFFLINE_CONFIG
) -> list[QueueEntry]:
    """Run `omnissiah up` wiring for one turn of the core SME over one started issue.

    Args:
        tmp_path: The directory to write the config and data into.
        assignee: Who the started issue is assigned to.
        config_text: The local config file's text.

    Returns:
        The queue's agents with a pending wake once the supervisor has stopped.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(config_text)
    config = load_config(path, {})
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    tracker.add_issue(_issue(1, assignee=assignee))
    runtimes: list[StopAfterTurn] = []

    async def opener(
        _config: LocalConfig,
        _token: KeychainCredentials,
        _stack: AsyncExitStack,
        _redactor: Redactor,
    ) -> tuple[Tracker, LinearClient | None]:
        """Hand over the in-memory tracker.

        Returns:
            The tracker, and no Linear client.
        """
        return tracker, None

    def factory(inputs: RuntimeInputs) -> Runtime:
        """Run one scripted turn, then stop.

        Args:
            inputs: What the runtime is built from.

        Returns:
            The runtime.
        """
        runtime = StopAfterTurn(ScriptedRuntime(inputs.config, inputs.credentials))
        runtimes.append(runtime)
        return runtime

    config.data_dir.mkdir(parents=True)
    seed = SqliteLockQueue(config.data_dir)
    await seed.enqueue(Wake(agent_id=CORE, events=(control.manual_event(CORE, NOW),)))
    seed.close()
    inputs = UpInputs(
        config=config,
        manifest=parse_manifest(MANIFEST),
        claude=_credentials(),
        tracker_token=_credentials(),
        redactor=Redactor(["t"]),
        runtime_factory=factory,
        tracker_opener=opener,
    )
    async with AsyncExitStack() as stack:
        supervisor = await assemble(inputs, stack)
        (runtime,) = runtimes
        runtime.stop.append(supervisor)
        await supervisor.run()
    queue = SqliteLockQueue(config.data_dir)
    pending = [entry for entry in await queue.snapshot() if entry.pending_events]
    queue.close()
    return pending


async def test_up_rewakes_an_sme_left_with_open_work(tmp_path: Path) -> None:
    """A turn that leaves started work on Omnissiah gets a re-wake an hour out."""
    started = datetime.now(UTC)
    (entry,) = await _pending_after_one_turn(tmp_path, BOT)
    assert entry.agent_id == CORE
    assert entry.not_before is not None
    assert timedelta(minutes=59) <= entry.not_before - started <= timedelta(hours=1, minutes=2)


async def test_up_leaves_an_sme_without_open_work_asleep(tmp_path: Path) -> None:
    """A turn that leaves no work held by Omnissiah queues no re-wake."""
    assert await _pending_after_one_turn(tmp_path, None) == []


async def test_up_claims_nothing_once_the_daily_budget_is_exhausted(tmp_path: Path) -> None:
    """A daily budget too small for one turn leaves the queued wake unclaimed."""
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text("daily_budget_usd = 1\n" + OFFLINE_CONFIG)
    config = load_config(path, {})
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    runtimes: list[ScriptedRuntime] = []

    async def opener(
        _config: LocalConfig,
        _token: KeychainCredentials,
        _stack: AsyncExitStack,
        _redactor: Redactor,
    ) -> tuple[Tracker, LinearClient | None]:
        """Hand over the in-memory tracker.

        Returns:
            The tracker, and no Linear client.
        """
        return tracker, None

    def factory(inputs: RuntimeInputs) -> Runtime:
        """Run turns on a scripted runtime the test can inspect.

        Args:
            inputs: What the runtime is built from.

        Returns:
            The runtime.
        """
        runtime = ScriptedRuntime(inputs.config, inputs.credentials)
        runtimes.append(runtime)
        return runtime

    config.data_dir.mkdir(parents=True)
    seed = SqliteLockQueue(config.data_dir)
    await seed.enqueue(Wake(agent_id=CORE, events=(control.manual_event(CORE, NOW),)))
    seed.close()
    inputs = UpInputs(
        config=config,
        manifest=parse_manifest(MANIFEST),
        claude=_credentials(),
        tracker_token=_credentials(),
        redactor=Redactor(["t"]),
        runtime_factory=factory,
        tracker_opener=opener,
    )
    async with AsyncExitStack() as stack:
        supervisor = await assemble(inputs, stack)
        with anyio.fail_after(10):
            async with anyio.create_task_group() as group:
                group.start_soon(supervisor.run)
                for _ in range(1000):
                    if supervisor.budget_exhausted:
                        break
                    await anyio.sleep(0.01)
                supervisor.stop()
    assert supervisor.budget_exhausted
    (runtime,) = runtimes
    assert runtime.turns == []
    queue = SqliteLockQueue(config.data_dir)
    pending = [entry.agent_id for entry in await queue.snapshot() if entry.pending_events]
    queue.close()
    assert pending == [CORE]


GITHUB_OFFLINE_CONFIG = (
    OFFLINE_CONFIG
    + """
[github]
app_id = "1"
app_slug = "omnissiah"
private_key_file = "key.pem"
"""
)


async def test_up_rewakes_an_sme_whose_own_pull_request_is_open(tmp_path: Path) -> None:
    """With no tracker work, an open pull request the App opened for the SME re-wakes it."""
    _app_key(tmp_path / "key.pem")
    base = "/repos/WebbPulse/Omnissiah"
    pull = {
        "number": 5,
        "state": "open",
        "user": {"login": "omnissiah[bot]", "id": 7, "type": "Bot"},
        "head": {"ref": "tw/x", "sha": "a" * 40, "repo": {"id": 1}},
        "base": {"ref": "staging", "sha": "c" * 40, "repo": {"id": 1}},
    }

    def open_pulls(request: httpx.Request) -> httpx.Response:
        """Serve the open pull request to the open-work check, and fail the poller's list.

        Args:
            request: The list request.

        Returns:
            The pull request for an unsorted listing, otherwise a server error.
        """
        if "sort" in request.url.params:
            return httpx.Response(502, json={"message": "not under test"})
        return httpx.Response(200, json=[pull])

    started = datetime.now(UTC)
    with respx.mock(base_url="https://api.github.com", assert_all_called=False) as github:
        github.get(f"{base}/installation").respond(200, json={"id": 42})
        github.post("/app/installations/42/access_tokens").respond(
            201, json={"token": "minted", "expires_at": "2099-01-01T00:00:00Z"}
        )
        github.get(f"{base}/pulls").mock(side_effect=open_pulls)
        files = github.get(f"{base}/pulls/5/files").respond(200, json=[{"filename": "x.py"}])
        (entry,) = await _pending_after_one_turn(tmp_path, None, GITHUB_OFFLINE_CONFIG)
    assert files.called
    assert entry.agent_id == CORE
    assert entry.not_before is not None
    assert timedelta(minutes=59) <= entry.not_before - started <= timedelta(hours=1, minutes=2)


async def test_up_counts_each_claimed_wake_against_the_hourly_cap(tmp_path: Path) -> None:
    """The supervisor's claim of an upstream wake is persisted in the traffic store."""
    started = datetime.now(UTC)
    await _pending_after_one_turn(tmp_path, None)
    store = SqliteTrafficStore(tmp_path / "data")
    state = await store.load(CORE)
    store.close()
    assert state.burst_started_at is None
    (claimed,) = state.recent_wakes
    assert started <= claimed <= datetime.now(UTC)


async def test_traffic_policies_take_the_strictest_scope_and_skip_omnissiah(
    tmp_path: Path,
) -> None:
    """An SME on two scopes gets the strictest settings, and Omnissiah's actor is its own."""
    manifest = parse_manifest(
        TWO_SCOPES.replace(
            "    model: claude-opus-5-5\n",
            "    model: claude-opus-5-5\n    traffic: {max_wakes_per_hour: 6}\n",
            1,
        )
    )
    store = SqliteRegistryStore(tmp_path)
    both = replace(_sme(CORE), scope_ids=("omnissiah", "platform"))
    await store.apply([SmeChange(kind=ChangeKind.CREATED, after=both)])
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    resolve = traffic_policies(tracker, store, manifest)
    assert await resolve(CORE) == TrafficPolicy(
        max_wakes_per_hour=6, own_actor_ids=frozenset({BOT.actor_id})
    )
    assert await resolve(AgentId("project-GONE")) == TrafficPolicy(
        own_actor_ids=frozenset({BOT.actor_id})
    )
    store.close()


PLATFORM = AgentId("project-PLAT")
TWO_SCOPES = (
    MANIFEST
    + """\
  - id: platform
    tracker: {kind: project, id: PLAT}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["terraform/**"]
    checks: [pytest]
    autonomy: observe
    model: claude-opus-5-5
"""
)


async def _requesting_turn(
    tmp_path: Path, name: str, **arguments: object
) -> tuple[SqliteLockQueue, SmeToolset]:
    """Run one turn of the core SME that calls a request tool, through `FollowUpRuntime`.

    Args:
        tmp_path: The data directory.
        name: The request tool to call.
        **arguments: The model's arguments.

    Returns:
        The local queue the turn's follow-up enqueued into, and the turn's toolset.
    """
    store = SqliteRegistryStore(tmp_path)
    await store.apply([SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE))])
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_issue(_issue(1))
    overrides = FileAutonomyOverrides(overrides_path(tmp_path))
    manifest = parse_manifest(TWO_SCOPES)
    tools = SmeTools(store, tracker, manifest, InMemoryAuditSink(), overrides)
    queue = SqliteLockQueue(tmp_path)
    config = RuntimeConfig(model="claude-opus-5-5", auth_mode=AuthMode.SUBSCRIPTION)
    inner = ScriptedRuntime(config, StaticCredentialProvider(AuthMode.SUBSCRIPTION, Secret("x")))
    runtime = FollowUpRuntime(inner, tools, queue)
    toolset = await tools(CORE)
    (tool,) = [tool for tool in toolset.tools if tool.name == name]
    await tool.handler(dict(arguments))
    await runtime.run_turn(Wake(agent_id=CORE, events=(control.manual_event(CORE, NOW),)), None)
    store.close()
    return queue, toolset


async def test_a_signoff_request_wakes_the_target_scopes_sme(tmp_path: Path) -> None:
    """A sign-off asked for during a turn wakes the owning scope's SME once the turn ends."""
    queue, _ = await _requesting_turn(
        tmp_path, "request_signoff", scope="platform", issue="OMNI-1", summary="touches infra"
    )
    lease = await queue.claim("worker", timedelta(minutes=1))
    assert lease is not None
    assert lease.agent_id == PLATFORM
    (event,) = lease.wake.events
    assert event.reason is WakeReason.SIGNOFF_REQUESTED
    assert event.issue == IssueKey("OMNI-1")
    assert event.subject == "touches infra"
    queue.close()


async def test_an_advice_request_wakes_the_target_scopes_sme(tmp_path: Path) -> None:
    """A question asked during a turn wakes the owning scope's SME once the turn ends."""
    queue, _ = await _requesting_turn(
        tmp_path, "request_advice", scope="platform", issue="OMNI-1", question="which role?"
    )
    lease = await queue.claim("worker", timedelta(minutes=1))
    assert lease is not None
    assert lease.agent_id == PLATFORM
    (event,) = lease.wake.events
    assert event.reason is WakeReason.ADVICE_REQUESTED
    assert event.subject == "which role?"
    queue.close()


async def test_enqueuing_the_same_requests_twice_wakes_the_target_once(tmp_path: Path) -> None:
    """Delivering a turn's requests again, as a retry would, adds no second wake or event."""
    queue, toolset = await _requesting_turn(
        tmp_path, "request_advice", scope="platform", issue="OMNI-1", question="which role?"
    )
    await lock_queue_sink(queue)(toolset.requests)
    lease = await queue.claim("worker", timedelta(minutes=1))
    assert lease is not None
    assert len(lease.wake.events) == 1
    await queue.complete(lease)
    assert await queue.claim("worker", timedelta(minutes=1)) is None
    queue.close()


async def test_the_hubs_advice_request_wakes_only_the_asked_scope(tmp_path: Path) -> None:
    """The hub asking one scope about another SME's issue wakes the asked SME alone."""
    tools, tracker, store = await _hub_tools(tmp_path, TWO_SCOPES)
    tracker.add_issue(_issue(1))
    queue = SqliteLockQueue(tmp_path)
    config = RuntimeConfig(model="claude-opus-5-5", auth_mode=AuthMode.SUBSCRIPTION)
    inner = ScriptedRuntime(config, StaticCredentialProvider(AuthMode.SUBSCRIPTION, Secret("x")))
    runtime = FollowUpRuntime(inner, tools, queue)
    comment = Event(
        "comment:1", HUB, WakeReason.COMMENT, NOW, actor=PERSON, issue=IssueKey("OMNI-1")
    )
    wake = Wake(HUB, (comment,))
    tools.expect(wake)
    toolset = await tools(HUB)
    asked = await _invoke(
        toolset, "request_advice", scope="platform", issue="OMNI-1", question="which role?"
    )
    assert OUTSIDE not in asked
    await runtime.run_turn(wake, None)
    lease = await queue.claim("worker", timedelta(minutes=1))
    assert lease is not None
    assert lease.agent_id == PLATFORM
    (event,) = lease.wake.events
    assert event.reason is WakeReason.ADVICE_REQUESTED
    assert event.issue == IssueKey("OMNI-1")
    await queue.complete(lease)
    assert await queue.claim("worker", timedelta(minutes=1)) is None
    queue.close()
    store.close()


QA_PASSWORD = "qa-password-never-logged-7"  # noqa: S105
QA_API = "https://api.staging.example.test"
QA_KEY = "alias/qa-identity"
QA_E2E = E2eUserConfig(api_url=QA_API, issuer="https://auth.example.test", audience="qa")


def _qa_created(request: httpx.Request) -> httpx.Response:
    """Answer an e2e user create the way the Standupless route does.

    Args:
        request: The create request.

    Returns:
        A 201 carrying a user id.
    """
    body = json.loads(request.content)
    return httpx.Response(201, json={"user_id": "u-1", "email": body["email"]})


async def test_qa_provisioner_reads_stored_accounts_from_each_store_and_redacts_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Environment and Secrets Manager accounts resolve, with every password registered."""
    stored = json.dumps({"login": "alice@example.test", "password": QA_PASSWORD})
    monkeypatch.setenv("QA_BOB", json.dumps({"login": "bob", "password": "bob-secret-9"}))
    redactor = Redactor()
    aws = AwsClients(secrets=FakeSecretsManager({"staging/qa-alice": stored}), kms=FakeKms())
    accounts = [
        QaAccount("alice", SecretRef(SecretStore.AWS_SECRETS_MANAGER, "staging/qa-alice")),
        QaAccount("bob", SecretRef(SecretStore.ENVIRONMENT, "QA_BOB")),
    ]
    async with httpx.AsyncClient() as http:
        provisioner = qa_provisioner(aws=aws, register=redactor.add, http=http, run_id="s-1")
        async with provisioned_accounts(provisioner, accounts) as credentials:
            assert credentials["alice"].login == "alice@example.test"
            assert credentials["bob"].login == "bob"
    masked = redact_text(f"typed {QA_PASSWORD} and bob-secret-9", redactor)
    assert QA_PASSWORD not in masked
    assert "bob-secret-9" not in masked


async def test_qa_provisioner_refuses_ephemeral_accounts_without_an_e2e_route() -> None:
    """With no e2e user route configured, an ephemeral account cannot be provisioned."""
    aws = AwsClients(secrets=FakeSecretsManager(), kms=FakeKms())
    async with httpx.AsyncClient() as http:
        provisioner = qa_provisioner(aws=aws, register=Redactor().add, http=http, run_id="s-1")
        with pytest.raises(ProvisioningError, match="ephemeral"):
            async with provisioned_accounts(provisioner, [ephemeral_account("carol")]):
                pass


async def test_qa_provisioner_creates_and_deletes_an_ephemeral_e2e_user() -> None:
    """An ephemeral account becomes an e2e user signed by KMS, deleted when the session ends."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    kms = FakeKms({QA_KEY: key})
    aws = AwsClients(secrets=FakeSecretsManager(), kms=kms)
    with respx.mock(base_url=QA_API) as api:
        created = api.post("/api/auth/e2e/users").mock(side_effect=_qa_created)
        deleted = api.delete("/api/auth/e2e/users/u-1").respond(200, json={"deleted": True})
        async with httpx.AsyncClient() as http:
            provisioner = qa_provisioner(
                aws=aws, register=Redactor().add, http=http, run_id="s-1", e2e=QA_E2E
            )
            async with provisioned_accounts(provisioner, [ephemeral_account("carol")]) as made:
                assert "s-1" in made["carol"].login
                assert not deleted.called
    assert created.call_count == 1
    assert deleted.call_count == 1
    assert QA_KEY in kms.signed


def test_aws_clients_build_without_calling_aws() -> None:
    """Building the clients needs only a region; nothing is called until first use."""
    clients = aws_clients("us-east-1")
    assert callable(clients.kms.sign)
    assert callable(clients.secrets.get_secret_value)


async def test_sme_profiles_carry_the_primary_repositorys_conventions(tmp_path: Path) -> None:
    """An SME's prompt ends with its primary repository clone's CLAUDE.md once there is one."""
    store = SqliteRegistryStore(tmp_path)
    await store.apply([SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE))])
    manifest = parse_manifest(MANIFEST)
    overrides = FileAutonomyOverrides(overrides_path(tmp_path))
    workspace = tmp_path / "workspace"
    plain = await overridden_profiles(store, manifest, overrides)(CORE)
    resolve = overridden_profiles(
        store, manifest, overrides, conventions=clone_conventions(manifest, workspace)
    )

    without_clone = await resolve(CORE)
    clone = clone_path(workspace, RepoRef.parse(REPO))
    clone.mkdir(parents=True)
    without_file = await resolve(CORE)
    (clone / "CLAUDE.md").write_text("Use uv for everything.\n")
    carried = await resolve(CORE)

    assert without_clone == plain
    assert without_file == plain
    assert carried.system_prompt == with_repo_conventions(
        plain.system_prompt, [ConventionsFile("CLAUDE.md", "Use uv for everything.\n", 23)]
    )
    assert carried.system_prompt.startswith(plain.system_prompt.rstrip())


async def test_an_sme_without_a_repository_reads_no_conventions(tmp_path: Path) -> None:
    """An SME whose scopes name no repository gets no conventions."""
    read = clone_conventions(parse_manifest(MANIFEST), tmp_path)

    assert await read(AgentId("workspace-WebbPulse")) == ()
