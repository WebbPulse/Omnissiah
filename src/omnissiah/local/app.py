"""Local mode wired together: what `omnissiah up` runs.

`run_up` loads the manifest, opens the SQLite stores in the data directory, syncs the
registry with the tracker, and runs a `Supervisor` with the Agent SDK runtime, the
SME toolset, the configured pollers and a periodic registry sync until it is signalled.

Only a summons wakes an SME for an issue: an issue entering a scope wakes nothing, so the
pollers' `issue_entered_scope` events are dropped before they reach the queue. A summons
goes to the scope SME that owns its issue, or when no enabled scope does to the workspace
hub SME, or the ad-hoc SME without one, through `summons_router`. Only the manifest's
opted-in scopes are wired; an opted-out scope runs as if it were not listed.

Everything lives in the data directory:

- `registry.sqlite3`, `lock_queue.sqlite3` and `sessions/`: the registry, the queue of
  pending wakes and the mirrored session transcripts.
- `traffic.sqlite3`: each SME's traffic-shaping state, so debounce and the hourly wake
  cap hold across restarts.
- `summons.sqlite3`: the issues each SME was summoned to, so its tools may act on them.
- `budget.sqlite3`: the daily budgets' reservations, alarms and pause comments, when the
  config sets a global ceiling or the manifest a scope budget.
- `audit.sqlite3`: every tool action each SME attempted, for the local UI and
  `omnissiah logs --audit`.
- `cursors/`: each poller's cursor.
- `work/<agent_id>/`: each SME's working directory, which names its session scope.
- `logs/omnissiah.jsonl`: the structured log, tool audit events included.

Credentials are read from the keychain first and then the environment. The Claude
credential is read before every turn, so a rotated token needs no restart. The tracker
token is read once each time local mode is wired and held after that; a tracker that
answers 401 makes it be read again. Local mode never runs on Bedrock.

Config and manifest edits apply without a restart (`omnissiah.local.reload`): a
`ConfigWatcher` checks both files every `RELOAD_INTERVAL` while `up` runs. A change to
only the daily budgets swaps them in place for the next reservation. Any other change,
such as opting a scope in or out, drains the supervisor without interrupting a running
turn, and `run_up` wires local mode again from the new settings in the same process. An
edit that fails validation keeps the running settings, and is logged and recorded in
`reload.json` for `omnissiah status`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import sys
import threading
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from datetime import UTC, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TextIO

import boto3
import httpx
from claude_agent_sdk import project_key_for_directory

from omnissiah.adapters.aws import KmsDigestSigner, SecretsManagerReader
from omnissiah.adapters.github import (
    FilePrivateKey,
    GitCommandError,
    GitHubApiError,
    GitHubAppAuth,
    GitHubForge,
    GitHubOpenPullRequests,
    GitHubPoller,
    GitIdentity,
    GitWorkspace,
    PollPolicy,
    RepoRef,
    TokenSource,
    area_router,
    manifest_router,
)
from omnissiah.adapters.github._payload import as_object
from omnissiah.adapters.github.auth import GITHUB_API_URL
from omnissiah.adapters.github.normalize import source_of, user_actor
from omnissiah.adapters.github.permissions import METADATA_ONLY
from omnissiah.adapters.linear import (
    LinearClient,
    LinearEventSource,
    LinearTokenKind,
    LinearTracker,
    linear_poll_loop,
)
from omnissiah.adapters.linear.app_token import (
    LINEAR_OAUTH_URL,
    AppActorAuth,
    LinearTokenError,
)
from omnissiah.adapters.linear.client import DEFAULT_TIMEOUT_SECONDS
from omnissiah.adapters.polling import (
    CursorFile,
    PollLoop,
    lock_queue_sink,
    shaped_sink,
    system_clock,
)
from omnissiah.adapters.standupless import (
    E2eUserConfig,
    E2eUserProvisioner,
    StanduplessConfig,
    StanduplessTracker,
)
from omnissiah.adapters.standupless.poller import StanduplessPoller, standupless_poll_loop
from omnissiah.core import AuthMode as CoreAuthMode
from omnissiah.core import LeaseFencedSessionStore
from omnissiah.core.ask import OperatorReplyRuntime, with_absorbed
from omnissiah.core.charter import SecretStore
from omnissiah.core.delegation import WaitingTurns
from omnissiah.core.directive import tracker_directives
from omnissiah.core.events import event_key, human_identity_warning
from omnissiah.core.hub import (
    HubReason,
    area_projects,
    route_ticket,
    sme_project_scopes,
    workspace_sme,
)
from omnissiah.core.manifest import Manifest, Model, TrackerScopeKind
from omnissiah.core.merging import released_event
from omnissiah.core.models import (
    ActorKind,
    Event,
    RuntimeConfig,
    Scope,
    StatusCategory,
    WakeReason,
)
from omnissiah.core.models import Secret as CoreSecret
from omnissiah.core.planning import PlanningPolicy, opted_out_projects, planning_reach
from omnissiah.core.progress import LiveSessions, SessionProgress, wake_session
from omnissiah.core.prompt import with_repo_conventions
from omnissiah.core.pull_wakes import (
    FinishedPullQueue,
    FinishedPulls,
    opener_finder,
    owner_narrower,
)
from omnissiah.core.qa_accounts import (
    EnvironmentSecretReader,
    RoutingProvisioner,
    RoutingSecretReader,
    SecretReader,
    StaticCredentialProvisioner,
)
from omnissiah.core.registry import (
    ADHOC_AGENT_ID,
    PauseOrigin,
    RegistrySync,
    SmeStatus,
    effective_autonomy,
    sync_registry,
)
from omnissiah.core.repair import RepairLedger, RepairLimits, RepairPolicy, repair_limits
from omnissiah.core.rewake import any_open_work, schedule_rewake
from omnissiah.core.root_input import is_human, to_root
from omnissiah.core.rules import operating_rules
from omnissiah.core.stop import StopBoard
from omnissiah.core.subagents import SubagentFinishedError, SubagentPool
from omnissiah.core.summons import route_summons, summons_event, without_scope_entries
from omnissiah.core.team_scopes import covered_scopes, derive_project_scopes
from omnissiah.core.tool_profiles import registry_grants
from omnissiah.core.traffic import (
    ShapedLockQueue,
    TrafficPolicy,
    TrafficShaper,
    combined_policy,
)
from omnissiah.core.turn import registry_profiles
from omnissiah.core.watches import watch_consulter
from omnissiah.core.worktrees import WorktreeManager, WorktreeOutcome
from omnissiah.local.audit_store import FanOutAuditSink, SqliteAuditSink
from omnissiah.local.autonomy import FileAutonomyOverrides, overrides_path
from omnissiah.local.budget_notices import BudgetNotices, audited_alarms, open_budget
from omnissiah.local.chat_follow_ups import ChatFollowUps
from omnissiah.local.chat_store import SqliteChatStore
from omnissiah.local.config import (
    API_KEY_VAR,
    LINEAR_CLIENT_ID_ACCOUNT,
    LINEAR_CLIENT_ID_VAR,
    OAUTH_VAR,
    AuthMode,
    LinearAuth,
    SystemKeychain,
    TrackerKind,
    linear_app,
    lookup_secret,
    scope_budget_warnings,
)
from omnissiah.local.constraint_store import SqliteConstraintStore
from omnissiah.local.credential_refs import LocalCredentialSource
from omnissiah.local.delegate import LocalDelegations, LocalDelegator, TreeDirectory
from omnissiah.local.delegation_store import SqliteDelegationStore
from omnissiah.local.footprint_store import SqliteFootprintStore
from omnissiah.local.freshness import warn_if_stale
from omnissiah.local.journal_store import JournaledLockQueue, JournaledRuntime, SqliteJournal
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.merge_store import SqliteMergeLedger
from omnissiah.local.ownership_store import SqliteOwnershipStore, stored_config_problems
from omnissiah.local.recovery import recover_after_restart
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.reload import (
    ConfigWatcher,
    Settings,
    clear_reload_state,
    current_settings,
)
from omnissiah.local.repair_store import SqliteRepairLedger
from omnissiah.local.rule_sources import LocalRuleReader
from omnissiah.local.session_store import LocalSessionStore
from omnissiah.local.subagent_launches import SubagentLaunch, SubagentLaunches
from omnissiah.local.subagent_store import SqliteSubagentStore, SubagentRecorder
from omnissiah.local.summons_store import SqliteSummonsLedger
from omnissiah.local.supervisor import Poller, ShutdownSignals, Supervisor, system_sleep
from omnissiah.local.traced_queue import TracedLockQueue
from omnissiah.local.traffic_store import SqliteTrafficStore
from omnissiah.local.turn_inbox import LeaseInbox
from omnissiah.local.turn_stream import InterruptPoller, SqliteTurnStream, StreamObservers
from omnissiah.local.watch_store import SqliteWatchStore
from omnissiah.observability import (
    JsonFormatter,
    Redactor,
    TrackerAuditMirror,
    configure_logging,
    configure_tracing,
    exporter_from_env,
    log_context,
    reset_tracing,
)
from omnissiah.runtime.agent_sdk import AgentSdkRuntime
from omnissiah.runtime.conventions import read_repo_conventions
from omnissiah.runtime.subagents import AgentSdkSubagentLauncher
from omnissiah.tools import (
    RepoAccess,
    SmeToolset,
    ToolContext,
    consulted_issues,
    delegated_issues,
)
from omnissiah.tools.ownership import caller_scopes
from omnissiah.verification import SandboxPolicy, SubprocessVerifier, default_sandbox

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from datetime import datetime

    from types_boto3_kms import KMSClient
    from types_boto3_secretsmanager import SecretsManagerClient as Boto3SecretsManagerClient

    from omnissiah.adapters.aws import KmsClient, SecretsManagerClient
    from omnissiah.adapters.github import AreaRouter, IssueLookup
    from omnissiah.adapters.polling import EventSink
    from omnissiah.core import (
        Budget,
        CredentialProvider,
        LockQueue,
        Runtime,
        RuntimeStatus,
        SessionStore,
        Tracker,
        TurnResult,
    )
    from omnissiah.core.ask import TurnObservers
    from omnissiah.core.constraints import ConstraintStore
    from omnissiah.core.delegation import Delegation, DirectoryReader
    from omnissiah.core.directive import DirectiveResolver
    from omnissiah.core.footprints import FootprintStore
    from omnissiah.core.interfaces import AuditSink, RegistryStore, Verifier
    from omnissiah.core.manifest import Autonomy
    from omnissiah.core.manifest import Scope as ManifestScope
    from omnissiah.core.mentions import AliasProvider
    from omnissiah.core.merging import MergeLedger
    from omnissiah.core.models import (
        Actor,
        AgentId,
        AuditEvent,
        Issue,
        IssueKey,
        SessionRef,
        Wake,
    )
    from omnissiah.core.ownership import OwnershipConfig
    from omnissiah.core.prompt import ConventionsFile
    from omnissiah.core.qa_accounts import SecretRegistrar
    from omnissiah.core.registry import Sme, TrackerProject
    from omnissiah.core.rewake import OpenWork, Rewake
    from omnissiah.core.rules import RulesResolver
    from omnissiah.core.subagents import FinishedCallback, SubagentLauncher, SubagentReport
    from omnissiah.core.summons import Summons, SummonsLedger, SummonsRouter
    from omnissiah.core.tool_profiles import GrantResolver
    from omnissiah.core.traffic import PolicyResolver
    from omnissiah.core.turn import ProfileResolver, ProjectKeyResolver, TurnProfile
    from omnissiah.core.watches import Consulter, WatchStore
    from omnissiah.local.config import GitHubConfig, Keychain, LocalConfig
    from omnissiah.local.supervisor import BudgetPausedHook, SupervisorConfig
    from omnissiah.runtime.agent_sdk import TurnInbox, WorkdirResolver
    from omnissiah.verification import Sandbox

LOCAL_SERVICE_NAME = "omnissiah-local"

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("omnissiah.audit")

LOG_FILE = Path("logs") / "omnissiah.jsonl"
REGISTRY_SYNC_INTERVAL = timedelta(minutes=5)
GITHUB_SOURCE_PREFIX = "github:"
RELOAD_INTERVAL = timedelta(seconds=2)


NO_CLAUDE_CREDENTIAL = "no Claude credential: run `omnissiah config check` to see what is missing"


class UpError(Exception):
    """`omnissiah up` cannot start with this configuration."""


def log_path(data_dir: Path) -> Path:
    """Locate the structured log in a data directory.

    Args:
        data_dir: The local-mode data directory.

    Returns:
        The JSON-lines log file.
    """
    return data_dir / LOG_FILE


def check_sandbox(
    config: LocalConfig, environ: Mapping[str, str], system: str | None = None
) -> Sandbox:
    """Choose the sandbox that confines verification checks in local mode.

    Besides the usual credential stores under HOME, checks may never read the GitHub
    App private key file or the data directory, which holds sessions, logs and state.

    Args:
        config: The local-mode configuration.
        environ: The operator's environment.
        system: The operating system name, as `platform.system()` reports it. Defaults
            to this host's.

    Returns:
        This host's sandbox under that policy.
    """
    denied = [config.data_dir]
    if config.github is not None:
        denied.append(config.github.private_key_file)
    policy = SandboxPolicy.from_environment(environ, denied_paths=denied)
    return default_sandbox(policy, system)


def rule_protected_dirs(config: LocalConfig) -> tuple[Path, ...]:
    """List the directories a rule file may not lie in, because agents or PRs write there.

    Args:
        config: The local-mode configuration.

    Returns:
        The data directory, which holds every SME's working directory, and the workspace
        directory, which holds every clone and worktree, when GitHub is configured.
    """
    if config.github is None:
        return (config.data_dir,)
    return (config.data_dir, config.github.workspace_dir)


def local_workdir(data_dir: Path) -> WorkdirResolver:
    """Place each SME's working directory under the data directory, creating it on demand.

    Args:
        data_dir: The local-mode data directory.

    Returns:
        A resolver from agent ID to `<data_dir>/work/<agent_id>`, which exists once
        resolved.
    """
    root = data_dir.resolve() / "work"

    def workdir(agent_id: AgentId) -> Path:
        """Resolve and create one SME's working directory.

        Args:
            agent_id: The SME.

        Returns:
            The directory.
        """
        path = root / agent_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    return workdir


def local_project_key(workdir: WorkdirResolver) -> ProjectKeyResolver:
    """Name the session scope of each SME the way the Agent SDK does for its directory.

    Args:
        workdir: Maps an SME to its working directory.

    Returns:
        A resolver from agent ID to the SDK project key its sessions live under.
    """
    return lambda agent_id: project_key_for_directory(str(workdir(agent_id)))


type CredentialKey = tuple[str, str | None, str]


class CredentialCache:
    """Holds each credential found, so a process reads its keychain item once.

    A credential is held under its keychain service, account and variable until it is
    forgotten. A credential that was not found is not held, so storing it later needs no
    restart. Reads are serialized, so concurrent first reads ask the keychain once.
    """

    def __init__(self) -> None:
        """Create an empty cache."""
        self._held: dict[CredentialKey, CoreSecret] = {}
        self._lock = threading.Lock()

    def read(self, key: CredentialKey, load: Callable[[], CoreSecret | None]) -> CoreSecret | None:
        """Return the held credential, loading and holding it on the first read.

        Args:
            key: The keychain service, account and variable.
            load: Reads the credential from the keychain and environment.

        Returns:
            The credential, or None if it was not found.
        """
        with self._lock:
            held = self._held.get(key)
            if held is not None:
                return held
            found = load()
            if found is not None:
                self._held[key] = found
            return found

    def forget(self, key: CredentialKey) -> None:
        """Drop a held credential, so the next read loads it afresh.

        Args:
            key: The keychain service, account and variable.
        """
        with self._lock:
            self._held.pop(key, None)


@dataclass(frozen=True, slots=True)
class KeychainCredentials:
    """A `CredentialProvider` that reads a keychain entry, then a variable.

    Without a cache it reads on every resolve. With one it reads once and holds what it
    found until `invalidate`, which a tracker calls when it answers 401.

    Attributes:
        mode: How the credential authenticates.
        keychain: The OS keychain.
        service: The keychain service.
        account: The keychain account, or None to read only the variable.
        variable: The environment variable to fall back to.
        environ: The process environment.
        cache: Where a found credential is held, or None to read on every resolve.
    """

    mode: CoreAuthMode
    keychain: Keychain
    service: str
    account: str | None
    variable: str
    environ: Mapping[str, str]
    cache: CredentialCache | None = None

    @property
    def auth_mode(self) -> CoreAuthMode:
        """How the credential authenticates."""
        return self.mode

    def lookup(self) -> CoreSecret | None:
        """Read the credential, or return the one held in the cache.

        Returns:
            The credential, or None if neither the keychain nor the variable has it.
        """
        if self.cache is None:
            return self._read()
        return self.cache.read((self.service, self.account, self.variable), self._read)

    def invalidate(self) -> None:
        """Forget the held credential, so the next resolve reads the keychain again."""
        if self.cache is not None:
            self.cache.forget((self.service, self.account, self.variable))

    def _read(self) -> CoreSecret | None:
        """Read the credential from the keychain, then the variable.

        Returns:
            The credential, or None if neither the keychain nor the variable has it.
        """
        if self.account is None:
            value = self.environ.get(self.variable, "").strip()
            return CoreSecret(value) if value else None
        found, _ = lookup_secret(
            self.keychain, self.service, self.account, self.environ, self.variable
        )
        return None if found is None else CoreSecret(found.reveal())

    async def resolve(self) -> CoreSecret | None:
        """Read the credential without blocking the event loop.

        Returns:
            The credential, or None if neither the keychain nor the variable has it.
        """
        return await asyncio.to_thread(self.lookup)


def claude_credentials(
    config: LocalConfig, environ: Mapping[str, str], keychain: Keychain
) -> KeychainCredentials:
    """Build the Agent SDK's credential provider from the configured auth mode.

    Args:
        config: The local configuration.
        environ: The process environment.
        keychain: The OS keychain.

    Returns:
        The provider: the OAuth token from the keychain or `CLAUDE_CODE_OAUTH_TOKEN`, or the
        API key from `ANTHROPIC_API_KEY`.

    Raises:
        UpError: If the auth mode is Bedrock, which local mode does not run on.
    """
    auth = config.auth
    if auth.mode is AuthMode.BEDROCK:
        msg = "local mode runs on the Claude login, not Bedrock: set auth.mode to oauth_token"
        raise UpError(msg)
    if auth.mode is AuthMode.API_KEY:
        return KeychainCredentials(
            CoreAuthMode.API_KEY, keychain, auth.keychain_service, None, API_KEY_VAR, environ
        )
    return KeychainCredentials(
        CoreAuthMode.SUBSCRIPTION,
        keychain,
        auth.keychain_service,
        auth.keychain_account,
        OAUTH_VAR,
        environ,
    )


def tracker_credentials(
    config: LocalConfig,
    environ: Mapping[str, str],
    keychain: Keychain,
    cache: CredentialCache | None = None,
) -> KeychainCredentials:
    """Build the tracker token's provider.

    Args:
        config: The local configuration.
        environ: The process environment.
        keychain: The OS keychain.
        cache: Where the token is held once found, or None to read it on every resolve.

    Returns:
        The provider: `tracker.keychain_account` first, then `tracker.credential_env`.
    """
    return KeychainCredentials(
        CoreAuthMode.API_KEY,
        keychain,
        config.auth.keychain_service,
        config.tracker.keychain_account,
        config.tracker.credential_env,
        environ,
        cache,
    )


PROCESS_CREDENTIALS = CredentialCache()


def held_tracker_credentials(config: LocalConfig) -> KeychainCredentials:
    """Build the tracker token's provider over the OS keychain, held for the process.

    A long-running reader such as `omnissiah ui` opens a tracker per request; through
    this provider every one of them shares one keychain read, until a 401 forgets it.

    Args:
        config: The local configuration.

    Returns:
        The provider, holding its token in `PROCESS_CREDENTIALS`.
    """
    return tracker_credentials(config, os.environ, SystemKeychain(), PROCESS_CREDENTIALS)


def agent_identity_problem(config: LocalConfig, me: Actor) -> str | None:
    """Explain why a tracker identity breaks a config that requires an agent.

    A person's key acts as that person, so the person's own delegations and assignments
    to the agent read as self-authored and never wake an SME.

    Args:
        config: The local configuration.
        me: The actor the tracker credential acts as.

    Returns:
        The problem, or None when the config does not require an agent or the identity
        is one.
    """
    if not config.tracker.require_agent or me.kind is ActorKind.APP:
        return None
    return (
        f"tracker.require_agent: the {config.tracker.kind} credential acts as {me.name!r} "
        f"({me.actor_id}), a human member, so handing an issue to the agent cannot wake an "
        f"SME; store a key minted for a {config.tracker.kind} agent in keychain account "
        f"{config.auth.keychain_service}/{config.tracker.keychain_account} or in "
        f"{config.tracker.credential_env}"
    )


class LogAuditSink:
    """An `AuditSink` that writes each tool call to the structured log."""

    async def record(self, event: AuditEvent) -> None:
        """Log one attempted action at INFO on the `omnissiah.audit` logger.

        Args:
            event: The action and its outcome, already redacted.
        """
        with log_context(sme_id=event.agent_id):
            audit_logger.info(
                "tool %s %s",
                event.tool,
                event.outcome.value,
                extra={
                    "audit": True,
                    "tool": event.tool,
                    "outcome": event.outcome.value,
                    "target": event.target,
                    "detail": event.detail,
                    "attempted_at": event.at.isoformat(),
                },
            )


class SyncingWorkspace(GitWorkspace):
    """A `GitWorkspace` that clones or fetches before it cuts each branch.

    SMEs share one clone per repository, so its syncs run one at a time.
    """

    def __init__(
        self,
        clone_dir: Path,
        *,
        remote_url: str,
        token: TokenSource,
        identity: GitIdentity,
    ) -> None:
        """Configure the workspace.

        Args:
            clone_dir: Where the shared clone lives, created on the first sync.
            remote_url: The repository's URL, without credentials.
            token: Returns a current token for the repository.
            identity: Who commits.
        """
        super().__init__(clone_dir, remote_url=remote_url, token=token, identity=identity)
        self._sync_lock = asyncio.Lock()

    async def sync(self) -> None:
        """Clone the repository on first use and fetch from it afterwards, one at a time."""
        async with self._sync_lock:
            await super().sync()

    async def create_worktree(self, path: Path, branch: str, *, base: str | None = None) -> Path:
        """Sync, then check out a new branch in its own worktree.

        Args:
            path: Where to create the worktree.
            branch: The new branch's name.
            base: The branch to cut from, or None for the base branch.

        Returns:
            The worktree's path.
        """
        await self.sync()
        return await super().create_worktree(path, branch, base=base)


type WorkspaceFactory = Callable[[RepoRef, Path, GitHubAppAuth, GitIdentity], SyncingWorkspace]
type RepoResolver = Callable[[AgentId], Awaitable[Mapping[str, RepoAccess]]]
type ConventionsResolver = Callable[[AgentId], Awaitable[Sequence[ConventionsFile]]]


def clone_path(workspace_dir: Path, repo: RepoRef) -> Path:
    """Find where a repository's shared clone lives.

    Args:
        workspace_dir: Where repository clones and SME worktrees live.
        repo: The repository.

    Returns:
        The clone's directory, which may not exist before its first sync.
    """
    return workspace_dir / "clones" / repo.owner / repo.name


def clone_conventions(manifest: Manifest, workspace_dir: Path) -> ConventionsResolver:
    """Read the CLAUDE.md files of each SME's primary repository from its shared clone.

    An SME's primary repository is the first one its scopes name. The clone's checkout is
    whatever it was cloned at, since syncs only fetch, so the text is background context,
    not the base branch's latest.

    Args:
        manifest: The scope manifest, naming each SME's repositories.
        workspace_dir: Where repository clones live.

    Returns:
        The resolver, which finds no files for an SME without a repository or a clone.
    """

    async def read(agent_id: AgentId) -> Sequence[ConventionsFile]:
        """Read one SME's repository conventions.

        Args:
            agent_id: The SME.

        Returns:
            The CLAUDE.md files of its primary repository's clone, or none.
        """
        primary = next(
            (rule.repo for scope in caller_scopes(manifest, agent_id) for rule in scope.repos),
            None,
        )
        if primary is None:
            return ()
        root = clone_path(workspace_dir, RepoRef.parse(primary))
        return await asyncio.to_thread(read_repo_conventions, root)

    return read


@dataclass(frozen=True, slots=True)
class LauncherInputs:
    """What every SME's subagent launcher is built from.

    Attributes:
        config: The model, auth mode and autocompact window.
        credentials: Resolves the Agent SDK credential for each subagent.
        manifest: The scope manifest.
        audit: Where refused tool calls are recorded.
    """

    config: RuntimeConfig
    credentials: CredentialProvider
    manifest: Manifest
    audit: AuditSink


type LauncherFactory = Callable[[LauncherInputs, AgentId, str], SubagentLauncher]


def agent_sdk_launcher(
    inputs: LauncherInputs, agent_id: AgentId, scope_id: str
) -> SubagentLauncher:
    """Build the Agent SDK launcher for one SME's subagents, the one `up` uses by default.

    Args:
        inputs: What every launcher is built from.
        agent_id: The SME that owns the subagents.
        scope_id: The scope the subagents work in.

    Returns:
        The launcher.
    """
    return AgentSdkSubagentLauncher(
        inputs.config,
        inputs.credentials,
        agent_id=agent_id,
        manifest=inputs.manifest,
        scope_id=scope_id,
        audit=inputs.audit,
    )


SUBAGENT_SOURCE = "omnissiah:subagents"
SUBAGENTS_DIR = ".subagents"


class LocalSubagents:
    """Runs each SME's subagents, one pool per SME and repository.

    A pool's worktrees live under the SME's own worktree directory, in `.subagents`, which
    no branch name can produce, so the SME can read them. A finished subagent wakes its
    SME, naming the issue its launching turn worked on, and a subagent's worktree is
    released once its pull request merges. Given a store, every pool records its
    subagents there, so the local UI and `omnissiah status` can show the swarm.
    """

    def __init__(  # noqa: PLR0913
        self,
        launchers: LauncherFactory,
        inputs: LauncherInputs,
        verifier: Verifier,
        sink: EventSink,
        clock: Callable[[], datetime] = system_clock,
        *,
        launches: SubagentLaunches | None = None,
        store: SqliteSubagentStore | None = None,
    ) -> None:
        """Configure the pools.

        Args:
            launchers: Builds the launcher for an SME's subagents in a scope.
            inputs: What every launcher is built from, including the scope manifest.
            verifier: Runs each subagent's verification checks.
            sink: Where each subagent's finished wake is delivered.
            clock: The current time, for each finished wake's key.
            launches: What each subagent's launching turn was working on, or None to
                remember nothing.
            store: Where every pool records its subagents, or None to record nothing.
        """
        self._launchers = launchers
        self._inputs = inputs
        self._verifier = verifier
        self._sink = sink
        self._clock = clock
        self._launches = launches
        self._store = store
        self._pools: dict[tuple[AgentId, str], tuple[SubagentPool, GitHubForge]] = {}

    @property
    def launches(self) -> SubagentLaunches | None:
        """What each subagent's launching turn was working on, or None if not remembered."""
        return self._launches

    @property
    def store(self) -> SqliteSubagentStore | None:
        """Where every pool records its subagents, or None if nothing is recorded."""
        return self._store

    async def pool(
        self,
        agent_id: AgentId,
        repo: RepoRef,
        clone: SyncingWorkspace,
        worktrees: Path,
        forge: GitHubForge,
    ) -> SubagentPool:
        """Find or start an SME's pool for one repository.

        Args:
            agent_id: The SME.
            repo: The repository.
            clone: The repository's shared clone, which backs the worktrees.
            worktrees: The SME's worktree directory for the repository.
            forge: The repository's forge, to look up merged pull requests.

        Returns:
            The started pool.

        Raises:
            KeyError: If none of the SME's scopes names the repository.
        """
        key = (agent_id, source_of(repo))
        cached = self._pools.get(key)
        if cached is not None:
            return cached[0]
        scope = next(
            (
                scope
                for scope in caller_scopes(self._inputs.manifest, agent_id)
                if any(rule.repo.casefold() == repo.full_name.casefold() for rule in scope.repos)
            ),
            None,
        )
        if scope is None:
            msg = f"no scope of {agent_id} names {repo.full_name}"
            raise KeyError(msg)
        await clone.sync()
        manager = WorktreeManager(clone, root=(worktrees / SUBAGENTS_DIR).resolve(), owner=agent_id)
        pool = SubagentPool(
            manager,
            self._launchers(self._inputs, agent_id, scope.id),
            verifier=self._verifier,
            snapshots=clone,
            on_finished=self._waker(agent_id, repo),
            observer=None
            if self._store is None
            else SubagentRecorder(self._store, agent_id, repo.full_name),
        )
        await pool.start()
        self._pools[key] = (pool, forge)
        return pool

    def _waker(self, agent_id: AgentId, repo: RepoRef) -> FinishedCallback:
        """Build the callback that wakes an SME when one of its subagents finishes.

        Args:
            agent_id: The SME.
            repo: The repository the subagents work in.

        Returns:
            The callback, which logs rather than raises if the wake cannot be delivered.
        """

        async def wake(report: SubagentReport) -> None:
            """Wake the SME with a subagent's outcome.

            Args:
                report: The finished subagent's report.
            """
            moment = self._clock().astimezone(UTC)
            event_id = event_key(
                WakeReason.SUBAGENT_FINISHED,
                SUBAGENT_SOURCE,
                agent_id,
                repo.full_name,
                report.name,
                moment.isoformat(),
            )
            launch = (
                SubagentLaunch()
                if self._launches is None
                else self._launches.finished(agent_id, repo.full_name, report.name, event_id)
            )
            event = Event(
                event_id=event_id,
                agent_id=agent_id,
                reason=WakeReason.SUBAGENT_FINISHED,
                occurred_at=moment,
                subject=f"Subagent {report.name} in {repo.full_name} is {report.status}",
                source=SUBAGENT_SOURCE,
                issue=launch.issue,
            )
            logger.info(
                "subagent %s of %s in %s finished: %s",
                report.name,
                agent_id,
                repo.full_name,
                report.status,
            )
            try:
                await self._sink([event])
            except Exception:
                logger.exception("cannot wake %s for subagent %s", agent_id, report.name)

        return wake

    async def release_merged(self, events: Sequence[Event]) -> None:
        """Release the worktree of each subagent whose pull request merged.

        Args:
            events: Events from the GitHub poller. Only `pr_merged` events matter.
        """
        for event in events:
            if event.reason is not WakeReason.PR_MERGED or event.pull_request is None:
                continue
            cached = self._pools.get((event.agent_id, event.source))
            if cached is None:
                continue
            pool, forge = cached
            try:
                pull = await forge.get_pull_request(event.pull_request)
                name = pool.find_branch(pull.head_ref)
                if name is not None:
                    await pool.release(name, WorktreeOutcome.MERGED)
            except (GitHubApiError, httpx.HTTPError, OSError, SubagentFinishedError) as error:
                logger.warning(
                    "cannot release the subagent behind %s#%s (%s)",
                    event.source,
                    event.pull_request,
                    error,
                )

    @property
    def busy(self) -> int:
        """How many subagents across every pool have not finished, queued ones included."""
        return sum(pool.busy for pool, _ in self._pools.values())

    async def idle(self) -> None:
        """Wait until no pool holds an unfinished subagent, including any spawned meanwhile."""
        while self.busy:
            for pool, _ in list(self._pools.values()):
                await pool.idle()

    async def close(self) -> None:
        """Stop every pool's unfinished subagents."""
        for pool, _ in self._pools.values():
            await pool.close()
        self._pools.clear()


