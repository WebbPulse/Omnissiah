"""The operator controls the MCP server exposes, behind one interface for every deployment.

`ControlBackend` is what the server calls. `LocalBackend` implements it over a local
install through the same `LocalConfigService` the `omnissiah` CLI uses, so the MCP tools
and the CLI never disagree. A cloud deployment plugs in by implementing the same
Protocol.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, Protocol

from pydantic import BaseModel, ConfigDict

from omnissiah.core.manifest import Autonomy, ManifestError
from omnissiah.core.models import AgentId
from omnissiah.local import control
from omnissiah.local.app import UpError, local_workdir, log_path
from omnissiah.local.ask import AskRefusedError, OperatorChannel, ReplyTimeoutError
from omnissiah.local.config import (
    ConfigError,
    LocalConfig,
    SystemKeychain,
    check,
    load_config,
    resolve_credentials,
)
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.plan import run_plan
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.reload import ReloadState  # noqa: TC001
from omnissiah.local.session_store import LocalSessionStore

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator, Mapping
    from pathlib import Path

    from omnissiah.local.config import Keychain
    from omnissiah.local.plan import UpPlan

    type PlanRunner = Callable[[LocalConfig, Mapping[str, str], Keychain], Awaitable[UpPlan]]

AutonomyLevel = Literal["shadow", "observe", "propose", "act", "manifest"]
MANIFEST_LEVEL = "manifest"


class ControlError(Exception):
    """An operation cannot be done, with a message for the operator."""


class Report(BaseModel):
    """The base of every result: immutable and closed to unknown fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class SmeSummary(Report):
    """One SME as `omnissiah status` lists it.

    Attributes:
        agent_id: The SME's agent ID.
        name: Its tracker scope's name.
        status: dormant, running, paused or retired.
        paused_by: Who paused it, manifest or operator, when paused.
        autonomy: The autonomy it runs at, after any override.
        overridden: Whether an operator override sets that autonomy.
        last_wake: When it last woke.
        pending_events: Events queued for it.
        not_before: When its queued wake becomes claimable.
        lease_holder: The worker holding its lease.
        lease_expires_at: When that lease expires.
        last_capped: When traffic shaping last capped it.
    """

    agent_id: str
    name: str
    status: str
    paused_by: str | None
    autonomy: str
    overridden: bool
    last_wake: datetime | None
    pending_events: int
    not_before: datetime | None
    lease_holder: str | None
    lease_expires_at: datetime | None
    last_capped: datetime | None


class StatusReport(Report):
    """Every SME, the global kill switch, and what hot reload last did.

    Attributes:
        kill_switch: The kill switch's state in one line.
        smes: Every SME in the registry; empty before the first `omnissiah up`.
        reload: What the running `omnissiah up` last did with config and manifest edits:
            a refused edit and its reason, or a rebuild waiting for running turns. None
            when `up` is not running or the deployment has no hot reload.
    """

    kill_switch: str
    smes: list[SmeSummary]
    reload: ReloadState | None = None


class WakeReport(Report):
    """A queued manual wake.

    Attributes:
        agent_id: The SME woken.
        note: The note it will see.
        queued_at: When the wake was queued.
    """

    agent_id: str
    note: str
    queued_at: datetime


class AskReport(Report):
    """An SME's reply to the operator's ask.

    Attributes:
        agent_id: The SME asked.
        message: What was asked.
        thread_id: The conversation thread; pass it to the next ask to continue it.
        ok: Whether the turn completed, so `reply` is the SME's final message rather than
            why the turn ended without one.
        reply: The reply, redacted.
        replied_at: When the turn ended.
    """

    agent_id: str
    message: str
    thread_id: str
    ok: bool
    reply: str
    replied_at: datetime


class PauseReport(Report):
    """The result of pausing or resuming.

    Attributes:
        paused: True for a pause, False for a resume.
        changed: The SMEs whose state changed; empty when none needed to.
    """

    paused: bool
    changed: list[str]


class AutonomyReport(Report):
    """A scope's autonomy after an override or its clearing.

    Attributes:
        scope_id: The manifest scope.
        autonomy: The level it runs at from its SME's next turn.
        overridden: Whether an operator override sets that level.
    """

    scope_id: str
    autonomy: str
    overridden: bool


class ScopeEnabledReport(Report):
    """A scope's opt-in flag after it is set.

    Attributes:
        scope_id: The manifest scope.
        enabled: Whether the scope is opted in.
        changed: Whether the manifest was rewritten; False when the flag already had that
            value.
    """

    scope_id: str
    enabled: bool
    changed: bool


