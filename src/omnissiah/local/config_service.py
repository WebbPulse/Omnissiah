"""The one reader and writer of a local install's operator settings.

`LocalConfigService` is what the `omnissiah` CLI, the `omnissiah mcp` server and the local
UI call to read and change the settings an operator controls: the manifest scopes with
their opt-in flag and effective autonomy, runtime autonomy overrides in `autonomy.json`,
SME pause state, the global kill switch, the global daily cap in the config TOML, and each
scope's daily budget in the manifest with today's spend against every budget (`budgets`).
Going through one service keeps every frontend in step.

A running `omnissiah up` applies every change made here, or by hand, without a restart
(`omnissiah.local.reload`); `reload_state` and `status` report whether it applied the last
edit, refused it, or is waiting for running turns to finish before rebuilding.

The config is loaded afresh on every call, so an edit made by any frontend, or by hand,
applies to the next call without a restart. Writes to the config file change only the
setting asked for, keep the rest of the file byte for byte, and replace the file
atomically after the result passes `load_config`; a write that would leave the config
invalid is refused with `ConfigWriteError` and the file is left untouched.

A scope's opt-in flag and daily budget are written to the manifest the same way: only that
scope's `enabled` or `daily_budget_usd` line changes, is added or is removed, every other
byte is kept, comments included, and the
result must parse as the same manifest with only that setting changed and pass the schema
before it atomically replaces the file; otherwise `ConfigWriteError` is raised and the
manifest is left untouched.
"""

from __future__ import annotations

import os
import re
import stat
import tempfile
import tomllib
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from omnissiah.core.budget import budget_day, micro_to_usd, next_budget_reset, usd_to_micro
from omnissiah.core.manifest import (
    Autonomy,
    ManifestError,
    load_manifest,
    parse_manifest,
    scope_budget_problems,
)
from omnissiah.core.registry import SmeStatus
from omnissiah.local import control
from omnissiah.local.autonomy import FileAutonomyOverrides, overrides_path
from omnissiah.local.budget_store import DATABASE_NAME as BUDGET_DATABASE
from omnissiah.local.budget_store import SqliteBudget
from omnissiah.local.config import (
    ConfigError,
    default_config_path,
    load_config,
    override_variable,
)
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.reload import ReloadState, read_reload_state
from omnissiah.local.subagent_store import SqliteSubagentStore
from omnissiah.local.traffic_store import SqliteTrafficStore

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import AgentId, Event
    from omnissiah.core.registry import KillSwitchState, Sme
    from omnissiah.local.config import LocalConfig
    from omnissiah.local.subagent_store import StoredSubagent

DAILY_BUDGET_KEY = "daily_budget_usd"
DAILY_BUDGET_PROBLEM = f"{DAILY_BUDGET_KEY}: must be a positive number of US dollars"
SCOPE_BUDGET_PROBLEM = f"scope {DAILY_BUDGET_KEY}: must be a positive number of US dollars"
TABLE_HEADER = re.compile(r"\s*\[")
COMMENT = re.compile(r"\s*#")
ENABLED_KEY = "enabled"
YAML_ID_LINE = re.compile(r"^(?P<lead>[ \t]*(?:-[ \t]+)?)id[ \t]*:[^\n]*\n?$")

type AutonomySource = Literal["manifest", "override"]
type CapSource = Literal["file", "environment", "unset"]
type PositiveUsd = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class ConfigWriteError(ConfigError):
    """A write was refused because its result would not be a valid config.

    The config file is left exactly as it was.
    """