class SubagentActivity(Protocol):
    """Subagents a rebuild would stop, such as `LocalSubagents` or one `SubagentPool`."""

    @property
    def busy(self) -> int:
        """How many subagents have not finished yet."""
        ...

    async def idle(self) -> None:
        """Wait until every subagent has finished."""
        ...


class DeferredReload:
    """Requests a rebuild of local mode once no subagent is left running.

    A rebuild stops every unfinished subagent and loses its uncommitted work, so a reload
    asked for while subagents run waits for them to finish first. Turns keep being served
    from the current settings meanwhile.
    """

    def __init__(self, reload: Callable[[], None], subagents: SubagentActivity) -> None:
        """Wire the reload to the subagents it waits for.

        Args:
            reload: Requests the rebuild, such as the supervisor's `request_reload`.
            subagents: The subagents a rebuild would stop.
        """
        self._reload = reload
        self._subagents = subagents
        self._waiting: asyncio.Task[None] | None = None

    @property
    def deferred(self) -> bool:
        """Whether a reload is waiting for subagents to finish."""
        return self._waiting is not None and not self._waiting.done()

    def __call__(self) -> None:
        """Request the rebuild now, or once every unfinished subagent finishes."""
        if self.deferred:
            return
        busy = self._subagents.busy
        if not busy:
            self._reload()
            return
        logger.info("reloading once %d unfinished subagent(s) finish", busy)
        self._waiting = asyncio.create_task(self._after_idle(), name="deferred-reload")

    async def close(self) -> None:
        """Drop a reload still waiting for subagents."""
        if self._waiting is not None:
            self._waiting.cancel()
            await asyncio.gather(self._waiting, return_exceptions=True)

    async def _after_idle(self) -> None:
        """Wait for every unfinished subagent, then request the rebuild."""
        await self._subagents.idle()
        self._reload()