class LogsReport(Report):
    """The structured log's last lines.

    Attributes:
        lines: The JSON log lines, oldest first.
    """

    lines: list[str]


class AttachReport(Report):
    """How to resume an SME's latest session in an interactive Claude Code.

    Attributes:
        agent_id: The SME.
        session_id: Its latest session.
        command: The shell command that resumes it.
        transcript: The mirrored transcript file.
    """

    agent_id: str
    session_id: str
    command: str
    transcript: str


class ConfigReport(Report):
    """The result of checking the config, the manifest and the credentials.

    Attributes:
        ok: Whether no problem was found.
        problems: One line per problem; never a secret.
        source: The config file, once it loads.
        tracker: The tracker kind, once it loads.
        auth: The Claude authentication mode, once it loads.
        manifest: The manifest file, once it loads.
        data_dir: The data directory, once it loads.
    """

    ok: bool
    problems: list[str]
    source: str | None = None
    tracker: str | None = None
    auth: str | None = None
    manifest: str | None = None
    data_dir: str | None = None


class ScopeSummary(Report):
    """One manifest scope in a plan.

    Attributes:
        scope_id: The manifest scope.
        tracker: The tracker scope, as `kind id`.
        autonomy: Its manifest autonomy.
        agent_id: The SME of the tracker scope it names, or None when the tracker has no
            such open scope.
        name: The tracker scope's name.
        enabled: Whether the scope is opted in; an opted-out scope gets no SME.
    """

    scope_id: str
    tracker: str
    autonomy: str
    agent_id: str | None
    name: str
    enabled: bool


class RepoSummary(Report):
    """One manifest repository in a plan.

    Attributes:
        repo: The repository as `owner/name`.
        problem: Why the GitHub App cannot reach it, or empty when it can.
    """

    repo: str
    problem: str


class PlanReport(Report):
    """What `omnissiah up` would run.

    Attributes:
        scopes: One entry per manifest scope.
        repos: One entry per manifest repository, when a GitHub App is configured.
        unlisted: Tracker scopes outside the manifest, which start paused.
        problems: What would keep `up` from running every scope.
    """

    scopes: list[ScopeSummary]
    repos: list[RepoSummary]
    unlisted: int
    problems: list[str]


class ControlBackend(Protocol):
    """The operator controls over one Omnissiah deployment."""

    async def status(self) -> StatusReport:
        """List every SME and the kill switch.

        Returns:
            The status.
        """
        ...

    async def wake(self, sme: str, note: str) -> WakeReport:
        """Queue a manual wake for an SME.

        Args:
            sme: The SME's agent ID.
            note: Why, as the SME will see it.

        Returns:
            The wake queued.
        """
        ...

    async def ask(
        self, sme: str, message: str, timeout_seconds: int, thread_id: str | None = None
    ) -> AskReport:
        """Ask an SME something through its normal turn and wait for the reply.

        Args:
            sme: The SME's agent ID.
            message: What to ask.
            timeout_seconds: How long to wait for the reply.
            thread_id: The conversation thread to continue; a new one if omitted.

        Returns:
            The reply.
        """
        ...

    async def set_paused(self, target: str, *, paused: bool) -> PauseReport:
        """Pause or resume one SME or all of them.

        Args:
            target: An agent ID, or `all`.
            paused: True to pause, False to resume.

        Returns:
            The SMEs that changed.
        """
        ...

    async def set_autonomy(self, scope: str, level: AutonomyLevel) -> AutonomyReport:
        """Override a scope's autonomy, or clear the override with `manifest`.

        Args:
            scope: The manifest scope id.
            level: The autonomy, or `manifest`.

        Returns:
            The level the scope now runs at.
        """
        ...

    async def set_scope_enabled(self, scope: str, *, enabled: bool) -> ScopeEnabledReport:
        """Opt a manifest scope in or out.

        Args:
            scope: The manifest scope id.
            enabled: True to opt it in, False to opt it out.

        Returns:
            The scope's flag afterwards, and whether the manifest changed.
        """
        ...

    async def logs(self, sme: str | None, lines: int) -> LogsReport:
        """Read the structured log's last lines.

        Args:
            sme: Keep only this SME's lines, if given.
            lines: The most lines to return.

        Returns:
            The lines.
        """
        ...

    async def attach(self, sme: str) -> AttachReport:
        """Find how to resume an SME's latest session.

        Args:
            sme: The SME's agent ID.

        Returns:
            The resume command.
        """
        ...

    async def config_check(self) -> ConfigReport:
        """Check the config, the manifest and the credentials.

        Returns:
            The result, with every problem found.
        """
        ...

    async def plan(self) -> PlanReport:
        """Rehearse `omnissiah up` without changing anything.

        Returns:
            The plan.
        """
        ...