class View(BaseModel):
    """The base of every value the service returns: immutable and closed to unknown fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class ScopeView(View):
    """One manifest scope as the operator controls it.

    Attributes:
        scope_id: The manifest scope.
        tracker: The tracker scope it stands for, as `kind id`.
        enabled: Whether the scope is opted in. An opted-out scope gets no SME.
        manifest_autonomy: The autonomy the manifest gives it.
        autonomy: The autonomy its SME's next turn runs at.
        source: `override` when an operator override sets that autonomy, else `manifest`.
        agent_id: The SME it attaches to, or None before `omnissiah up` creates it.
        sme_status: That SME's status, or None when there is no SME yet.
        paused: Whether that SME is paused.
    """

    scope_id: str
    tracker: str
    enabled: bool
    manifest_autonomy: Autonomy
    autonomy: Autonomy
    source: AutonomySource
    agent_id: str | None
    sme_status: SmeStatus | None
    paused: bool


class AutonomySetting(View):
    """A scope's autonomy after an override is set or cleared.

    Attributes:
        scope_id: The manifest scope.
        autonomy: The level it runs at from its SME's next turn.
        source: `override` when an operator override sets that level, else `manifest`.
    """

    scope_id: str
    autonomy: Autonomy
    source: AutonomySource


class ScopeEnabled(View):
    """A scope's opt-in flag after it is set.

    Attributes:
        scope_id: The manifest scope.
        enabled: Whether the scope is opted in.
        changed: Whether the manifest file was rewritten; False when the flag already
            had that value.
    """

    scope_id: str
    enabled: bool
    changed: bool


class PauseChange(View):
    """The result of pausing or resuming.

    Attributes:
        paused: True for a pause, False for a resume.
        changed: The SMEs whose state changed; empty when none needed to.
    """

    paused: bool
    changed: tuple[str, ...]


class GlobalCap(View):
    """The global daily spending cap across every SME.

    Attributes:
        daily_budget_usd: The cap in force, in US dollars, or None for no cap.
        source: `environment` when an `OMNISSIAH_` variable sets it over the file, `file`
            when the config file does, `unset` when neither does.
    """

    daily_budget_usd: PositiveUsd | None
    source: CapSource


class ScopeBudget(View):
    """One manifest scope's daily budget and what it has used today.

    Attributes:
        scope_id: The manifest scope.
        enabled: Whether the scope is opted in. An opted-out scope's budget is not
            enforced.
        daily_budget_usd: Its daily budget in US dollars, or None for none of its own.
        spent_usd: What its turns have settled today, in US dollars.
        committed_usd: What its turns have settled or still hold today, in US dollars.
        remaining_usd: Its budget less what is committed, never below zero, or None
            when it has no budget of its own.
        at_cap: Whether what is committed has reached its budget.
    """

    scope_id: str
    enabled: bool
    daily_budget_usd: PositiveUsd | None
    spent_usd: float
    committed_usd: float
    remaining_usd: float | None
    at_cap: bool


class BudgetsView(View):
    """Every daily budget and today's use of it, as the Budgets screen shows them.

    Attributes:
        day: The budget day, a UTC date.
        resets_at: When every budget resets, the next midnight UTC.
        ceiling: The global daily ceiling and where it is set.
        spent_usd: What every turn has settled today, in US dollars.
        committed_usd: What every turn has settled or still holds today, in US dollars.
        remaining_usd: The ceiling less what is committed, never below zero, or None
            when there is no ceiling.
        at_cap: Whether what is committed has reached the ceiling.
        strict_scope_budgets: Whether scope budgets over the ceiling fail start-up
            rather than warn.
        scopes: One entry per manifest scope, in manifest order.
        warnings: Problems with the budgets that do not stop local mode, such as scope
            budgets that add up to more than the ceiling.
    """

    day: date
    resets_at: datetime
    ceiling: GlobalCap
    spent_usd: float
    committed_usd: float
    remaining_usd: float | None
    at_cap: bool
    strict_scope_budgets: bool
    scopes: tuple[ScopeBudget, ...]
    warnings: tuple[str, ...]


class ScopeBudgetSetting(View):
    """A scope's daily budget after it is set or removed.

    Attributes:
        scope_id: The manifest scope.
        daily_budget_usd: Its daily budget in US dollars, or None for none of its own.
        changed: Whether the manifest file was rewritten; False when it already had
            that budget.
    """

    scope_id: str
    daily_budget_usd: PositiveUsd | None
    changed: bool


class ScopeBudgetUpdate(View):
    """A requested scope daily budget.

    Attributes:
        daily_budget_usd: The budget in US dollars, or None to remove it.
    """

    daily_budget_usd: PositiveUsd | None


class GlobalCapUpdate(View):
    """A requested global daily cap.

    Attributes:
        daily_budget_usd: The cap in US dollars, or None to remove it.
    """

    daily_budget_usd: PositiveUsd | None


@dataclass(frozen=True, slots=True)
class StatusView:
    """Every SME and the global kill switch, as `omnissiah status` shows them.

    Attributes:
        rows: One row per SME, retired ones included, sorted by agent ID.
        kill_switch: The kill switch's state if it is engaged, or None.
        reload: What the running `omnissiah up` last did with config edits, or None
            when it is not running.
        subagents: Every subagent the SMEs spawned, finished ones included, oldest first.
    """

    rows: tuple[control.SmeRow, ...]
    kill_switch: KillSwitchState | None
    reload: ReloadState | None = None
    subagents: tuple[StoredSubagent, ...] = ()


@dataclass(frozen=True, slots=True)
class KillSwitchChange:
    """The kill switch after engaging it.

    Attributes:
        state: The switch's state.
        already_engaged: Whether it was engaged before the call.
    """

    state: KillSwitchState
    already_engaged: bool


def _now() -> datetime:
    """Read the current time.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