class LocalRepos:
    """Gives each SME every repository the GitHub App is installed on, acting as the App.

    The App's installations decide which repositories an SME may branch, push and open
    pull requests in; the manifest's path globs still decide ownership and sign-off, and
    an SME gets subagents only in the repositories its scopes name. When the installations
    cannot be listed, an SME falls back to the repositories its scopes name.

    Every SME shares one clone and one forge per repository. Each SME checks out its
    branches under its own directory, `worktrees/<owner>/<name>/<agent_id>`, where its
    subagents' worktrees live too.
    """

    def __init__(  # noqa: PLR0913
        self,
        manifest: Manifest,
        github: GitHubConfig,
        app: GitHubAppAuth,
        http: httpx.AsyncClient,
        workspaces: WorkspaceFactory,
        *,
        subagents: LocalSubagents | None = None,
        api_url: str = GITHUB_API_URL,
    ) -> None:
        """Configure the repositories.

        Args:
            manifest: The scope manifest, naming each SME's repositories.
            github: The App's settings, including where clones and worktrees live.
            app: The App to act as.
            http: The HTTP client to call GitHub with.
            workspaces: Builds the shared clone of each repository.
            subagents: Runs each SME's subagents, or None to give SMEs none.
            api_url: The GitHub API's base URL.
        """
        self._manifest = manifest
        self._github = github
        self._app = app
        self._http = http
        self._workspaces = workspaces
        self._subagents = subagents
        self._api_url = api_url
        self._identity: Actor | None = None
        self._clones: dict[str, SyncingWorkspace] = {}
        self._forges: dict[str, GitHubForge] = {}

    async def __call__(self, agent_id: AgentId) -> Mapping[str, RepoAccess]:
        """Give an SME its repositories for a turn.

        Args:
            agent_id: The SME.

        Returns:
            Its repositories by `owner/name`, or none if the App's bot user cannot be
            looked up.
        """
        names = await self._names(agent_id)
        if not names:
            return {}
        try:
            identity = await self._bot(RepoRef.parse(next(iter(names))))
        except (GitHubApiError, httpx.HTTPError, OSError) as error:
            logger.warning(
                "cannot look up the GitHub App's bot user (%s); %s has no repositories this turn",
                error,
                agent_id,
            )
            return {}
        return {name: await self._access(agent_id, RepoRef.parse(name), identity) for name in names}

    async def _names(self, agent_id: AgentId) -> dict[str, None]:
        """Name the repositories an SME may work in this turn.

        Args:
            agent_id: The SME.

        Returns:
            Every repository the App is installed on, as an ordered set of `owner/name`.
            When the installations cannot be listed, the repositories the SME's scopes
            name instead.
        """
        scoped = dict.fromkeys(
            rule.repo for scope in caller_scopes(self._manifest, agent_id) for rule in scope.repos
        )
        try:
            installed = await self._app.installed_repos()
        except (GitHubApiError, httpx.HTTPError, OSError) as error:
            logger.warning(
                "cannot list the GitHub App's installations (%s); %s works in its scopes' "
                "repositories only this turn",
                error,
                agent_id,
            )
            return scoped
        reachable = {repo.full_name.casefold() for repo in installed}
        for name in scoped:
            if name.casefold() not in reachable:
                logger.warning(
                    "the GitHub App is not installed on %s, which a scope of %s names",
                    name,
                    agent_id,
                )
        return dict.fromkeys(repo.full_name for repo in installed)

    async def _bot(self, repo: RepoRef) -> Actor:
        """Look up the App's bot user once.

        Args:
            repo: A repository the App is installed on, to authenticate the lookup.

        Returns:
            The bot user, who commits, opens pull requests and merges.

        Raises:
            GitHubApiError: If GitHub refuses the lookup.
        """
        if self._identity is None:
            login = f"{self._github.app_slug}[bot]"
            response = await self._http.get(
                f"{self._api_url}/users/{login}",
                auth=self._app.httpx_auth(repo, permissions=METADATA_ONLY),
            )
            if response.is_error:
                msg = f"GitHub GET /users/{login} failed with {response.status_code}"
                raise GitHubApiError(msg, status_code=response.status_code)
            self._identity = user_actor(as_object(response.json(), "user"))
        return self._identity

    async def _access(self, agent_id: AgentId, repo: RepoRef, identity: Actor) -> RepoAccess:
        """Build an SME's access to one repository.

        Args:
            agent_id: The SME.
            repo: The repository.
            identity: The App's bot user.

        Returns:
            The repository's shared forge and clone, the SME's worktree directory, and
            the SME's subagents there, if one of its scopes names the repository and
            they can be started.
        """
        root = self._github.workspace_dir
        clone = self._clones.get(repo.full_name)
        if clone is None:
            author = GitIdentity.for_app(self._github.app_slug, int(identity.actor_id))
            clone = self._workspaces(repo, clone_path(root, repo), self._app, author)
            self._clones[repo.full_name] = clone
        forge = self._forges.get(repo.full_name)
        if forge is None:
            forge = GitHubForge(repo, self._app, client=self._http, api_url=self._api_url)
            self._forges[repo.full_name] = forge
        worktrees = root / "worktrees" / repo.owner / repo.name / agent_id
        pool = None
        if self._subagents is not None:
            try:
                pool = await self._subagents.pool(agent_id, repo, clone, worktrees, forge)
            except KeyError:
                pool = None
            except (GitCommandError, GitHubApiError, httpx.HTTPError, OSError) as error:
                logger.warning(
                    "cannot start %s's subagents in %s (%s)", agent_id, repo.full_name, error
                )
        return RepoAccess(
            forge=forge,
            identity=identity,
            workspace=clone,
            worktrees=worktrees,
            subagents=pool,
            merge=self._manifest.merge_conventions(repo.full_name),
        )


def opened_issues(wake: Wake | None, *, hub: bool) -> frozenset[IssueKey]:
    """Find the issues outside an SME's scope that its wake lets its tracker tools touch.

    Args:
        wake: The wake, or None.
        hub: Whether the SME is the workspace hub, which may touch every issue its wake names.

    Returns:
        The issues it is consulted on, and for the hub every issue its events name.
    """
    if wake is None or not hub:
        return consulted_issues(wake)
    return frozenset(event.issue for event in wake.events if event.issue is not None)


class SmeTools:
    """Builds each turn's `SmeToolset` and keeps it until the turn's follow-up is done.

    The autonomy overrides are read afresh for every turn, so an operator's override
    applies to the SME's next turn without a restart. So is the registry, so each turn's
    tracker tools reach exactly the issues its events are routed by.
    """

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        registry: RegistryStore,
        tracker: Tracker,
        manifest: Manifest,
        audit: AuditSink,
        overrides: FileAutonomyOverrides,
        verifier: Verifier | None = None,
        redactor: Redactor | None = None,
        repos: RepoResolver | None = None,
        ledger: SummonsLedger | None = None,
        app_slug: str | None = None,
        repairs: RepairLedger | None = None,
        repair_policy: RepairPolicy | None = None,
        merges: MergeLedger | None = None,
        wakes: EventSink | None = None,
        areas: Callable[[], Awaitable[OwnershipConfig | None]] | None = None,
        constraints: ConstraintStore | None = None,
        watches: WatchStore | None = None,
        delegations: Callable[[Wake | None], Awaitable[Delegation]] | None = None,
        planning: PlanningPolicy | None = None,
    ) -> None:
        """Create the factory.

        Args:
            registry: The registry to read each SME from.
            tracker: The tracker the tools act on.
            manifest: The scope manifest, to route requests and resolve autonomy.
            audit: Where every tool call is recorded.
            overrides: The runtime autonomy overrides, by scope id.
            verifier: Runs a change's required checks before it is pushed, or None to
                refuse every push, pull request and merge that needs checks.
            redactor: The process's live secret values, masked from every write, or None
                to mask only the distinctive token shapes.
            repos: Gives each SME its repositories for a turn, or None for none.
            ledger: The issues each SME was summoned to, which its tracker tools may also
                touch, or None to confine every SME to its tracker scope.
            app_slug: The GitHub App's slug, named when an SME reports a repository the
                App cannot reach, or None when there is no App.
            repairs: Counts each SME's capped repair attempts on each pull request, or
                None to cap none.
            repair_policy: The repair attempt cap, or None for the default.
            merges: Where deferred merges wait and merge stops are kept, or None to keep
                neither.
            wakes: Durably delivers the wakes a merge releases, or None to send them with
                the turn's requests.
            areas: Reads the ownership config in force, whose area projects the hub SME
                may route into, or None to let it route into every live project.
            constraints: The hub's cross-area constraints, which every merge is judged
                against and the hub SME edits, or None for none.
            watches: Where each SME keeps its interest watches, or None to offer no
                watch tools.
            delegations: Gives each turn what its `delegate` tool hands requests to other
                SMEs through, from the turn's wake, or None to offer no `delegate` tool.
            planning: The workspace's planning policy, which each SME's planning tools
                are narrowed from by `planning_reach`, or None for the manifest's
                team-scoped teams with no project marked `omni:off`.
        """
        self._planning = planning if planning is not None else PlanningPolicy.for_manifest(manifest)
        self._delegations = delegations
        self._areas = areas
        self._constraints = constraints
        self._watches = watches
        self._repairs = repairs
        self._repair_policy = repair_policy if repair_policy is not None else RepairPolicy()
        self._wakes: dict[AgentId, Wake] = {}
        self._ledger = ledger
        self._merges = merges
        self._wake_sink = wakes
        self._app_slug = app_slug
        self._tickets: dict[AgentId, tuple[IssueKey, ...]] = {}
        self._repos = repos
        self._redactor = redactor if redactor is not None else Redactor()
        self._verifier = verifier
        self._overrides = overrides
        self._registry = registry
        self._tracker = tracker
        self._manifest = manifest
        self._audit = audit
        self._open: dict[AgentId, SmeToolset] = {}

    async def __call__(self, agent_id: AgentId) -> SmeToolset:
        """Build a toolset for one turn of an SME.

        The repairs the turn's wake asks for are counted here, once per wake, and every
        pull request past the cap is closed to further pushes and rebases, whatever woke
        the turn. The issues `opened_issues` finds in the wake are open to its tracker
        tools for the turn, and the hub SME may route into every area project. The
        planning tools reach what `planning_reach` gives the SME. The issues its delegated
        asks name are open to it to read and comment on.

        Args:
            agent_id: The SME.

        Returns:
            The toolset, also kept for `take`.
        """
        wake = self._wakes.pop(agent_id, None)
        limits = RepairLimits(exhausted={}, escalated=frozenset())
        if self._repairs is not None:
            limits = await repair_limits(self._repairs, agent_id, wake, self._repair_policy)
        sme = await self._registry.get(agent_id)
        smes = await self._registry.list_smes()
        scopes = tracker_scopes(smes)
        summoned: frozenset[IssueKey] = frozenset()
        if self._ledger is not None:
            summoned = await self._ledger.summoned(agent_id)
        hub = sme.tracker.kind is TrackerScopeKind.WORKSPACE
        routable = await self._routable(smes) if hub else None
        context = ToolContext(
            agent_id=agent_id,
            autonomy=effective_autonomy(sme, self._manifest, await self._overrides.levels()),
            tracker=self._tracker,
            manifest=self._manifest,
            verifier=self._verifier,
            repos={} if self._repos is None else await self._repos(agent_id),
            tracker_scope=scopes.get(agent_id),
            redactor=self._redactor,
            summoned=summoned | opened_issues(wake, hub=hub),
            readable=delegated_issues(wake),
            area_projects=routable,
            tickets=self._tickets.pop(agent_id, ()),
            app_slug=self._app_slug,
            ledger=self._ledger,
            exhausted_repairs=limits.exhausted,
            escalated_repairs=limits.escalated,
            merges=self._merges,
            wakes=self._wake_sink,
            constraints=self._constraints,
            watches=self._watches,
            delegation=None if self._delegations is None else await self._delegations(wake),
            planning=planning_reach(self._planning, sme.tracker, scopes.get(agent_id)),
        )
        toolset = SmeToolset(context, self._audit)
        self._open[agent_id] = toolset
        return toolset

    async def _routable(self, smes: Sequence[Sme]) -> frozenset[str]:
        """Find the projects the hub SME may route into this turn.

        Args:
            smes: The registry's SMEs.

        Returns:
            The projects of live project SMEs that work an area or belong to an area's
            team, or every live project SME's project when no ownership config is in force.
        """
        config = None if self._areas is None else await self._areas()
        teams: dict[str, frozenset[str]] | None = None
        if config is not None:
            teams = {
                project.project_id: project.team_keys
                for project in await self._tracker.list_projects()
            }
        return area_projects(config, sme_project_scopes(smes), self._manifest, teams)

    def expect(self, wake: Wake) -> None:
        """Note the wake an SME's next turn handles, and its tickets.

        Args:
            wake: The wake.
        """
        self._wakes[wake.agent_id] = wake
        self._tickets[wake.agent_id] = tuple(
            dict.fromkeys(event.issue for event in wake.events if event.issue is not None)
        )

    def absorb(self, wake: Wake) -> None:
        """Open the issues a wake that reached a running turn names to that turn's tools.

        Args:
            wake: The events the running turn took.
        """
        toolset = self._open.get(wake.agent_id)
        if toolset is not None:
            toolset.open_issues(opened_issues(wake, hub=toolset.context.hub))
            toolset.open_issues(delegated_issues(wake), read_only=True)

    def take(self, agent_id: AgentId) -> SmeToolset | None:
        """Hand over and forget the toolset an SME's last turn used.

        Args:
            agent_id: The SME.

        Returns:
            The toolset, or None if no turn built one.
        """
        return self._open.pop(agent_id, None)