@contextmanager
def _reported() -> Generator[None]:
    """Turn an invalid config or manifest, or a refused control, into a `ControlError`.

    Yields:
        Nothing; the body runs inside.

    Raises:
        ControlError: If the body raises one of those errors.
    """
    try:
        yield
    except ConfigError as error:
        raise ControlError("; ".join(error.problems)) from None
    except (ManifestError, control.UnknownSmeError, control.UnknownScopeError, ValueError) as error:
        raise ControlError(str(error)) from None


class LocalBackend:
    """The controls over a local install, through the CLI's own service and functions.

    The config is loaded afresh on every call, so edits to it apply without a restart,
    as they do for the CLI.
    """

    def __init__(
        self,
        config: Path | None = None,
        environ: Mapping[str, str] | None = None,
        keychain: Keychain | None = None,
        planner: PlanRunner | None = None,
    ) -> None:
        """Bind the backend to a config file.

        Args:
            config: The config file, if not the default.
            environ: The process environment; defaults to `os.environ`.
            keychain: The OS keychain; defaults to the system one.
            planner: Rehearses `up`; defaults to `run_plan`. Tests pass an offline one.
        """
        self._config = config
        self._environ: Mapping[str, str] = os.environ if environ is None else environ
        self._keychain: Keychain = SystemKeychain() if keychain is None else keychain
        self._planner: PlanRunner = run_plan if planner is None else planner
        self._service = LocalConfigService(config, self._environ)

    @property
    def config(self) -> Path | None:
        """The config file the backend reads, or None for the default."""
        return self._config

    def _load(self) -> LocalConfig:
        """Load the config.

        Returns:
            The config.

        Raises:
            ControlError: If the config is invalid.
        """
        try:
            return load_config(self._config, self._environ)
        except ConfigError as error:
            raise ControlError("; ".join(error.problems)) from None

    async def status(self) -> StatusReport:
        """List every SME and the kill switch.

        Returns:
            The status.

        Raises:
            ControlError: If the config, the manifest or the overrides file is invalid.
        """
        with _reported():
            view = await self._service.status()
        smes = [
            SmeSummary(
                agent_id=row.agent_id,
                name=row.name,
                status=row.status.value,
                paused_by=None if row.paused_by is None else row.paused_by.value,
                autonomy=row.autonomy.value,
                overridden=row.overridden,
                last_wake=row.last_wake,
                pending_events=row.pending_events,
                not_before=row.not_before,
                lease_holder=row.lease_holder,
                lease_expires_at=row.lease_expires_at,
                last_capped=row.last_capped,
            )
            for row in view.rows
        ]
        return StatusReport(
            kill_switch=control.kill_switch_line(view.kill_switch, datetime.now(UTC)),
            smes=smes,
            reload=view.reload,
        )

    async def wake(self, sme: str, note: str) -> WakeReport:
        """Queue a manual wake for an SME.

        Args:
            sme: The SME's agent ID.
            note: Why, as the SME will see it.

        Returns:
            The wake queued.

        Raises:
            ControlError: If the SME is unknown or retired.
        """
        with _reported():
            event = await self._service.wake(AgentId(sme), note)
        return WakeReport(agent_id=sme, note=note, queued_at=event.occurred_at)

    async def ask(
        self, sme: str, message: str, timeout_seconds: int, thread_id: str | None = None
    ) -> AskReport:
        """Ask an SME something through its normal turn and wait for the reply.

        Args:
            sme: The SME's agent ID.
            message: What to ask.
            timeout_seconds: How long to wait for the reply.
            thread_id: The conversation thread to continue; a new one if omitted.

        Returns:
            The reply.

        Raises:
            ControlError: If the SME is unknown or cannot take the turn now, or no reply
                arrives in time.
        """
        channel = OperatorChannel(self._service)
        with _reported():
            try:
                sent = await channel.send(AgentId(sme), message, thread_id=thread_id)
                reply = await channel.reply(sent, timeout=timedelta(seconds=timeout_seconds))
            except (AskRefusedError, ReplyTimeoutError) as error:
                raise ControlError(str(error)) from None
        return AskReport(
            agent_id=sme,
            message=message,
            thread_id=sent.thread_id,
            ok=reply.ok,
            reply=reply.text,
            replied_at=reply.at,
        )

    async def set_paused(self, target: str, *, paused: bool) -> PauseReport:
        """Pause or resume one SME or all of them.

        Args:
            target: An agent ID, or `all`.
            paused: True to pause, False to resume.

        Returns:
            The SMEs that changed.

        Raises:
            ControlError: If the target is unknown or retired.
        """
        with _reported():
            change = await self._service.set_paused(target, paused=paused)
        return PauseReport(paused=paused, changed=list(change.changed))

    async def set_autonomy(self, scope: str, level: AutonomyLevel) -> AutonomyReport:
        """Override a scope's autonomy, or clear the override with `manifest`.

        Args:
            scope: The manifest scope id.
            level: The autonomy, or `manifest`.

        Returns:
            The level the scope now runs at.

        Raises:
            ControlError: If the manifest has no such scope.
        """
        override = None if level == MANIFEST_LEVEL else Autonomy(level)
        with _reported():
            setting = await self._service.set_autonomy(scope, override)
        return AutonomyReport(
            scope_id=scope, autonomy=setting.autonomy.value, overridden=setting.source == "override"
        )

    async def set_scope_enabled(self, scope: str, *, enabled: bool) -> ScopeEnabledReport:
        """Opt a manifest scope in or out by writing its `enabled` flag to the manifest.

        Args:
            scope: The manifest scope id.
            enabled: True to opt it in, False to opt it out.

        Returns:
            The scope's flag afterwards, and whether the manifest changed.

        Raises:
            ControlError: If the config or the manifest is invalid, the manifest has no
                such scope, or the manifest cannot be edited safely.
        """
        with _reported():
            result = self._service.set_scope_enabled(scope, enabled=enabled)
        return ScopeEnabledReport(
            scope_id=result.scope_id, enabled=result.enabled, changed=result.changed
        )

    async def logs(self, sme: str | None, lines: int) -> LogsReport:
        """Read the structured log's last lines.

        Args:
            sme: Keep only this SME's lines, if given.
            lines: The most lines to return.

        Returns:
            The lines.
        """
        path = log_path(self._load().data_dir)
        return LogsReport(lines=control.tail(path, lines, sme))

    async def attach(self, sme: str) -> AttachReport:
        """Find how to resume an SME's latest session.

        Args:
            sme: The SME's agent ID.

        Returns:
            The resume command.

        Raises:
            ControlError: If the SME is unknown or has never run.
        """
        config = self._load()
        store = SqliteRegistryStore(config.data_dir)
        try:
            found = await control.attach(
                store,
                LocalSessionStore(config.data_dir),
                local_workdir(config.data_dir),
                AgentId(sme),
            )
        except control.UnknownSmeError as error:
            raise ControlError(str(error)) from None
        finally:
            store.close()
        if found is None:
            msg = f"{sme} has no session yet"
            raise ControlError(msg)
        return AttachReport(
            agent_id=found.agent_id,
            session_id=found.session_id,
            command=found.command,
            transcript=str(found.transcript),
        )

    async def config_check(self) -> ConfigReport:
        """Check the config, the manifest and the credentials, revealing no secret.

        Returns:
            The result, with every problem found.
        """
        try:
            config = load_config(self._config, self._environ)
        except ConfigError as error:
            return ConfigReport(ok=False, problems=list(error.problems))
        credentials = resolve_credentials(config, self._environ, self._keychain)
        problems = check(config, self._environ, credentials)
        return ConfigReport(
            ok=not problems,
            problems=problems,
            source=str(config.source),
            tracker=config.tracker.kind.value,
            auth=config.auth.mode.value,
            manifest=str(config.manifest),
            data_dir=str(config.data_dir),
        )

    async def plan(self) -> PlanReport:
        """Rehearse `omnissiah up` against the live tracker and GitHub, read only.

        Returns:
            The plan.

        Raises:
            ControlError: If the config is not ready or the tracker cannot be read.
        """
        config = self._load()
        problems = check(
            config, self._environ, resolve_credentials(config, self._environ, self._keychain)
        )
        if problems:
            raise ControlError("; ".join(problems))
        try:
            plan = await self._planner(config, self._environ, self._keychain)
        except UpError as error:
            raise ControlError(str(error)) from None
        return PlanReport(
            scopes=[
                ScopeSummary(
                    scope_id=scope.scope_id,
                    tracker=f"{scope.tracker.kind} {scope.tracker.id}",
                    autonomy=scope.autonomy.value,
                    agent_id=scope.agent_id,
                    name=scope.name,
                    enabled=scope.enabled,
                )
                for scope in plan.scopes
            ],
            repos=[RepoSummary(repo=repo.repo, problem=repo.problem) for repo in plan.repos],
            unlisted=plan.unlisted,
            problems=plan.problems,
        )