class LocalConfigService:
    """Reads and writes a local install's operator settings and state."""

    def __init__(
        self,
        config: Path | None = None,
        environ: Mapping[str, str] | None = None,
        *,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        """Bind the service to a config file.

        Args:
            config: The config file, if not the default.
            environ: The process environment; defaults to `os.environ`.
            clock: Returns the current time.
        """
        self._config = config
        self._environ: Mapping[str, str] = os.environ if environ is None else environ
        self._clock = clock

    @property
    def clock(self) -> Callable[[], datetime]:
        """Returns the current time, as every write the service makes is stamped."""
        return self._clock

    @property
    def config_path(self) -> Path:
        """The config file the service reads and writes, resolved."""
        return (self._config or default_config_path(self._environ)).expanduser().absolute()

    def load(self) -> LocalConfig:
        """Load the config afresh.

        Returns:
            The config.

        Raises:
            ConfigError: If the config is missing or invalid.
        """
        return load_config(self._config, self._environ)

    def manifest(self, config: LocalConfig | None = None) -> Manifest:
        """Load the manifest the config names.

        Args:
            config: The config, if already loaded; otherwise it is loaded afresh.

        Returns:
            The manifest.

        Raises:
            ConfigError: If the config is invalid.
            ManifestError: If the manifest is invalid.
        """
        return load_manifest((config or self.load()).manifest)

    async def autonomy_overrides(self) -> Mapping[str, Autonomy]:
        """Read the runtime autonomy overrides in force.

        Returns:
            The overriding level by scope id.

        Raises:
            ConfigError: If the config is invalid.
            ValueError: If the overrides file is malformed.
        """
        return await self._overrides(self.load()).levels()

    async def status(self) -> StatusView:
        """Describe every SME and the kill switch.

        Returns:
            The SMEs with their effective autonomy, queue, lease and caps, the switch, and
            the subagents they spawned.

        Raises:
            ConfigError: If the config is invalid.
            ManifestError: If the manifest is invalid.
            ValueError: If the overrides file is malformed.
        """
        config = self.load()
        manifest = self.manifest(config)
        levels = await self._overrides(config).levels()
        store = SqliteRegistryStore(config.data_dir)
        queue = SqliteLockQueue(config.data_dir)
        traffic = SqliteTrafficStore(config.data_dir)
        swarm = SqliteSubagentStore(config.data_dir)
        try:
            rows = await control.status_rows(
                store, queue, manifest, levels, traffic=traffic, holds=queue
            )
            killed = await store.kill_switch()
            subagents = await swarm.subagents()
        finally:
            swarm.close()
            traffic.close()
            queue.close()
            store.close()
        return StatusView(
            rows=tuple(rows),
            kill_switch=killed,
            reload=read_reload_state(config.data_dir),
            subagents=tuple(subagents),
        )

    def reload_state(self) -> ReloadState | None:
        """Report what the running `omnissiah up` last did with config and manifest edits.

        Returns:
            When its settings were applied, the last refused edit, and whether a rebuild
            is waiting for running turns, or None when `up` is not running.

        Raises:
            ConfigError: If the config is invalid, which `up` keeps running through.
        """
        return read_reload_state(self.load().data_dir)

    async def scopes(self) -> list[ScopeView]:
        """List every manifest scope with its effective autonomy and pause state.

        Returns:
            One view per manifest scope, in manifest order.

        Raises:
            ConfigError: If the config is invalid.
            ManifestError: If the manifest is invalid.
            ValueError: If the overrides file is malformed.
        """
        config = self.load()
        manifest = self.manifest(config)
        levels = await self._overrides(config).levels()
        store = SqliteRegistryStore(config.data_dir)
        try:
            smes = await store.list_smes()
        finally:
            store.close()
        views: list[ScopeView] = []
        for scope in manifest.scopes:
            sme = _owner(smes, scope.id)
            override = levels.get(scope.id)
            views.append(
                ScopeView(
                    scope_id=scope.id,
                    tracker=f"{scope.tracker.kind} {scope.tracker.id}",
                    enabled=scope.enabled,
                    manifest_autonomy=scope.autonomy,
                    autonomy=scope.autonomy if override is None else override,
                    source="manifest" if override is None else "override",
                    agent_id=None if sme is None else sme.agent_id,
                    sme_status=None if sme is None else sme.status,
                    paused=sme is not None and sme.status is SmeStatus.PAUSED,
                )
            )
        return views

    async def set_autonomy(self, scope_id: str, level: Autonomy | None) -> AutonomySetting:
        """Override a scope's autonomy from its SME's next turn on, or clear the override.

        Args:
            scope_id: The manifest scope.
            level: The level to run it at, or None to go back to the manifest's.

        Returns:
            The level the scope now runs at and where it comes from.

        Raises:
            ConfigError: If the config is invalid.
            ManifestError: If the manifest is invalid.
            UnknownScopeError: If the manifest has no such scope.
        """
        config = self.load()
        manifest = self.manifest(config)
        now = await control.set_autonomy(self._overrides(config), manifest, scope_id, level)
        return AutonomySetting(
            scope_id=scope_id, autonomy=now, source="manifest" if level is None else "override"
        )

    def set_scope_enabled(self, scope_id: str, *, enabled: bool) -> ScopeEnabled:
        """Opt a manifest scope in or out by writing its `enabled` flag to the manifest.

        Only the scope's `enabled` line changes, or is added under its `id` line; every
        other byte of the manifest, comments included, is kept. The edited manifest must
        parse as the old one with only that flag changed, and must pass the schema, before
        it atomically replaces the file. A running `up` applies it within one reload
        check, once its running turns finish; the next `up` or `plan` applies it at once.

        Args:
            scope_id: The manifest scope.
            enabled: True to opt it in, False to opt it out.

        Returns:
            The scope's flag afterwards, and whether the file changed.

        Raises:
            ConfigError: If the config is invalid.
            ManifestError: If the manifest is invalid.
            UnknownScopeError: If the manifest has no such scope.
            ConfigWriteError: If the manifest cannot be edited safely, such as a scope
                written in flow style, or the filesystem refuses the write. The file is
                unchanged.
        """
        path = self.load().manifest
        manifest = load_manifest(path)
        index = next(
            (index for index, scope in enumerate(manifest.scopes) if scope.id == scope_id), None
        )
        if index is None:
            raise control.UnknownScopeError(scope_id)
        if manifest.scopes[index].enabled is enabled:
            return ScopeEnabled(scope_id=scope_id, enabled=enabled, changed=False)
        text = path.read_text(encoding="utf-8")
        edited = _with_scope_key(text, index, ENABLED_KEY, "true" if enabled else "false", enabled)
        if edited is None:
            message = f"{path}: cannot edit scope {scope_id}'s {ENABLED_KEY} safely; set it by hand"
            raise ConfigWriteError([message])
        _replace_checked(path, edited, lambda candidate: _check_manifest(candidate, path))
        return ScopeEnabled(scope_id=scope_id, enabled=enabled, changed=True)

    async def set_paused(self, target: str, *, paused: bool) -> PauseChange:
        """Pause or resume one SME, or every live SME.

        Args:
            target: An agent ID, or `all` for every SME that is not retired.
            paused: True to pause, False to resume.

        Returns:
            The SMEs whose status changed.

        Raises:
            ConfigError: If the config is invalid.
            UnknownSmeError: If `target` names no SME.
            ValueError: If `target` names a retired SME.
        """
        store = SqliteRegistryStore(self.load().data_dir)
        try:
            changed = await control.set_paused(store, target, paused=paused)
        finally:
            store.close()
        return PauseChange(paused=paused, changed=tuple(sme.agent_id for sme in changed))

    async def wake(self, agent_id: AgentId, note: str = "", *, now: bool = False) -> Event:
        """Queue a manual wake for an SME, claimable at once.

        Args:
            agent_id: The SME to wake.
            note: Why, which the SME sees as the event's subject.
            now: Clear any hold on the SME's pending wake so it is claimable at once.

        Returns:
            The event queued.

        Raises:
            ConfigError: If the config is invalid.
            UnknownSmeError: If the registry has no such SME.
            ValueError: If the SME is retired.
        """
        config = self.load()
        store = SqliteRegistryStore(config.data_dir)
        queue = SqliteLockQueue(config.data_dir)
        try:
            return await control.wake(store, queue, agent_id, note=note, now=now, clock=self._clock)
        finally:
            queue.close()
            store.close()

    async def kill_switch(self) -> KillSwitchState | None:
        """Read the global kill switch.

        Returns:
            Its state if it is engaged, or None.

        Raises:
            ConfigError: If the config is invalid.
        """
        store = SqliteRegistryStore(self.load().data_dir)
        try:
            return await store.kill_switch()
        finally:
            store.close()

    async def engage_kill_switch(self, reason: str) -> KillSwitchChange:
        """Engage the global kill switch.

        Args:
            reason: Why, for the log and `status`.

        Returns:
            The switch's state and whether it was already engaged.

        Raises:
            ConfigError: If the config is invalid.
        """
        store = SqliteRegistryStore(self.load().data_dir)
        try:
            before = await store.kill_switch()
            state = await store.engage_kill_switch(reason, self._clock())
        finally:
            store.close()
        return KillSwitchChange(state=state, already_engaged=before is not None)

    async def release_kill_switch(self) -> KillSwitchState | None:
        """Release the global kill switch.

        Returns:
            The state it was released from, or None if it was not engaged.

        Raises:
            ConfigError: If the config is invalid.
        """
        store = SqliteRegistryStore(self.load().data_dir)
        try:
            return await store.release_kill_switch()
        finally:
            store.close()

    def global_cap(self) -> GlobalCap:
        """Read the global daily cap in force.

        Returns:
            The cap and where it comes from.

        Raises:
            ConfigError: If the config is invalid.
        """
        config = self.load()
        if override_variable(DAILY_BUDGET_KEY) in self._environ:
            source: CapSource = "environment"
        elif config.daily_budget_usd is not None:
            source = "file"
        else:
            source = "unset"
        return GlobalCap(daily_budget_usd=config.daily_budget_usd, source=source)

    def set_global_cap(self, daily_budget_usd: float | None) -> GlobalCap:
        """Set or remove the global daily cap in the config file.

        Only the cap's line changes; every other line, comments included, is kept. The
        new file is checked with `load_config` before it atomically replaces the old one.

        Args:
            daily_budget_usd: The cap in US dollars, or None to remove it.

        Returns:
            The cap in force afterwards, which an `OMNISSIAH_` variable may still override.

        Raises:
            ConfigWriteError: If the cap is not a positive number, the file cannot be
                edited safely, or the result is not a valid config. The file is unchanged.
        """
        try:
            update = GlobalCapUpdate(daily_budget_usd=daily_budget_usd)
        except ValidationError:
            raise ConfigWriteError([DAILY_BUDGET_PROBLEM]) from None
        path = self.config_path
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise ConfigWriteError([f"config file not found: {path}"]) from None
        value = update.daily_budget_usd
        edited = _with_top_level_number(text, DAILY_BUDGET_KEY, value)
        _check_only_key_changed(text, edited, DAILY_BUDGET_KEY, value, path)
        environ = {
            key: item
            for key, item in self._environ.items()
            if key != override_variable(DAILY_BUDGET_KEY)
        }
        _replace_validated(path, edited, environ)
        return self.global_cap()

    async def budgets(self) -> BudgetsView:
        """Read every daily budget and what it has used today.

        Spend is read from the budget ledger in the data directory, which `omnissiah up`
        writes; before it has, everything reads as unspent.

        Returns:
            The global ceiling, each scope's budget, today's use of each, and warnings.

        Raises:
            ConfigError: If the config is invalid.
            ManifestError: If the manifest is invalid.
        """
        config = self.load()
        manifest = load_manifest(config.manifest)
        ceiling = self.global_cap()
        now = self._clock()
        caps = {
            scope.id: usd_to_micro(scope.daily_budget_usd)
            for scope in manifest.scopes
            if scope.daily_budget_usd is not None
        }
        ceiling_micro = (
            None if config.daily_budget_usd is None else usd_to_micro(config.daily_budget_usd)
        )
        usage = await _budget_usage(
            config.data_dir,
            ceiling_micro,
            caps,
            tuple(scope.id for scope in manifest.scopes),
            self._clock,
        )
        scopes = tuple(
            ScopeBudget(
                scope_id=scope.id,
                enabled=scope.enabled,
                daily_budget_usd=scope.daily_budget_usd,
                spent_usd=micro_to_usd(usage.spent.get(scope.id, 0)),
                committed_usd=micro_to_usd(usage.committed.get(scope.id, 0)),
                remaining_usd=_remaining(caps.get(scope.id), usage.committed.get(scope.id, 0)),
                at_cap=_at_cap(caps.get(scope.id), usage.committed.get(scope.id, 0)),
            )
            for scope in manifest.scopes
        )
        return BudgetsView(
            day=budget_day(now),
            resets_at=next_budget_reset(now),
            ceiling=ceiling,
            spent_usd=micro_to_usd(usage.spent.get(None, 0)),
            committed_usd=micro_to_usd(usage.committed.get(None, 0)),
            remaining_usd=_remaining(ceiling_micro, usage.committed.get(None, 0)),
            at_cap=_at_cap(ceiling_micro, usage.committed.get(None, 0)),
            strict_scope_budgets=config.strict_scope_budgets,
            scopes=scopes,
            warnings=tuple(scope_budget_problems(manifest, config.daily_budget_usd)),
        )

    def set_scope_budget(self, scope_id: str, daily_budget_usd: float | None) -> ScopeBudgetSetting:
        """Set or remove a manifest scope's daily budget by writing it to the manifest.

        Only the scope's `daily_budget_usd` line changes, is added under its `id` line or
        is removed; every other byte of the manifest, comments included, is kept. The
        edited manifest must parse as the old one with only that budget changed, and must
        pass the schema, before it atomically replaces the file. With
        `strict_scope_budgets` set, a budget that takes the scopes' total over the global
        ceiling is refused. The next `omnissiah up` enforces it.

        Args:
            scope_id: The manifest scope.
            daily_budget_usd: The budget in US dollars, or None to remove it.

        Returns:
            The scope's budget afterwards, and whether the file changed.

        Raises:
            ConfigError: If the config is invalid.
            ManifestError: If the manifest is invalid.
            UnknownScopeError: If the manifest has no such scope.
            ConfigWriteError: If the budget is not a positive number, strict scope budgets
                would be exceeded, or the manifest cannot be edited safely. The file is
                unchanged.
        """
        try:
            update = ScopeBudgetUpdate(daily_budget_usd=daily_budget_usd)
        except ValidationError:
            raise ConfigWriteError([SCOPE_BUDGET_PROBLEM]) from None
        value = update.daily_budget_usd
        config = self.load()
        path = config.manifest
        manifest = load_manifest(path)
        index = next(
            (index for index, scope in enumerate(manifest.scopes) if scope.id == scope_id), None
        )
        if index is None:
            raise control.UnknownScopeError(scope_id)
        if manifest.scopes[index].daily_budget_usd == value:
            return ScopeBudgetSetting(scope_id=scope_id, daily_budget_usd=value, changed=False)
        text = path.read_text(encoding="utf-8")
        literal = None if value is None else _usd_literal(value)
        edited = _with_scope_key(text, index, DAILY_BUDGET_KEY, literal, value)
        if edited is None:
            message = (
                f"{path}: cannot edit scope {scope_id}'s {DAILY_BUDGET_KEY} safely; set it by hand"
            )
            raise ConfigWriteError([message])

        def check(candidate: Path) -> None:
            """Check the candidate manifest, and the strict scope budgets if they apply.

            Args:
                candidate: The temporary file holding the new manifest.

            Raises:
                ConfigWriteError: If it is invalid or its budgets break strict mode.
            """
            _check_manifest(candidate, path)
            if not config.strict_scope_budgets:
                return
            problems = scope_budget_problems(
                parse_manifest(candidate.read_text(encoding="utf-8"), str(path)),
                config.daily_budget_usd,
            )
            if problems:
                raise ConfigWriteError(problems)

        _replace_checked(path, edited, check)
        return ScopeBudgetSetting(scope_id=scope_id, daily_budget_usd=value, changed=True)

    @staticmethod
    def _overrides(config: LocalConfig) -> FileAutonomyOverrides:
        """Open the runtime autonomy overrides in the data directory.

        Args:
            config: The config.

        Returns:
            The overrides store.
        """
        return FileAutonomyOverrides(overrides_path(config.data_dir))


@dataclass(frozen=True, slots=True)
class _Usage:
    """Today's use of every daily budget, in millionths of a US dollar.

    Attributes:
        spent: Settled spend, by scope id, with the total under None.
        committed: Settled spend plus open reservations, keyed the same way.
    """

    spent: Mapping[str | None, int]
    committed: Mapping[str | None, int]


async def _budget_usage(
    data_dir: Path,
    ceiling: int | None,
    caps: Mapping[str, int],
    scope_ids: Sequence[str],
    clock: Callable[[], datetime],
) -> _Usage:
    """Read today's use of every daily budget from the ledger, if there is one.

    Args:
        data_dir: The data directory.
        ceiling: The global ceiling, in millionths of a US dollar, or None.
        caps: Each budgeted scope's budget, in millionths of a US dollar, by scope id.
        scope_ids: Every manifest scope, budgeted or not.
        clock: Returns the current time, which decides the budget day.

    Returns:
        The use of the ceiling and of each scope; empty if `omnissiah up` has not written a
        ledger yet.
    """
    if not (data_dir / BUDGET_DATABASE).exists():
        return _Usage(spent={}, committed={})
    store = SqliteBudget(data_dir, ceiling, clock=clock, scope_caps=caps)
    try:
        keys: list[str | None] = [None, *scope_ids]
        spent = {key: await store.spent_micro_usd(key) for key in keys}
        committed = {key: await store.committed_micro_usd(key) for key in keys}
    finally:
        store.close()
    return _Usage(spent=spent, committed=committed)


def _remaining(cap: int | None, committed: int) -> float | None:
    """Work out what remains of a budget, in US dollars.

    Args:
        cap: The budget, in millionths of a US dollar, or None for no budget.
        committed: What is committed against it, in millionths of a US dollar.

    Returns:
        The rest of the budget, never below zero, or None when there is no budget.
    """
    return None if cap is None else micro_to_usd(max(cap - committed, 0))


def _at_cap(cap: int | None, committed: int) -> bool:
    """Tell whether a budget is used up.

    Args:
        cap: The budget, in millionths of a US dollar, or None for no budget.
        committed: What is committed against it, in millionths of a US dollar.

    Returns:
        True if there is a budget and what is committed has reached it.
    """
    return cap is not None and committed >= cap


def _owner(smes: Sequence[Sme], scope_id: str) -> Sme | None:
    """Find the SME a manifest scope attaches to, preferring a live one.

    Args:
        smes: Every SME in the registry.
        scope_id: The manifest scope.

    Returns:
        The SME carrying the scope, or None if none does.
    """
    carrying = [sme for sme in smes if scope_id in sme.scope_ids]
    live = [sme for sme in carrying if sme.status is not SmeStatus.RETIRED]
    return (live or carrying or [None])[0]


def _key_line(key: str) -> re.Pattern[str]:
    """Match a bare top-level `key = value` line, capturing the value and what follows.

    Args:
        key: The bare key.

    Returns:
        The pattern, with groups `head`, `value` and `tail`.
    """
    return re.compile(
        rf"^(?P<head>[ \t]*{re.escape(key)}[ \t]*=[ \t]*)"
        r"(?P<value>\"[^\"\n]*\"|'[^'\n]*'|[^\s#]+)"
        r"(?P<tail>[^\n]*\n?)$"
    )


def _with_top_level_number(text: str, key: str, value: float | None) -> str:
    """Set, replace or remove a top-level numeric key in TOML text, keeping all else.

    Args:
        text: The TOML document.
        key: The bare top-level key.
        value: The number to write, or None to remove the key.

    Returns:
        The edited document.
    """
    lines = text.splitlines(keepends=True)
    first_table = next(
        (index for index, line in enumerate(lines) if TABLE_HEADER.match(line)), len(lines)
    )
    pattern = _key_line(key)
    literal = None if value is None else repr(float(value))
    for index, line in enumerate(lines[:first_table]):
        found = pattern.match(line)
        if found is None:
            continue
        if literal is None:
            del lines[index]
        else:
            lines[index] = f"{found['head']}{literal}{found['tail']}"
        return "".join(lines)
    if literal is None:
        return text
    insert_at = first_table
    while insert_at > 0 and (
        not lines[insert_at - 1].strip() or COMMENT.match(lines[insert_at - 1])
    ):
        insert_at -= 1
    if insert_at > 0 and not lines[insert_at - 1].endswith("\n"):
        lines[insert_at - 1] += "\n"
    lines.insert(insert_at, f"{key} = {literal}\n")
    return "".join(lines)


def _check_only_key_changed(
    before: str, after: str, key: str, value: float | None, path: Path
) -> None:
    """Check that an edit changed one top-level key and nothing else.

    Args:
        before: The document before the edit.
        after: The document after it.
        key: The key that was meant to change.
        value: The value it was meant to get, or None for removed.
        path: The config file, for error messages.

    Raises:
        ConfigWriteError: If either document is not valid TOML, or the edit changed
            anything besides the key.
    """
    try:
        expected = tomllib.loads(before)
        actual = tomllib.loads(after)
    except tomllib.TOMLDecodeError as error:
        raise ConfigWriteError([f"config file {path} is not valid TOML: {error}"]) from None
    if value is None:
        expected.pop(key, None)
    else:
        expected[key] = float(value)
    if actual != expected:
        message = f"{path}: cannot edit {key} safely; set it by hand"
        raise ConfigWriteError([message])


def _scope_documents(text: str) -> list[object] | None:
    """Parse manifest YAML down to its list of scope mappings.

    Args:
        text: The manifest YAML.

    Returns:
        The parsed `scopes` list, or None if the text is not YAML or has no such list.
    """
    try:
        document: object = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(document, dict):
        return None
    scopes = cast("dict[str, object]", document).get("scopes")
    return cast("list[object]", scopes) if isinstance(scopes, list) else None


def _scope_key_only_changed(before: str, after: str, index: int, key: str, value: object) -> bool:
    """Tell whether an edit set one scope's key and changed nothing else.

    Args:
        before: The manifest YAML before the edit.
        after: The manifest YAML after it.
        index: The scope's position in `scopes`.
        key: The scope key that was meant to change.
        value: The value it was meant to get, or None if it was meant to be removed.

    Returns:
        True if `after` parses as `before` with only that scope's key set to `value`,
        or removed when `value` is None.
    """
    try:
        expected: object = yaml.safe_load(before)
        actual: object = yaml.safe_load(after)
    except yaml.YAMLError:
        return False
    scopes = _scope_documents(before)
    if scopes is None or index >= len(scopes) or not isinstance(scopes[index], dict):
        return False
    patched = deepcopy(scopes)
    scope = cast("dict[str, object]", patched[index])
    if value is None:
        scope.pop(key, None)
    else:
        scope[key] = value
    if not isinstance(expected, dict):
        return False
    return actual == {**cast("dict[str, object]", expected), "scopes": patched}


def _yaml_key_line(key: str) -> re.Pattern[str]:
    """Match a block-style YAML line that sets a key to a plain scalar.

    Args:
        key: The key.

    Returns:
        A pattern with groups `head`, up to the value, `value` and `tail`, the rest of the
        line after the value, comment and newline included.
    """
    return re.compile(
        rf"^(?P<head>[ \t]*(?:-[ \t]+)?{re.escape(key)}[ \t]*:[ \t]*)"
        r"(?P<value>[^\s#]+)"
        r"(?P<tail>[^\n]*\n?)$"
    )


def _with_scope_key(
    text: str, index: int, key: str, literal: str | None, value: object
) -> str | None:
    """Set or remove one scope's key in manifest YAML, keeping every other byte.

    An existing line for the key has its value replaced, or is deleted to remove it;
    otherwise the line is added straight after the scope's `id` line, at the same
    indentation. Each candidate line is tried in turn, and the first edit that changes
    only that scope's key wins.

    Args:
        text: The manifest YAML.
        index: The scope's position in `scopes`.
        key: The scope key.
        literal: The YAML text to write as its value, or None to remove the key.
        value: What `literal` parses to, or None to remove the key.

    Returns:
        The edited YAML, or None if no line edit sets the key and nothing else. Removing
        a key the scope does not set returns the text unchanged.
    """
    lines = text.splitlines(keepends=True)
    pattern = _yaml_key_line(key)
    for position, line in enumerate(lines):
        found = pattern.match(line)
        if found is None:
            continue
        edited = [*lines]
        if literal is None:
            if found["head"].lstrip().startswith("-"):
                continue
            del edited[position]
        else:
            edited[position] = f"{found['head']}{literal}{found['tail']}"
        candidate = "".join(edited)
        if _scope_key_only_changed(text, candidate, index, key, value):
            return candidate
    if literal is None:
        return text if _scope_key_only_changed(text, text, index, key, None) else None
    for position, line in enumerate(lines):
        found = YAML_ID_LINE.match(line)
        if found is None:
            continue
        edited = [*lines]
        if not edited[position].endswith("\n"):
            edited[position] += "\n"
        indent = " " * len(found["lead"].expandtabs())
        edited.insert(position + 1, f"{indent}{key}: {literal}\n")
        candidate = "".join(edited)
        if _scope_key_only_changed(text, candidate, index, key, value):
            return candidate
    return None


def _usd_literal(usd: float) -> str:
    """Write an amount of US dollars as a YAML number without an exponent.

    Args:
        usd: The amount.

    Returns:
        The literal, such as `12.5`.
    """
    text = repr(usd)
    if "e" in text or "E" in text:
        text = f"{usd:.6f}".rstrip("0").rstrip(".")
    return text


def _replace_validated(path: Path, text: str, environ: Mapping[str, str]) -> None:
    """Replace a config file atomically, but only with a config that loads.

    Args:
        path: The config file.
        text: Its new content.
        environ: The environment to validate against.

    Raises:
        ConfigWriteError: If the new content is not a valid config. The temporary file
            is removed and the config file is unchanged.
    """

    def check(candidate: Path) -> None:
        """Load the candidate config.

        Args:
            candidate: The temporary file holding the new content.

        Raises:
            ConfigWriteError: If it is not a valid config.
        """
        try:
            load_config(candidate, environ)
        except ConfigError as error:
            raise ConfigWriteError(list(error.problems)) from None

    _replace_checked(path, text, check)


def _check_manifest(candidate: Path, path: Path) -> None:
    """Check that a candidate manifest is valid.

    Args:
        candidate: The temporary file holding the new manifest.
        path: The manifest file it would replace, to name in problems.

    Raises:
        ConfigWriteError: If it is not a valid manifest.
    """
    try:
        parse_manifest(candidate.read_text(encoding="utf-8"), str(path))
    except ManifestError as error:
        raise ConfigWriteError(list(error.problems)) from None


def _replace_checked(path: Path, text: str, check: Callable[[Path], None]) -> None:
    """Replace a file atomically, but only with content that passes a check.

    The new text goes to a temporary file beside the old one with the same permissions,
    is checked, and is renamed over the old file only if the check passes.

    Args:
        path: The file.
        text: Its new content.
        check: Raises `ConfigWriteError` if the temporary file is not acceptable.

    Raises:
        ConfigWriteError: If the check fails, or the filesystem refuses the write, such
            as a read-only file or directory. The temporary file is removed and the file
            is unchanged.
    """
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    except OSError as error:
        raise _write_refused(path, error) from None
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(mode)
        check(temporary)
        temporary.replace(path)
    except OSError as error:
        raise _write_refused(path, error) from None
    finally:
        temporary.unlink(missing_ok=True)


def _write_refused(path: Path, error: OSError) -> ConfigWriteError:
    """Explain a write the filesystem refused.

    Args:
        path: The file being written.
        error: What the filesystem raised.

    Returns:
        The refusal, naming the file and the filesystem's reason.
    """
    reason = error.strerror or type(error).__name__
    return ConfigWriteError([f"cannot write {path}: {reason}; check its permissions"])