class OpeningInbox:
    """A `TurnInbox` that opens the issues each taken wake names to the running turn."""

    def __init__(self, inner: TurnInbox, tools: SmeTools) -> None:
        """Wrap an inbox.

        Args:
            inner: The inbox the running turns take from.
            tools: The toolset factory whose open toolsets the taken wakes reach.
        """
        self._inner = inner
        self._tools = tools

    async def take(self, agent_id: AgentId) -> Wake | None:
        """Take the events that arrived for a running SME, opening the issues they name.

        Args:
            agent_id: The SME whose turn is running.

        Returns:
            A wake carrying them, or None if none arrived.
        """
        wake = await self._inner.take(agent_id)
        if wake is not None:
            self._tools.absorb(wake)
        return wake


class FollowUpRuntime:
    """A `Runtime` that settles each turn's tool requests once the turn ends.

    After every turn, the re-wakes the SME asked for are scheduled and its sign-off and
    advice requests are enqueued as wakes for their targets. Given a delegator, the turn's
    final message goes back as the reply to each delegation it answered. Given chat
    follow-ups, a re-wake asked for while answering a chat message reports back into that
    chat thread, and a delegation reply is recorded in the chat thread that sent it, whose
    caller's next turn reports there what came of it. Given launches, each subagent the
    turn spawned remembers the turn's issue, chat threads and delegations, so the turn its
    finished wake starts reports to the same places. Given a swarm store, it is told the
    same, so the local UI can link each subagent to its issue, chat threads and delegations.
    """

    def __init__(  # noqa: PLR0913
        self,
        inner: Runtime,
        tools: SmeTools,
        queue: LockQueue,
        *,
        chat: ChatFollowUps | None = None,
        delegator: LocalDelegator | None = None,
        launches: SubagentLaunches | None = None,
        swarm: SqliteSubagentStore | None = None,
    ) -> None:
        """Wrap a runtime.

        Args:
            inner: The runtime that runs each turn.
            tools: The toolset factory the inner runtime was given.
            queue: The queue to schedule follow-up wakes on.
            chat: Ties re-wakes to the chat threads they follow up on, or None for none.
            delegator: Sends each finished turn's reply back to the delegations it
                answered, or None for none.
            launches: What each subagent's launching turn was working on, or None to
                remember nothing.
            swarm: Where each spawned subagent's launch is also recorded, or None.
        """
        self._inner = inner
        self._tools = tools
        self._queue = queue
        self._deliver = lock_queue_sink(queue)
        self._chat = chat
        self._delegator = delegator
        self._launches = launches
        self._swarm = swarm

    async def preflight(self) -> RuntimeStatus:
        """Check the inner runtime.

        Returns:
            The inner runtime's status.
        """
        return await self._inner.preflight()

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Run a turn, then schedule what its tools asked for.

        Args:
            wake: The wake to handle.
            session: The session to resume, or None to start one.

        Returns:
            The inner runtime's result.
        """
        self._tools.expect(wake)
        result: TurnResult | None = None
        try:
            result = await self._inner.run_turn(wake, session)
            return result
        finally:
            toolset = self._tools.take(wake.agent_id)
            rewakes = () if toolset is None else toolset.rewakes
            for rewake in rewakes:
                await schedule_rewake(self._queue, rewake)
            if toolset is not None and toolset.requests:
                await self._deliver(toolset.requests)
            taken = wake if result is None else with_absorbed(wake, result)
            launches = (
                ()
                if self._launches is None
                else self._launches.take(event.event_id for event in taken.events)
            )
            await self._reply(wake, result, launches)
            await self._follow_up(wake, result, rewakes, launches)
            if toolset is not None and toolset.spawned:
                await self._launched(wake, result, toolset.spawned, launches)

    async def _reply(
        self, wake: Wake, result: TurnResult | None, launches: Sequence[SubagentLaunch]
    ) -> None:
        """Send a turn's final message back to the delegations it answered.

        Args:
            wake: The wake the turn started from.
            result: The turn's result, or None if the turn raised.
            launches: The launches of the finished subagents that woke it.
        """
        if self._delegator is None:
            return
        upstream = tuple(dict.fromkeys(p for launch in launches for p in launch.parents))
        try:
            queued = await self._delegator.settle(wake, result, upstream)
        except sqlite3.Error:
            logger.exception("cannot send %s's reply back to its delegations", wake.agent_id)
            return
        if self._chat is None:
            return
        for reply in queued:
            entry = reply.entry
            try:
                if not reply.further and entry.answer is not None:
                    await self._chat.answered(entry.delegation_id, entry.answer)
                await self._chat.replied(reply.event_id, entry)
            except sqlite3.Error:
                logger.exception("cannot record delegation %s's reply", entry.delegation_id)

    async def _follow_up(
        self,
        wake: Wake,
        result: TurnResult | None,
        rewakes: Sequence[Rewake],
        launches: Sequence[SubagentLaunch],
    ) -> None:
        """Carry a turn's chat threads to its re-wakes and post a follow-up's reply.

        Args:
            wake: The wake the turn started from.
            result: The turn's result, or None if the turn raised.
            rewakes: The re-wakes the turn asked for.
            launches: The launches of the finished subagents that woke it.
        """
        if self._chat is None:
            return
        inherited = tuple(dict.fromkeys(o for launch in launches for o in launch.origins))
        try:
            await self._chat.settle(wake, result, rewakes, inherited)
        except sqlite3.Error:
            logger.exception("cannot post %s's follow-up into its chat thread", wake.agent_id)

    async def _launched(
        self,
        wake: Wake,
        result: TurnResult | None,
        spawned: Sequence[tuple[str, str, IssueKey | None]],
        launches: Sequence[SubagentLaunch],
    ) -> None:
        """Remember what a turn was working on for each subagent it spawned.

        A subagent spawned while handling another SME's delegation reports through that
        delegation's caller, so it carries no chat threads of its own. A subagent the SME
        named an issue for reports on that issue; any other on the issue of the wake.

        Args:
            wake: The wake the turn started from.
            result: The turn's result, or None if the turn raised.
            spawned: The subagents, as repository, name and the issue named for it.
            launches: The launches of the finished subagents that woke the turn.
        """
        if self._launches is None:
            return
        taken = wake if result is None else with_absorbed(wake, result)
        session, issue = wake_session(taken)
        inherited_parents = (p for launch in launches for p in launch.parents)
        inherited_origins = tuple(o for launch in launches for o in launch.origins)
        parents: tuple[str, ...] = ()
        origins: tuple[str, ...] = ()
        try:
            if self._delegator is not None:
                parents = await self._delegator.parents_for(taken)
            parents = tuple(dict.fromkeys((*parents, *inherited_parents)))
            if self._chat is not None and not parents:
                origins = await self._chat.origins(wake, result, inherited_origins)
        except sqlite3.Error:
            logger.exception("cannot read what %s's turn was working on", wake.agent_id)
        launch = SubagentLaunch(
            issue=session.issue if session is not None else issue,
            origins=origins,
            parents=parents,
        )
        for repo, name, own in spawned:
            placed = launch if own is None else replace(launch, issue=own)
            self._launches.launched(wake.agent_id, repo, name, placed)
            if self._swarm is None:
                continue
            try:
                await self._swarm.launched(wake.agent_id, repo, name, placed)
            except sqlite3.Error:
                logger.exception("cannot record the launch of subagent %s", name)


def overridden_manifest(manifest: Manifest, levels: Mapping[str, Autonomy]) -> Manifest:
    """Apply runtime autonomy overrides to the manifest's scopes.

    Args:
        manifest: The scope manifest.
        levels: The overriding level by scope id.

    Returns:
        The manifest with each overridden scope at its overriding level.
    """
    scopes = tuple(
        replace(scope, autonomy=levels[scope.id]) if scope.id in levels else scope
        for scope in manifest.scopes
    )
    return replace(manifest, scopes=scopes)


def overridden_profiles(  # noqa: PLR0913, PLR0917
    registry: RegistryStore,
    manifest: Manifest,
    overrides: FileAutonomyOverrides,
    directives: DirectiveResolver | None = None,
    rules: RulesResolver | None = None,
    tree: DirectoryReader | None = None,
    conventions: ConventionsResolver | None = None,
) -> ProfileResolver:
    """Resolve each SME's profile with the autonomy overrides in force at its turn.

    The system prompt then describes the same autonomy the tools enforce, followed by its
    primary repository's CLAUDE.md conventions when a reader finds any.

    Args:
        registry: The SME registry.
        manifest: The scope manifest.
        overrides: The runtime autonomy overrides, read afresh for every turn.
        directives: Reads each SME's directive from the tracker for every turn, or None
            to use the manifest descriptions.
        rules: Reads each SME's operating rules for every turn, or None for none.
        tree: Reads the SME tree listed in the workspace hub's prompt, or None.
        conventions: Reads each SME's repository conventions for every turn, or None to
            leave them out.

    Returns:
        The profile resolver.
    """

    async def resolve(agent_id: AgentId) -> TurnProfile:
        """Resolve one SME's profile.

        Args:
            agent_id: The SME.

        Returns:
            Its model and system prompt.
        """
        current = overridden_manifest(manifest, await overrides.levels())
        profile = await registry_profiles(
            registry, current, directives=directives, rules=rules, tree=tree
        )(agent_id)
        if conventions is None:
            return profile
        files = await conventions(agent_id)
        return replace(profile, system_prompt=with_repo_conventions(profile.system_prompt, files))

    return resolve


@dataclass(frozen=True, slots=True)
class RuntimeInputs:
    """Everything local mode hands the runtime it runs turns on.

    Attributes:
        config: The model and auth mode.
        credentials: The Agent SDK's credential.
        sessions: The store transcripts are mirrored into.
        profiles: Resolves each SME's model and system prompt.
        workdir: Maps an SME to its working directory.
        tools: Builds each turn's toolset.
        grants: Resolves what each SME's tool profile grants, or None for the minimal
            environment.
        observers: Opens an observer for each turn that streams its events, if any.
        inbox: Hands a running turn the events that arrive for its SME, if any.
    """

    config: RuntimeConfig
    credentials: CredentialProvider
    sessions: SessionStore
    profiles: ProfileResolver
    workdir: WorkdirResolver
    tools: SmeTools
    grants: GrantResolver | None = None
    observers: TurnObservers | None = None
    inbox: TurnInbox | None = None


type RuntimeFactory = Callable[[RuntimeInputs], Runtime]


def agent_sdk_runtime(inputs: RuntimeInputs) -> Runtime:
    """Build the Agent SDK runtime, the one `omnissiah up` uses by default.

    Args:
        inputs: The runtime's configuration and collaborators.

    Returns:
        The runtime.
    """
    return AgentSdkRuntime(
        inputs.config,
        inputs.credentials,
        inputs.sessions,
        inputs.profiles,
        workdir=inputs.workdir,
        tools=inputs.tools,
        grants=inputs.grants,
        observers=inputs.observers,
        inbox=inputs.inbox,
    )


class RegistrySyncPoller:
    """Syncs the registry with the tracker and the manifest on an interval.

    When the project scopes the manifest's team scopes derive or mark completed differ from
    the ones local mode was wired with, such as when a project is added, completed,
    canceled, archived or labelled out, the poller calls `on_rescoped` so local mode is
    wired again with the new scopes.
    """

    def __init__(
        self,
        tracker: Tracker,
        store: SqliteRegistryStore,
        manifest: Manifest,
        interval: timedelta = REGISTRY_SYNC_INTERVAL,
        wired: tuple[ManifestScope, ...] = (),
    ) -> None:
        """Create the poller.

        Args:
            tracker: The tracker to list projects and initiatives from.
            store: The registry, without overrides, so an override is never a change.
            manifest: The scope manifest, without derived scopes.
            interval: The wait between syncs.
            wired: The derived and completed-marked project scopes local mode was wired
                with, as `covered_scopes` lists them.
        """
        self._tracker = tracker
        self._store = store
        self._manifest = manifest
        self._interval = interval
        self._wired = wired
        self.on_rescoped: Callable[[], None] | None = None

    @property
    def interval(self) -> timedelta:
        """The wait between syncs."""
        return self._interval

    async def poll_once(self) -> None:
        """Sync once, log what changed, and report a change to the derived scopes."""
        result = await sync_and_log(self._tracker, self._store, self._manifest)
        if result.covered != self._wired and self.on_rescoped is not None:
            logger.info(
                "derived project scopes changed; rewiring",
                extra={"scopes": [scope.id for scope in result.covered]},
            )
            self._wired = result.covered
            self.on_rescoped()


async def sync_and_log(tracker: Tracker, store: RegistryStore, manifest: Manifest) -> RegistrySync:
    """Sync the registry and log its changes and orphaned scopes.

    Args:
        tracker: The tracker to list projects and initiatives from.
        store: The registry to update.
        manifest: The scope manifest.

    Returns:
        The sync's outcome, including the project scopes team scopes derived.
    """
    result = await sync_registry(tracker, store, manifest)
    logger.info(
        "registry synced",
        extra={
            "smes": len(result.smes),
            "changes": [change.agent_id for change in result.changes],
            "orphaned_scopes": list(result.orphaned_scopes),
            "derived_scopes": [scope.id for scope in result.derived],
        },
    )
    return result


def tracker_scopes(smes: Sequence[Sme]) -> dict[AgentId, Scope]:
    """Give each live SME the slice of the tracker its events are routed by.

    A project's SME owns the project's issues. An initiative's SME owns the issues of its
    child projects, and owns none while it has no live child. An SME paused because the
    manifest does not name it is routed nothing, so no backlog builds up for it; once it
    is listed or resumed, its scope is routed again from the next poll on.

    Args:
        smes: The registry's SMEs.

    Returns:
        Each non-retired SME that owns any issues and is not paused by the manifest, with
        its scope.
    """
    live = {sme.agent_id: sme for sme in smes if sme.status is not SmeStatus.RETIRED}
    scopes: dict[AgentId, Scope] = {}
    for sme in live.values():
        if sme.paused_by is PauseOrigin.MANIFEST:
            continue
        if sme.tracker.kind is TrackerScopeKind.PROJECT:
            projects = frozenset({sme.tracker.id})
        else:
            projects = frozenset(
                live[child].tracker.id
                for child in sme.children
                if child in live and live[child].tracker.kind is TrackerScopeKind.PROJECT
            )
        if projects:
            scopes[sme.agent_id] = Scope(project_ids=projects)
    return scopes


def registry_scopes(registry: RegistryStore) -> Callable[[], Awaitable[Mapping[AgentId, Scope]]]:
    """Read every live SME's tracker scope from the registry, for a poller to route by.

    Args:
        registry: The SME registry.

    Returns:
        A provider that reads the registry again on every call.
    """

    async def scopes() -> Mapping[AgentId, Scope]:
        """Read the scopes now.

        Returns:
            Each live SME's scope, by agent ID.
        """
        return tracker_scopes(await registry.list_smes())

    return scopes


def summons_owners(smes: Sequence[Sme]) -> list[tuple[AgentId, Scope]]:
    """Order the enabled scope SMEs a summons may wake, most specific first.

    A project's SME comes before the initiative SMEs whose scopes also hold its issues,
    so a summons on a project's issue wakes the project's SME. Ties go by agent ID.

    Args:
        smes: The registry's SMEs.

    Returns:
        Each SME `tracker_scopes` routes by, with its scope: project SMEs first.
    """
    kinds = {sme.agent_id: sme.tracker.kind for sme in smes}
    scopes = tracker_scopes(smes)
    return sorted(
        scopes.items(),
        key=lambda item: (kinds[item[0]] is not TrackerScopeKind.PROJECT, item[0]),
    )


def area_default_owner(
    config: OwnershipConfig | None, issue: Issue, smes: Sequence[Sme], manifest: Manifest
) -> AgentId | None:
    """Find the SME of the area scope that works an issue, by its project and then its team.

    Args:
        config: The ownership config in force, or None if there is none.
        issue: The issue, which sits in no enabled scope.
        smes: The registry's SMEs.
        manifest: The scope manifest, so `OwnershipConfig.route_issue` can match the
            issue's project to a scope and its team to a team scope.

    Returns:
        The enabled SME serving the scope `OwnershipConfig.route_issue` picks, first by
        agent ID, or None when no area owns the issue or that scope has no enabled SME.
    """
    if config is None:
        return None
    scope_id = config.route_issue(issue.team_key, issue.project_id, manifest)
    if scope_id is None:
        return None
    enabled = {agent_id for agent_id, _ in summons_owners(smes)}
    serving = sorted(
        sme.agent_id for sme in smes if sme.agent_id in enabled and scope_id in sme.scope_ids
    )
    return serving[0] if serving else None


def team_owner(issue: Issue, smes: Sequence[Sme]) -> AgentId | None:
    """Find the team hub SME for an issue that belongs to no project.

    Args:
        issue: The issue, which sits in no enabled scope.
        smes: The registry's SMEs.

    Returns:
        The SME of the opted-in team scope whose key is the issue's team, matched
        case-insensitively, when the issue has no project and that SME is neither retired
        nor paused by the manifest; otherwise None.
    """
    if issue.project_id is not None:
        return None
    key = issue.team_key.casefold()
    candidates = sorted(
        sme.agent_id
        for sme in smes
        if sme.tracker.kind is TrackerScopeKind.TEAM
        and sme.tracker.id.casefold() == key
        and sme.status is not SmeStatus.RETIRED
        and sme.paused_by is not PauseOrigin.MANIFEST
    )
    return candidates[0] if candidates else None


def hub_owner(
    config: OwnershipConfig | None,
    issue: Issue,
    smes: Sequence[Sme],
    routed: AgentId,
    manifest: Manifest,
) -> AgentId | None:
    """Find the hub SME a summons goes to instead of the SME it was routed to.

    Args:
        config: The ownership config in force, or None if there is none.
        issue: The summoned issue.
        smes: The registry's SMEs.
        routed: The SME scope routing picked, or the ad-hoc SME.
        manifest: The scope manifest, with any derived scopes.

    Returns:
        The workspace hub SME when one is enabled, an ownership config is in force, and
        the issue is cross-area, or unowned and headed for the ad-hoc SME; otherwise None.
    """
    hub = workspace_sme(smes)
    if hub is None or config is None:
        return None
    routing = route_ticket(config, issue, sme_project_scopes(smes), manifest=manifest)
    if routing.reason is HubReason.CROSS_AREA:
        return hub
    if routing.reason is HubReason.UNOWNED and routed == ADHOC_AGENT_ID:
        return hub
    return None


def summons_router(
    registry: RegistryStore,
    ledger: SummonsLedger,
    areas: Callable[[], Awaitable[OwnershipConfig | None]] | None = None,
    manifest: Manifest | None = None,
) -> SummonsRouter:
    """Route each summons to its scope SME, or to the ad-hoc SME, and remember it.

    The registry is read afresh for every summons, so a scope opted in or out applies to
    the next one. The issue is recorded against the SME it wakes, so that SME's tools may
    act on it and its follow-ups keep reaching it after the issue leaves every scope. An
    issue in no enabled scope that an area owns wakes the SME of the area scope
    `OwnershipConfig.route_issue` picks, by the issue's project and then its team scope,
    instead of the ad-hoc SME. An issue in no project of a team that a team scope
    opts in wakes that team's hub SME (`team_owner`). When the manifest configures a
    workspace hub SME and an ownership config is in force, an issue that spans areas, or
    that no area owns, wakes the hub instead (`hub_owner`). Any summons still headed for
    the ad-hoc SME, on an issue in no project or in a project no SME owns, wakes the
    workspace hub when one is enabled, with or without an ownership config, so the hub
    can plan it. A summons a person made wakes the root SME (`omnissiah.core.root_input`),
    which delegates to the SME routing picked; both are recorded, so that SME's tools may
    act on the issue it is delegated.

    Args:
        registry: The SME registry.
        ledger: Where each summoned issue is recorded.
        areas: Reads the ownership config in force afresh, or None to route without areas.
        manifest: The scope manifest whose team and project scopes work each area, or
            None for one with no scopes, so no summons is routed to an area.

    Returns:
        The router a tracker poller hands each summons to.
    """
    known = Manifest(version=1, scopes=()) if manifest is None else manifest

    async def route(summons: Summons) -> Event:
        """Route one summons.

        Args:
            summons: The summons.

        Returns:
            The event that wakes the SME it was routed to.
        """
        smes = await registry.list_smes()
        event = route_summons(summons, summons_owners(smes))
        team = team_owner(summons.issue, smes) if event.agent_id == ADHOC_AGENT_ID else None
        if team is not None:
            event = summons_event(summons, team)
        config = None if areas is None else await areas()
        hub = hub_owner(config, summons.issue, smes, event.agent_id, known)
        if hub is not None:
            event = summons_event(summons, hub)
        elif event.agent_id == ADHOC_AGENT_ID:
            owner = area_default_owner(config, summons.issue, smes, known)
            if owner is None:
                owner = workspace_sme(smes)
            if owner is not None:
                event = summons_event(summons, owner)
        await ledger.record(event.agent_id, summons.issue.key, summons.occurred_at)
        root = workspace_sme(smes)
        if root is None or not is_human(summons.actor) or root == event.agent_id:
            return event
        await ledger.record(root, summons.issue.key, summons.occurred_at)
        return summons_event(summons, root)

    return route


def mention_aliases(
    areas: Callable[[], Awaitable[OwnershipConfig | None]] | None,
) -> AliasProvider | None:
    """Read the installation's mention aliases from the ownership config in force.

    Args:
        areas: Reads the ownership config in force afresh, or None when there is none.

    Returns:
        The provider a poller reads the aliases from on every poll, or None for none.
    """
    if areas is None:
        return None
    read = areas

    async def aliases() -> frozenset[str]:
        """Read the aliases now.

        Returns:
            The configured aliases, or none when no ownership config is stored.
        """
        config = await read()
        return frozenset() if config is None else frozenset(config.mention_aliases)

    return aliases


def summons_only_sink(sink: EventSink) -> EventSink:
    """Drop the events that say an issue entered a scope, since entering wakes nothing.

    Args:
        sink: Where the other events are delivered.

    Returns:
        The filtering sink. A page left empty is not delivered.
    """

    async def deliver(events: Sequence[Event]) -> None:
        """Deliver the page without its scope-entry events.

        Args:
            events: One polled page of events.
        """
        kept = without_scope_entries(events)
        if kept:
            await sink(kept)

    return deliver


def holds_open_work(issue: Issue, actor: Actor) -> bool:
    """Report whether an issue is started work assigned or delegated to an actor.

    Args:
        issue: The issue.
        actor: The actor Omnissiah acts as on the tracker.

    Returns:
        True if the issue is in a started status and its assignee or delegate is the actor.
    """
    holders = {held.actor_id for held in (issue.assignee, issue.delegate) if held is not None}
    return issue.status.category is StatusCategory.STARTED and actor.actor_id in holders


def tracker_open_work(tracker: Tracker, registry: RegistryStore) -> OpenWork:
    """Check the tracker for an SME's open work, for the supervisor's default re-wake.

    A project's SME has open work while an issue in its project is started and assigned
    or delegated to Omnissiah's tracker actor. An initiative's SME owns no issues of its
    own, so it never has open work: its child projects' SMEs are re-woken for theirs.
    A retired SME, or one paused by the manifest, has none either.

    Args:
        tracker: The tracker to read issues and Omnissiah's actor from.
        registry: The SME registry, read afresh on every check.

    Returns:
        The open-work check.
    """

    async def open_work(agent_id: AgentId) -> bool:
        """Check one SME now.

        Args:
            agent_id: The SME whose turn completed.

        Returns:
            True if the SME still holds started work.
        """
        smes = await registry.list_smes()
        projects = [sme for sme in smes if sme.tracker.kind is TrackerScopeKind.PROJECT]
        scope = tracker_scopes(projects).get(agent_id)
        if scope is None:
            return False
        actor = await tracker.whoami()
        return any(holds_open_work(issue, actor) for issue in await tracker.list_scope(scope))

    return open_work


def traffic_policies(
    tracker: Tracker, registry: RegistryStore, manifest: Manifest
) -> PolicyResolver:
    """Resolve each SME's traffic policy from the manifest scopes it serves.

    An SME serving several scopes gets the strictest of their policies, and one serving
    none gets the default. Omnissiah's own tracker actor is always one of its own
    actors, so its comments and edits never wake an SME. The GitHub poller already drops
    changes the App made, by its slug.

    Args:
        tracker: The tracker, asked once for the actor Omnissiah acts as.
        registry: The SME registry, read afresh at every wake.
        manifest: The scope manifest.

    Returns:
        The resolver.
    """
    known = {scope.id: scope for scope in manifest.scopes}
    own: list[frozenset[str]] = []

    async def resolve(agent_id: AgentId) -> TrafficPolicy:
        """Resolve one SME's policy.

        Args:
            agent_id: The SME.

        Returns:
            Its policy, with Omnissiah's own tracker actor among its own actors.
        """
        if not own:
            own.append(frozenset({(await tracker.whoami()).actor_id}))
        smes = {sme.agent_id: sme for sme in await registry.list_smes()}
        sme = smes.get(agent_id)
        scope_ids = sme.scope_ids if sme is not None else ()
        policy = combined_policy(known[i].traffic for i in scope_ids if i in known)
        return replace(policy, own_actor_ids=policy.own_actor_ids | own[0])

    return resolve


@dataclass(frozen=True, slots=True)
class PollerInputs:
    """What `build_pollers` wires the configured pollers to.

    Attributes:
        config: The local configuration.
        manifest: The scope manifest.
        registry: The SME registry, read for routing scopes.
        queue: The queue events are delivered to, unshaped when `shaper` is None.
        tracker_credentials: The tracker token's provider.
        linear: The Linear client, when the tracker is Linear.
        http: The HTTP client for GitHub.
        shaper: Shapes each SME's wakes onto the queue, or None to enqueue them as they
            come.
        redactor: Where the GitHub App registers its key and every token it mints, or
            None to register them nowhere. Unused when `github_app` is given.
        github_app: The GitHub App to poll as, or None to build one from the config.
        stop: Told of every polled event before it is enqueued, so a human's stop
            cancels the running turn it is for, or None to stop only between turns.
        github_events: Also sees every GitHub event before it is delivered, or None.
        ledger: Where the tracker poller's summons router records each summoned issue,
            and where it reads the out-of-scope issues it keeps watching, or None.
        areas: Reads the ownership config in force, so a summons on an area team's issue
            in no scope wakes the area's team or project SME, its mention aliases summon
            as Omnissiah's own handle does, and a pull request wakes one SME in each area
            that owns its files, or None to route without areas or aliases.
        footprints: Where the GitHub poller learns and reads project footprints, or None
            to route pull requests by linked issue and team alone.
        issues: Fetches the issues a pull request names, so its linked issues pick the
            project that works it, or None to ignore linked issues.
        watches: The SMEs' interest watches, which consult each watcher once per pull
            request head, or None to consult no one.
        finished: Records each pull request the GitHub poller sees merged or closed, so
            no other event about it reaches the queue, or None to keep them all.
    """

    config: LocalConfig
    manifest: Manifest
    registry: RegistryStore
    queue: LockQueue
    tracker_credentials: CredentialProvider
    linear: LinearClient | None
    http: httpx.AsyncClient
    shaper: TrafficShaper | None = None
    redactor: Redactor | None = None
    github_app: GitHubAppAuth | None = None
    stop: StopBoard | None = None
    github_events: EventSink | None = None
    ledger: SummonsLedger | None = None
    areas: Callable[[], Awaitable[OwnershipConfig | None]] | None = None
    footprints: FootprintStore | None = None
    issues: IssueLookup | None = None
    watches: WatchStore | None = None
    finished: FinishedPulls | None = None


def root_input_sink(sink: EventSink, registry: RegistryStore) -> EventSink:
    """Send the comments, mentions and delegations people make to the root SME.

    Machine events pass through to the SMEs they were routed to (`to_root`). The root is
    read from the registry for every page, so enabling or retiring it applies at once.

    Args:
        sink: Where the events are delivered.
        registry: The SME registry the root is read from.

    Returns:
        The retargeting sink.
    """

    async def deliver(events: Sequence[Event]) -> None:
        """Retarget a page's human input to the root, then deliver it.

        Args:
            events: One polled page of events.
        """
        root = workspace_sme(await registry.list_smes()) if events else None
        await sink(to_root(events, root))

    return deliver


def noticing_sink(sink: EventSink, board: StopBoard) -> EventSink:
    """Show every page of events to a stop board before delivering it.

    Args:
        sink: Where the events are delivered.
        board: Cancels the running turn of each agent a stop event is for.

    Returns:
        The sink, noticing stops first.
    """

    async def deliver(events: Sequence[Event]) -> None:
        """Signal the stops among the events, then deliver them.

        Args:
            events: One polled page of events.
        """
        board.notice(events)
        await sink(events)

    return deliver


def linear_source(
    client: LinearClient,
    registry: RegistryStore,
    ledger: SummonsLedger | None,
    areas: Callable[[], Awaitable[OwnershipConfig | None]] | None = None,
    manifest: Manifest | None = None,
) -> LinearEventSource:
    """Build the Linear poller, routing its summonses through the ledger when there is one.

    Args:
        client: The Linear client.
        registry: The SME registry, read for routing scopes and summons owners.
        ledger: Where each summons is recorded and the ad-hoc SME's issues are read, or
            None to route summonses by scope alone.
        areas: Reads the ownership config in force, or None to route without areas.
        manifest: The scope manifest whose team and project scopes work each area, or None.

    Returns:
        The Linear event source.
    """
    scopes = registry_scopes(registry)
    aliases = mention_aliases(areas)
    if ledger is None:
        return LinearEventSource(client, scopes, aliases=aliases)
    return LinearEventSource(
        client,
        scopes,
        summons=summons_router(registry, ledger, areas, manifest),
        summoned=partial(ledger.summoned, ADHOC_AGENT_ID),
        aliases=aliases,
    )


def standupless_source(inputs: PollerInputs) -> StanduplessPoller:
    """Build the Standupless poller, routing its summonses through the ledger when there is one.

    Args:
        inputs: The configuration and collaborators: the workspace config, the tracker
            token's provider, the SME registry, the summons ledger, the ownership areas
            and the scope manifest whose team and project scopes work each area.

    Returns:
        The Standupless poller.
    """
    config = inputs.config
    credentials = inputs.tracker_credentials
    registry = inputs.registry
    ledger = inputs.ledger
    areas = inputs.areas
    manifest = inputs.manifest
    scopes = registry_scopes(registry)
    aliases = mention_aliases(areas)
    if ledger is None:
        return StanduplessPoller(standupless_config(config), credentials, scopes, aliases=aliases)
    return StanduplessPoller(
        standupless_config(config),
        credentials,
        scopes,
        router=summons_router(registry, ledger, areas, manifest),
        summoned=partial(ledger.summoned, ADHOC_AGENT_ID),
        aliases=aliases,
    )


async def build_pollers(inputs: PollerInputs, stack: AsyncExitStack) -> list[Poller]:
    """Wire the tracker poller, and the GitHub poller when configured, to the queue.

    The GitHub poller watches the manifest's repositories and every repository the App is
    installed on. A pull request wakes the SMEs whose manifest scopes own its files and,
    with an ownership config in force, the SME of each owning area's linked or footprint
    project, else its team, never a team's hub alongside its own project SME. A pull
    request another App opened wakes no owner. A mention of the App on a pull request no
    scope owns wakes the ad-hoc SME. A comment, mention or delegation a person makes wakes
    the root SME instead, when there is one. Once a pull request merges or closes, only
    its merge or close reaches the queue, and only when this App opened it.

    Args:
        inputs: The configuration and collaborators.
        stack: Closes each poller's connections when `up` exits.

    Returns:
        The pollers, each delivering its events to the queue through the shaper, less
        any event that only says an issue entered a scope.
    """
    config = inputs.config
    cursors = config.data_dir / "cursors"
    sink = lock_queue_sink(inputs.queue) if inputs.shaper is None else shaped_sink(inputs.shaper)
    sink = summons_only_sink(sink)
    if inputs.stop is not None:
        sink = noticing_sink(sink, inputs.stop)
    sink = root_input_sink(sink, inputs.registry)
    pollers: list[Poller] = []
    if inputs.linear is not None:
        source = linear_source(
            inputs.linear, inputs.registry, inputs.ledger, inputs.areas, inputs.manifest
        )
        pollers.append(linear_poll_loop(source, CursorFile(cursors / "linear.cursor"), sink))
    else:
        workspace = config.tracker.workspace_id or ""
        poller = standupless_source(inputs)
        stack.push_async_callback(poller.aclose)
        cursor = CursorFile(cursors / f"standupless-{workspace}.cursor")
        pollers.append(standupless_poll_loop(poller, cursor, sink))
    repos = sorted({rule.repo for scope in inputs.manifest.scopes for rule in scope.repos})
    if config.github is not None:
        app = inputs.github_app
        if app is None:
            app = github_app(config.github, inputs.http, inputs.redactor)
        github = GitHubPoller(
            [RepoRef.parse(repo) for repo in repos],
            app,
            app_slug=config.github.app_slug,
            router=manifest_router(inputs.manifest),
            client=inputs.http,
            policy=PollPolicy(trusted_logins=config.github.trusted_logins),
            discover=app.installed_repos,
            mention_fallback=ADHOC_AGENT_ID,
            aliases=mention_aliases(inputs.areas),
            areas=pull_area_router(inputs),
            consults=pull_consulter(inputs),
            narrow=owner_narrower(inputs.manifest),
            finished=inputs.finished,
            openers=opener_finder(inputs.manifest),
        )
        queued = sink if inputs.finished is None else finished_sink(inputs.finished, sink)
        github_sink = (
            queued if inputs.github_events is None else tee_sink(inputs.github_events, queued)
        )
        pollers.append(PollLoop(github, CursorFile(cursors / "github.cursor"), github_sink))
    return pollers


def pull_area_router(inputs: PollerInputs) -> AreaRouter | None:
    """Build the router that wakes one SME in each area owning a pull request's files.

    Args:
        inputs: The manifest, the ownership areas, the footprint store and the issue
            lookup the router reads.

    Returns:
        The router, or None when no ownership config is wired.
    """
    if inputs.areas is None:
        return None
    return area_router(
        inputs.manifest, inputs.areas, footprints=inputs.footprints, issues=inputs.issues
    )


def pull_consulter(inputs: PollerInputs) -> Consulter | None:
    """Build the consulter that asks watching SMEs for advice on a pull request.

    Args:
        inputs: The watch store, the registry and the issue lookup the consulter reads.

    Returns:
        The consulter, or None when no watch store is wired.
    """
    if inputs.watches is None:
        return None
    registry = inputs.registry

    async def active() -> frozenset[AgentId]:
        """Read the SMEs whose watches still fire.

        Returns:
            Every SME that is not retired.
        """
        smes = await registry.list_smes()
        return frozenset(sme.agent_id for sme in smes if sme.status is not SmeStatus.RETIRED)

    return watch_consulter(inputs.watches, system_clock, active=active, issues=inputs.issues)


def merge_release_sink(merges: MergeLedger, sink: EventSink) -> EventSink:
    """Wake the SMEs whose deferred pull requests waited on one a person merged or closed.

    The merge tool releases the waits on a merge it makes itself, since the GitHub poller
    drops the App's own changes; this releases them for every other merge or close. A
    wait is dropped only after its event is handed to the sink, so a failure in between
    wakes the SME twice, which the event's stable id lets the queue fold, rather than never.

    Args:
        merges: The merge ledger holding the waits.
        sink: Where each released wait's `pr_mergeable` event is durably delivered.

    Returns:
        A sink for the GitHub poller's events.
    """
    finished = {WakeReason.PR_MERGED, WakeReason.PR_CLOSED}

    async def deliver(events: Sequence[Event]) -> None:
        """Release the waits on each merged or closed pull request.

        Args:
            events: Events from the GitHub poller.
        """
        for event in events:
            repo = event.source.removeprefix(GITHUB_SOURCE_PREFIX)
            if event.reason not in finished or event.pull_request is None or repo == event.source:
                continue
            waits = await merges.waiting_on(repo, event.pull_request)
            if not waits:
                continue
            closed = event.reason is WakeReason.PR_CLOSED
            await sink(
                [
                    released_event(wait, event.pull_request, event.occurred_at, closed=closed)
                    for wait in waits
                ]
            )
            await merges.forget(waits)

    return deliver


def finished_sink(finished: FinishedPulls, sink: EventSink) -> EventSink:
    """Drop events about pull requests that already merged or closed.

    Args:
        finished: The pull requests seen merged or closed.
        sink: Receives the events that may still wake their agents.

    Returns:
        A sink that keeps only the events `FinishedPulls.live` keeps.
    """

    async def deliver(events: Sequence[Event]) -> None:
        """Forward the live events.

        Args:
            events: The batch.
        """
        live = finished.live(events)
        if live:
            await sink(live)

    return deliver


def tee_sink(first: EventSink, then: EventSink) -> EventSink:
    """Deliver events to one sink and then another.

    Args:
        first: Sees each batch first.
        then: Receives each batch after.

    Returns:
        The combined sink.
    """

    async def deliver(events: Sequence[Event]) -> None:
        """Hand a batch to both sinks in turn.

        Args:
            events: The batch.
        """
        await first(events)
        await then(events)

    return deliver


def github_app(
    config: GitHubConfig, http: httpx.AsyncClient, redactor: Redactor | None
) -> GitHubAppAuth:
    """Build the GitHub App local mode acts as.

    Args:
        config: The App's settings.
        http: The HTTP client to call GitHub with.
        redactor: Where the App registers its key and every token it mints, or None.

    Returns:
        The App, reading its private key file before every token it mints.
    """
    return GitHubAppAuth(
        config.app_id,
        FilePrivateKey(config.private_key_file),
        client=http,
        redactor=redactor,
    )


@dataclass(frozen=True, slots=True)
class AwsClients:
    """The AWS clients exploratory QA reads stored credentials and signs tokens with.

    Attributes:
        secrets: Reads `aws-secrets-manager` account secrets.
        kms: Signs the identity tokens that create ephemeral e2e users.
    """

    secrets: SecretsManagerClient
    kms: KmsClient


def aws_clients(region: str | None = None) -> AwsClients:
    """Build the AWS clients from the default credential chain.

    No call is made until a secret is read or a token signed, so credentials can be
    short-lived and refreshed by the chain.

    Args:
        region: The AWS region, or None for the chain's configured region.

    Returns:
        The clients.
    """
    session = boto3.Session(region_name=region)
    secrets: Boto3SecretsManagerClient = session.client("secretsmanager")
    kms: KMSClient = session.client("kms")
    return AwsClients(secrets=secrets, kms=kms)


def qa_provisioner(
    *,
    aws: AwsClients,
    register: SecretRegistrar,
    http: httpx.AsyncClient,
    run_id: str,
    e2e: E2eUserConfig | None = None,
) -> RoutingProvisioner:
    """Build the provisioner that turns a QA charter's accounts into credentials.

    Stored accounts are read from the environment or Secrets Manager. Ephemeral accounts
    become Standupless e2e users created for this session and deleted after it.

    Args:
        aws: The AWS clients.
        register: Registers every password and token for redaction, such as `Redactor.add`.
        http: The HTTP client for the e2e user route.
        run_id: Identifies the session in every e2e user address.
        e2e: The deployment's e2e user route, or None to refuse ephemeral accounts.

    Returns:
        The provisioner, for `provisioned_accounts`.
    """
    readers: dict[SecretStore, SecretReader] = {
        SecretStore.ENVIRONMENT: EnvironmentSecretReader(),
        SecretStore.AWS_SECRETS_MANAGER: SecretsManagerReader(aws.secrets),
    }
    stored = StaticCredentialProvisioner(RoutingSecretReader(readers), register)
    if e2e is None:
        return RoutingProvisioner(stored=stored)
    ephemeral = E2eUserProvisioner(
        http=http,
        signer=KmsDigestSigner(aws.kms),
        config=e2e,
        register=register,
        run_id=run_id,
    )
    return RoutingProvisioner(stored=stored, ephemeral=ephemeral)


def local_open_work(
    inputs: UpInputs,
    tracker: Tracker,
    registry: RegistryStore,
    app: GitHubAppAuth | None,
    http: httpx.AsyncClient,
) -> OpenWork:
    """Check the tracker, and GitHub when an App is configured, for an SME's open work.

    Args:
        inputs: The configuration and collaborators.
        tracker: The tracker to read issues from.
        registry: The SME registry.
        app: The GitHub App, or None when none is configured.
        http: The HTTP client to call GitHub with.

    Returns:
        A check that finds started tracker work or an open pull request the SME owns.
    """
    tracker_work = tracker_open_work(tracker, registry)
    github = inputs.config.github
    if github is None or app is None:
        return tracker_work
    pulls = GitHubOpenPullRequests(inputs.manifest, app, app_slug=github.app_slug, client=http)
    return any_open_work(tracker_work, pulls)


def standupless_config(config: LocalConfig) -> StanduplessConfig:
    """Build the Standupless adapter's configuration.

    Args:
        config: The local configuration.

    Returns:
        Where to reach the configured workspace.
    """
    workspace = config.tracker.workspace_id or ""
    if config.tracker.api_url:
        return StanduplessConfig(workspace_id=workspace, api_url=config.tracker.api_url)
    return StanduplessConfig(workspace_id=workspace)


async def open_tracker(
    config: LocalConfig,
    credentials: KeychainCredentials,
    stack: AsyncExitStack,
    redactor: Redactor | None = None,
) -> tuple[Tracker, LinearClient | None]:
    """Open the configured tracker.

    Args:
        config: The local configuration.
        credentials: The tracker token's provider, or with `linear_auth = "app"` the Linear
            client secret's.
        stack: Closes the tracker's connections when `up` exits.
        redactor: Where each minted Linear token is registered, or None.

    Returns:
        The tracker, and the Linear client when the tracker is Linear.

    Raises:
        UpError: If the tracker token cannot be found, or Linear will not mint one.
    """
    if config.tracker.kind is TrackerKind.STANDUPLESS:
        tracker = StanduplessTracker(standupless_config(config), credentials)
        stack.push_async_callback(tracker.aclose)
        return tracker, None
    if linear_app(config):
        client = await linear_app_client(credentials, stack, redactor)
        return LinearTracker(client), client
    token = await credentials.resolve()
    if token is None:
        msg = "no Linear token in the keychain or the environment"
        raise UpError(msg)
    kind = (
        LinearTokenKind.OAUTH
        if config.tracker.linear_auth is LinearAuth.OAUTH
        else LinearTokenKind.API_KEY
    )
    client = LinearClient(token, token_kind=kind)
    stack.push_async_callback(client.aclose)
    return LinearTracker(client), client


async def tracker_identity(
    config: LocalConfig,
    credentials: KeychainCredentials,
    opener: TrackerOpener | None = None,
) -> Actor:
    """Ask the configured tracker who its credential acts as.

    Args:
        config: The local configuration.
        credentials: The tracker token's provider.
        opener: Opens the tracker, or None for `open_tracker`.

    Returns:
        The actor the credential acts as.

    Raises:
        UpError: If the tracker token cannot be found, or Linear will not mint one.
    """
    async with AsyncExitStack() as stack:
        open_with = open_tracker if opener is None else opener
        tracker, _ = await open_with(config, credentials, stack, Redactor())
        return await tracker.whoami()


async def linear_app_client(
    secret: KeychainCredentials,
    stack: AsyncExitStack,
    redactor: Redactor | None,
    oauth_url: str = LINEAR_OAUTH_URL,
) -> LinearClient:
    """Open a Linear client that mints and renews its own app-actor token.

    Args:
        secret: The Linear client secret's provider. The client ID is read from the same
            keychain service's `linear-client-id` account, else `LINEAR_CLIENT_ID`.
        stack: Closes the client's connections when `up` exits.
        redactor: Where each minted token is registered, or None.
        oauth_url: Linear's OAuth token endpoint.

    Returns:
        The client, holding a freshly minted token.

    Raises:
        UpError: If the client ID or secret cannot be found, or Linear will not mint.
    """
    client_secret = await secret.resolve()
    client_id = await replace(
        secret, account=LINEAR_CLIENT_ID_ACCOUNT, variable=LINEAR_CLIENT_ID_VAR
    ).resolve()
    if client_secret is None or client_id is None:
        msg = "no Linear client ID and secret in the keychain or the environment"
        raise UpError(msg)
    minting = await stack.enter_async_context(httpx.AsyncClient(timeout=DEFAULT_TIMEOUT_SECONDS))
    auth = AppActorAuth(
        client_id.reveal(),
        client_secret,
        http=minting,
        endpoint=oauth_url,
        on_mint=None if redactor is None else lambda token: redactor.add(token.reveal()),
    )
    try:
        token = await auth.token()
    except LinearTokenError as error:
        raise UpError(str(error)) from None
    client = LinearClient(
        token,
        token_kind=LinearTokenKind.OAUTH,
        http=httpx.AsyncClient(auth=auth, timeout=DEFAULT_TIMEOUT_SECONDS),
    )
    stack.push_async_callback(client.aclose)
    return client


def start_logging(
    data_dir: Path, redactor: Redactor, echo: TextIO | None = sys.stderr
) -> list[logging.Handler]:
    """Send the structured log to the data directory's log file and, optionally, a stream.

    Args:
        data_dir: The local-mode data directory.
        redactor: Masks credential values in every line.
        echo: Where else to write each line, or None for the file alone.

    Returns:
        The handlers installed on the root logger.
    """
    path = log_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a", encoding="utf-8")
    handlers = [configure_logging(stream=stream, redactor=redactor)]
    if echo is not None:
        handler = logging.StreamHandler(echo)
        handler.setFormatter(JsonFormatter(redactor))
        logging.getLogger().addHandler(handler)
        handlers.append(handler)
    return handlers


def stop_logging(handlers: Sequence[logging.Handler]) -> None:
    """Remove and close the handlers `start_logging` installed.

    Args:
        handlers: The handlers.
    """
    root = logging.getLogger()
    for handler in handlers:
        root.removeHandler(handler)
        handler.close()
        stream = getattr(handler, "stream", None)
        if stream is not None and stream not in (sys.stderr, sys.stdout):
            stream.close()


type TrackerOpener = Callable[
    [LocalConfig, KeychainCredentials, AsyncExitStack, Redactor],
    Awaitable[tuple[Tracker, LinearClient | None]],
]


@dataclass(frozen=True, slots=True)
class UpInputs:
    """What `assemble` builds local mode from.

    Attributes:
        config: The local configuration.
        manifest: The scope manifest.
        claude: The Agent SDK's credential provider.
        tracker_token: The tracker token's provider.
        redactor: The live credential values, masked from logs, check output and every
            tool write. The GitHub App adds its key and each token it mints.
        runtime_factory: Builds the runtime turns run on.
        tracker_opener: Opens the tracker.
        supervisor_config: The supervisor's scheduling, or None for the defaults.
        workspace_factory: Builds each repository's shared clone.
        launcher_factory: Builds the launcher for each SME's subagents.
    """

    config: LocalConfig
    manifest: Manifest
    claude: KeychainCredentials
    tracker_token: KeychainCredentials
    redactor: Redactor
    runtime_factory: RuntimeFactory = agent_sdk_runtime
    tracker_opener: TrackerOpener = open_tracker
    supervisor_config: SupervisorConfig | None = None
    workspace_factory: WorkspaceFactory = SyncingWorkspace.for_github
    launcher_factory: LauncherFactory = agent_sdk_launcher


type BudgetSwap = Callable[[LocalConfig, Manifest], None]


@dataclass(frozen=True, slots=True)
class Assembly:
    """Local mode wired from one set of settings.

    Attributes:
        supervisor: The supervisor, ready to serve.
        swap_budgets: Opens the daily budgets a changed config and manifest set and hands
            them to the supervisor for the next reservation.
        reload: Requests a rebuild once no subagent is left running.
    """

    supervisor: Supervisor
    swap_budgets: BudgetSwap
    reload: Callable[[], None]


async def assemble(inputs: UpInputs, stack: AsyncExitStack) -> Supervisor:
    """Open the stores and the tracker, sync the registry and wire the supervisor.

    Args:
        inputs: The configuration and collaborators.
        stack: Closes everything opened when local mode exits.

    Returns:
        The supervisor, ready to serve.
    """
    return (await assemble_up(inputs, stack)).supervisor


def open_ownership(
    config: LocalConfig, stack: AsyncExitStack, audit: AuditSink | None = None
) -> SqliteOwnershipStore:
    """Open the ownership config store.

    Args:
        config: The local settings, for the data dir.
        stack: Closes the store when `up` exits.
        audit: Where the store's writes, such as a startup migration, are recorded, or None.

    Returns:
        The store.
    """
    store = SqliteOwnershipStore(config.data_dir, audit)
    stack.callback(store.close)
    return store


async def migrate_ownership(store: SqliteOwnershipStore) -> None:
    """Store the ownership config in force again without the keys the format removed.

    Args:
        store: The ownership config store.
    """
    migrated = await store.migrate()
    if migrated is not None:
        logger.info(
            "ownership config migrated to v%d without area scopes and default scopes",
            migrated.version,
        )


def open_audit(config: LocalConfig, stack: AsyncExitStack) -> FanOutAuditSink:
    """Open the audit sink: the log, plus the SQLite store the UI and CLI read.

    Args:
        config: The local settings, for the data dir and the retention.
        stack: Closes the store when `up` exits.

    Returns:
        The sink that fans each event out to both.
    """
    stored = SqliteAuditSink(config.data_dir, retention=timedelta(days=config.audit_retention_days))
    stack.callback(stored.close)
    return FanOutAuditSink(LogAuditSink(), stored)


def open_repairs(config: LocalConfig, stack: AsyncExitStack) -> SqliteRepairLedger:
    """Open the ledger of each SME's repair attempts on its pull requests.

    Args:
        config: The configuration, naming the data directory.
        stack: Closes the ledger when local mode exits.

    Returns:
        The ledger.
    """
    repairs = SqliteRepairLedger(config.data_dir)
    stack.callback(repairs.close)
    return repairs


class _Closeable(Protocol):
    """A resource with a synchronous `close`."""

    def close(self) -> None:
        """Release the resource."""
        ...


def _closing[T: _Closeable](stack: AsyncExitStack, resource: T) -> T:
    """Register a resource to close when local mode exits.

    Args:
        stack: Closes everything opened when local mode exits.
        resource: The resource.

    Returns:
        The resource.
    """
    stack.callback(resource.close)
    return resource


async def _open_swarm(stack: AsyncExitStack, data_dir: Path) -> SqliteSubagentStore:
    """Open the subagent store and recover what the last run left unfinished.

    Args:
        stack: Closes the store when local mode exits.
        data_dir: The local-mode data directory.

    Returns:
        The store.
    """
    swarm = _closing(stack, SqliteSubagentStore(data_dir))
    await swarm.recover()
    return swarm


def _open_up_queue(
    stack: AsyncExitStack, data_dir: Path
) -> tuple[TracedLockQueue, LeaseInbox, SqliteLockQueue, SqliteJournal]:
    """Open the lock queue, traced and journaled, and the inbox that leases its events.

    Args:
        stack: Closes everything opened when local mode exits.
        data_dir: The data directory that holds the queue.

    Returns:
        The traced queue, the inbox over the same stored queue, the stored queue itself,
        which keeps why each wake is held, and the journal the queue writes to.
    """
    stored = _closing(stack, SqliteLockQueue(data_dir))
    journal = _closing(stack, SqliteJournal(data_dir))
    return TracedLockQueue(JournaledLockQueue(stored, journal)), LeaseInbox(stored), stored, journal


async def _open_up_tracker(
    inputs: UpInputs, stack: AsyncExitStack
) -> tuple[Tracker, LinearClient | None, Sequence[TrackerProject]]:
    """Open the tracker, check who it acts as, and list its projects.

    Args:
        inputs: The configuration and collaborators.
        stack: Closes everything opened when local mode exits.

    Returns:
        The tracker, its Linear client if it is Linear, and every project it holds.

    Raises:
        UpError: If the config requires an agent and the credential acts as a person.
    """
    config = inputs.config
    tracker, linear = await inputs.tracker_opener(
        config, inputs.tracker_token, stack, inputs.redactor
    )
    me = await tracker.whoami()
    problem = agent_identity_problem(config, me)
    if problem is not None:
        raise UpError(problem)
    warning = human_identity_warning(me, config.tracker.kind)
    if warning is not None:
        logger.warning(warning)
    return tracker, linear, await tracker.list_projects()


def _local_sessions(data_dir: Path) -> tuple[LocalSessionStore, LeaseFencedSessionStore]:
    """Open the stored agent sessions, and the view of them fenced by each turn's lease.

    Args:
        data_dir: The data directory that holds the sessions.

    Returns:
        The stored sessions, and the lease-fenced store over them.
    """
    stored = LocalSessionStore(data_dir)
    return stored, LeaseFencedSessionStore(stored, system_clock)


async def _open_up_http(
    inputs: UpInputs, stack: AsyncExitStack
) -> tuple[httpx.AsyncClient, GitHubAppAuth | None]:
    """Open the shared HTTP client, and the GitHub App local mode acts as if one is configured.

    Args:
        inputs: The configuration and collaborators.
        stack: Closes everything opened when local mode exits.

    Returns:
        The HTTP client, and the GitHub App or None.
    """
    http = await stack.enter_async_context(httpx.AsyncClient())
    github = inputs.config.github
    return http, None if github is None else github_app(github, http, inputs.redactor)


def _local_delegator(  # noqa: PLR0913
    stack: AsyncExitStack,
    data_dir: Path,
    *,
    store: SqliteRegistryStore,
    queue: LockQueue,
    stream: SqliteTurnStream,
    audit: AuditSink,
) -> tuple[LocalDelegator, WaitingTurns]:
    """Wire the delegator SMEs hand requests down the tree through, and its waiting turns.

    Args:
        stack: Closes the delegation store when local mode exits.
        data_dir: The data directory, which holds the open delegations.
        store: The SME registry, which is also the global kill switch.
        queue: The queue requests and their replies are enqueued on.
        stream: The turn stream, which keeps each request's thread and caller.
        audit: Where requests are recorded.

    Returns:
        The delegator, and the count of turns blocked on its answers.
    """
    waiting = WaitingTurns()
    delegator = LocalDelegator(
        registry=store,
        queue=queue,
        stream=stream,
        audit=audit,
        store=_closing(stack, SqliteDelegationStore(data_dir)),
        kill_switch=store,
        waiting=waiting,
    )
    return delegator, waiting


async def _open_up_pollers(
    inputs: PollerInputs,
    head: Sequence[Poller],
    shaper: TrafficShaper,
    stack: AsyncExitStack,
) -> tuple[list[Poller], ShapedLockQueue]:
    """Build the pollers and the queue the supervisor claims from, sharing finished pulls.

    The GitHub poller records each pull request it sees merged or closed, and the queue
    drops events about those pull requests from the wakes it hands out.

    Args:
        inputs: The pollers' configuration and collaborators.
        head: The pollers that run before the built ones.
        shaper: Shapes the wakes the queue hands out.
        stack: Closes everything opened when local mode exits.

    Returns:
        The pollers, and the shaped queue over `inputs.queue`.
    """
    finished = FinishedPulls()
    built = await build_pollers(replace(inputs, finished=finished), stack)
    return [*head, *built], ShapedLockQueue(FinishedPullQueue(inputs.queue, finished), shaper)


async def _open_up_ownership(
    config: LocalConfig, stack: AsyncExitStack
) -> tuple[FanOutAuditSink, SqliteOwnershipStore]:
    """Open the audit sink and the ownership store, migrating stored ownership forward.

    Args:
        config: The local configuration.
        stack: Closes both when local mode exits.

    Returns:
        The audit sink, and the ownership store it records to.
    """
    audit = open_audit(config, stack)
    ownership = open_ownership(config, stack, audit)
    await migrate_ownership(ownership)
    return audit, ownership


def _deferred_reload(
    stack: AsyncExitStack, supervisor: Supervisor, subagents: SubagentActivity
) -> DeferredReload:
    """Wire the supervisor's reload to wait for unfinished subagents.

    Args:
        stack: Drops a reload still waiting when local mode exits.
        supervisor: The supervisor whose reload is requested.
        subagents: The subagents a rebuild would stop.

    Returns:
        The reload to call for a config or scope change.
    """
    reload = DeferredReload(supervisor.request_reload, subagents)
    stack.push_async_callback(reload.close)
    return reload


async def assemble_up(inputs: UpInputs, stack: AsyncExitStack) -> Assembly:
    """Open the stores and the tracker, sync the registry and wire the supervisor.

    Everything is wired from the manifest's opted-in scopes only, so an opted-out scope
    gets no SME, owns no code, has its repositories polled only if another scope names
    them, and a summons on its issues goes to the ad-hoc SME. A team scope's derived
    project scopes are wired as if the manifest listed them; when the registry sync
    finds they changed, the supervisor drains and local mode is wired again.

    Args:
        inputs: The configuration and collaborators.
        stack: Closes everything opened when local mode exits.

    Returns:
        The supervisor, and how to swap its daily budgets.
    """
    listed = inputs.manifest.opted_in()
    config = inputs.config
    store = _closing(stack, SqliteRegistryStore(config.data_dir))
    queue, inbox, holds, journal = _open_up_queue(stack, config.data_dir)
    traffic = _closing(stack, SqliteTrafficStore(config.data_dir))
    ledger = _closing(stack, SqliteSummonsLedger(config.data_dir))
    merges = _closing(stack, SqliteMergeLedger(config.data_dir))
    watches = _closing(stack, SqliteWatchStore(config.data_dir))
    stored_sessions, sessions = _local_sessions(config.data_dir)
    tracker, linear, projects = await _open_up_tracker(inputs, stack)
    inputs = replace(inputs, manifest=derive_project_scopes(listed, projects))
    manifest = inputs.manifest
    shaper = TrafficShaper(queue, traffic, traffic_policies(tracker, store, manifest), system_clock)
    await sync_and_log(tracker, store, listed)
    overrides = FileAutonomyOverrides(overrides_path(config.data_dir))
    verifier = SubprocessVerifier(
        redactor=inputs.redactor, sandbox=check_sandbox(config, os.environ)
    )
    http, app = await _open_up_http(inputs, stack)
    runtime_config = RuntimeConfig(model=Model.OPUS.value, auth_mode=inputs.claude.auth_mode)
    audit, ownership = await _open_up_ownership(config, stack)
    subagents = LocalSubagents(
        inputs.launcher_factory,
        LauncherInputs(runtime_config, inputs.claude, manifest, audit),
        verifier,
        shaped_sink(shaper),
        launches=SubagentLaunches(),
        store=await _open_swarm(stack, config.data_dir),
    )
    stack.push_async_callback(subagents.close)
    repos = (
        None
        if config.github is None or app is None
        else LocalRepos(
            manifest, config.github, app, http, inputs.workspace_factory, subagents=subagents
        )
    )
    live = LiveSessions()
    mirror = TrackerAuditMirror(audit, tracker, live=live)
    stop = StopBoard()
    turn_stream = _closing(stack, SqliteTurnStream(config.data_dir))
    observers = StreamObservers(turn_stream)
    delegator, waiting = _local_delegator(
        stack, config.data_dir, store=store, queue=queue, stream=turn_stream, audit=audit
    )
    tree = TreeDirectory(manifest, tracker, registry=store, overrides=overrides)
    tools = SmeTools(
        store,
        tracker,
        manifest,
        mirror,
        overrides,
        verifier,
        inputs.redactor,
        repos,
        ledger,
        app_slug=None if config.github is None else config.github.app_slug,
        repairs=open_repairs(config, stack),
        repair_policy=RepairPolicy(max_attempts=config.repair_max_attempts),
        merges=merges,
        wakes=lock_queue_sink(queue),
        areas=ownership.current,
        constraints=_closing(stack, SqliteConstraintStore(config.data_dir)),
        watches=watches,
        delegations=LocalDelegations(delegator, tree, observers),
        planning=PlanningPolicy.for_manifest(
            manifest, opted_out_projects=opted_out_projects(projects)
        ),
    )
    workdir = local_workdir(config.data_dir)
    inner = inputs.runtime_factory(
        RuntimeInputs(
            config=runtime_config,
            credentials=inputs.claude,
            sessions=sessions,
            profiles=overridden_profiles(
                store,
                manifest,
                overrides,
                tracker_directives(tracker, clock=system_clock, audit=audit),
                operating_rules(
                    ownership.current,
                    LocalRuleReader(tracker, http, rule_protected_dirs(config)),
                    clock=system_clock,
                    manifest=manifest,
                    audit=audit,
                ),
                tree,
                conventions=(
                    None
                    if config.github is None
                    else clone_conventions(manifest, config.github.workspace_dir)
                ),
            ),
            workdir=workdir,
            tools=tools,
            grants=registry_grants(
                store, ownership.current, LocalCredentialSource(os.environ), inputs.redactor.add
            ),
            observers=observers,
            inbox=OpeningInbox(inbox, tools),
        )
    )
    poller_inputs = PollerInputs(
        config,
        manifest,
        store,
        queue,
        inputs.tracker_token,
        linear,
        http,
        shaper,
        inputs.redactor,
        app,
        stop=stop,
        github_events=tee_sink(
            subagents.release_merged, merge_release_sink(merges, lock_queue_sink(queue))
        ),
        ledger=ledger,
        areas=ownership.current,
        footprints=_closing(stack, SqliteFootprintStore(config.data_dir)),
        issues=tracker.get_issue,
        watches=watches,
    )
    registry_sync = RegistrySyncPoller(tracker, store, listed, wired=covered_scopes(manifest))
    pollers, shaped = await _open_up_pollers(
        poller_inputs, (registry_sync, InterruptPoller(turn_stream, stop)), shaper, stack
    )

    def budgets(config: LocalConfig, manifest: Manifest) -> tuple[Budget, BudgetPausedHook]:
        """Open the daily budgets a config and manifest set, warning of uncovered scopes.

        Args:
            config: The config, whose ceiling applies.
            manifest: The manifest, whose opted-in scopes' budgets apply.

        Returns:
            The budgets, which record spend even when nothing is capped, and the hook that
            comments on the issues they pause.
        """
        for problem in scope_budget_warnings(config, manifest):
            logger.warning("manifest: %s", problem)
        budget = open_budget(
            config, manifest, clock=system_clock, on_alarm=audited_alarms(audit, system_clock)
        )
        stack.callback(budget.close)
        return budget, BudgetNotices(budget, tracker).paused

    budget, notices = budgets(config, manifest)
    chat = ChatFollowUps(_closing(stack, SqliteChatStore(config.data_dir)), system_clock)
    follow_ups = FollowUpRuntime(
        inner,
        tools,
        shaped,
        chat=chat,
        delegator=delegator,
        launches=subagents.launches,
        swarm=subagents.store,
    )
    supervisor = Supervisor(
        queue=shaped,
        registry=store,
        sessions=sessions,
        runtime=JournaledRuntime(OperatorReplyRuntime(follow_ups, audit, inputs.redactor), journal),
        project_key=local_project_key(workdir),
        fenced=stored_sessions,
        pollers=pollers,
        config=inputs.supervisor_config,
        open_work=local_open_work(inputs, tracker, store, app, http),
        on_capped=shaper.note_capped,
        kill_switch=store,
        budget=budget,
        on_budget_paused=notices,
        stop=stop,
        progress=SessionProgress(tracker, live, inputs.redactor),
        turn_scope=mirror.turn,
        turn_leases=inbox,
        waiting=waiting,
        holds=holds,
    )
    reload = _deferred_reload(stack, supervisor, subagents)
    registry_sync.on_rescoped = reload

    def swap_budgets(config: LocalConfig, manifest: Manifest) -> None:
        """Hand the supervisor the daily budgets a changed config and manifest set.

        Args:
            config: The changed config.
            manifest: The changed manifest, opted-out scopes included.
        """
        supervisor.replace_budget(
            *budgets(config, derive_project_scopes(manifest.opted_in(), projects))
        )

    return Assembly(supervisor, swap_budgets, reload)


def up_inputs(  # noqa: PLR0913
    settings: Settings,
    environ: Mapping[str, str],
    keychain: Keychain,
    redactor: Redactor,
    *,
    runtime_factory: RuntimeFactory = agent_sdk_runtime,
    tracker_opener: TrackerOpener = open_tracker,
    supervisor_config: SupervisorConfig | None = None,
) -> UpInputs:
    """Resolve the credentials for a set of settings and gather what `assemble` needs.

    Args:
        settings: The config and manifest.
        environ: The process environment.
        keychain: The OS keychain.
        redactor: Masks secrets from logs; the credentials found are added to it.
        runtime_factory: Builds the runtime turns run on.
        tracker_opener: Opens the tracker.
        supervisor_config: The supervisor's scheduling, or None for the defaults.

    Returns:
        The inputs.

    Raises:
        UpError: If no Claude credential is found.
    """
    config = settings.config
    claude = claude_credentials(config, environ, keychain)
    tracker_token = tracker_credentials(config, environ, keychain, CredentialCache())
    claude_secret = claude.lookup()
    if claude_secret is None:
        raise UpError(NO_CLAUDE_CREDENTIAL)
    tracker_secret = tracker_token.lookup()
    redactor.extend(
        secret.reveal() for secret in (claude_secret, tracker_secret) if secret is not None
    )
    return UpInputs(
        config=config,
        manifest=settings.manifest,
        claude=claude,
        tracker_token=tracker_token,
        redactor=redactor,
        runtime_factory=runtime_factory,
        tracker_opener=tracker_opener,
        supervisor_config=supervisor_config,
    )


def credential_problems_for(
    environ: Mapping[str, str], keychain: Keychain
) -> Callable[[Settings], list[str]]:
    """Build the check a rebuild's settings must pass: a Claude credential is found.

    Args:
        environ: The process environment.
        keychain: The OS keychain.

    Returns:
        The check, which returns one line per problem.
    """

    def problems(settings: Settings) -> list[str]:
        """Find a missing Claude credential for these settings.

        Args:
            settings: The candidate settings.

        Returns:
            The problem, or nothing.
        """
        if claude_credentials(settings.config, environ, keychain).lookup() is None:
            return [NO_CLAUDE_CREDENTIAL]
        return []

    return problems


def rebuild_problems_for(
    environ: Mapping[str, str], keychain: Keychain
) -> Callable[[Settings], list[str]]:
    """Build the check a rebuild's settings must pass before local mode is wired again.

    A Claude credential must be found, and the stored ownership config must still hold
    against the candidate manifest, as a proposed config is checked when written.

    Args:
        environ: The process environment.
        keychain: The OS keychain.

    Returns:
        The check, which returns one line per problem.
    """
    credentials = credential_problems_for(environ, keychain)

    def problems(settings: Settings) -> list[str]:
        """Find what keeps these settings from running.

        Args:
            settings: The candidate settings.

        Returns:
            One line per problem, or nothing.
        """
        return [
            *credentials(settings),
            *stored_config_problems(settings.config.data_dir, settings.manifest),
        ]

    return problems


@dataclass(frozen=True, slots=True)
class WatcherInputs:
    """How `omnissiah up` watches its config and manifest for edits.

    Attributes:
        environ: The process environment the config is loaded with.
        problems: Finds what keeps a rebuild's settings from running.
        interval: How often the files are checked.
        sleep: Waits between checks.
    """

    environ: Mapping[str, str]
    problems: Callable[[Settings], list[str]]
    interval: timedelta = RELOAD_INTERVAL
    sleep: Callable[[timedelta], Awaitable[None]] = system_sleep


async def serve_until_reload(
    inputs: UpInputs,
    settings: Settings,
    watcher_inputs: WatcherInputs,
    signals: ShutdownSignals,
) -> Settings | None:
    """Run local mode from one set of settings until it stops or must be rebuilt.

    Args:
        inputs: What local mode is wired from.
        settings: The settings `inputs` came from.
        watcher_inputs: How config edits are watched.
        signals: Stops the supervisor for SIGINT or SIGTERM, even one received while
            local mode was being wired.

    Returns:
        The settings to rebuild from, or None once local mode stopped.
    """
    async with AsyncExitStack() as stack:
        assembly = await assemble_up(inputs, stack)
        supervisor = assembly.supervisor
        watcher = ConfigWatcher(
            settings,
            environ=watcher_inputs.environ,
            on_budgets=lambda new: assembly.swap_budgets(new.config, new.manifest),
            on_rebuild=lambda _new: assembly.reload(),
            clock=system_clock,
            problems=watcher_inputs.problems,
        )
        watcher.start()
        watching = asyncio.create_task(
            watcher.watch(watcher_inputs.interval, watcher_inputs.sleep), name="config-watcher"
        )
        try:
            await signals.serve(supervisor)
        finally:
            watching.cancel()
            await asyncio.gather(watching, return_exceptions=True)
    return watcher.running if supervisor.reload_requested else None


async def run_up(  # noqa: PLR0913
    config: LocalConfig,
    environ: Mapping[str, str],
    keychain: Keychain,
    *,
    runtime_factory: RuntimeFactory = agent_sdk_runtime,
    tracker_opener: TrackerOpener = open_tracker,
    supervisor_config: SupervisorConfig | None = None,
    echo: TextIO | None = sys.stderr,
    reload_interval: timedelta = RELOAD_INTERVAL,
) -> None:
    """Run local mode until SIGINT or SIGTERM.

    Args:
        config: The local configuration.
        environ: The process environment.
        keychain: The OS keychain.
        runtime_factory: Builds the runtime turns run on. Tests pass a scripted one.
        tracker_opener: Opens the tracker. Tests pass an in-memory one.
        supervisor_config: The supervisor's scheduling, or None for the defaults.
        echo: Where to copy the structured log besides its file, or None.
        reload_interval: How often the config and manifest are checked for edits.

    Raises:
        UpError: If local mode cannot start with this configuration, such as an
            unsupported `OMNISSIAH_TRACES_EXPORTER`, or no Claude credential is found.
        ManifestError: If the manifest is invalid.
    """
    try:
        exporter = exporter_from_env(environ)
    except ValueError as error:
        raise UpError(str(error)) from error
    settings = current_settings(config)
    redactor = Redactor()
    build = partial(
        up_inputs,
        environ=environ,
        keychain=keychain,
        redactor=redactor,
        runtime_factory=runtime_factory,
        tracker_opener=tracker_opener,
        supervisor_config=supervisor_config,
    )
    inputs = build(settings)
    watching = WatcherInputs(
        environ, rebuild_problems_for(environ, keychain), interval=reload_interval
    )
    handlers = start_logging(config.data_dir, redactor, echo)
    configure_tracing(LOCAL_SERVICE_NAME, exporter)
    signals = ShutdownSignals()
    try:
        signals.install()
        await asyncio.to_thread(warn_if_stale)
        await recover_after_restart(config.data_dir)
        while True:
            rebuild = await serve_until_reload(inputs, settings, watching, signals)
            if rebuild is None or signals.received:
                return
            settings = rebuild
            inputs = build(settings)
            logger.info("config reloaded: local mode rebuilt from the changed settings")
    finally:
        signals.remove()
        clear_reload_state(config.data_dir)
        reset_tracing()
        stop_logging(handlers)
