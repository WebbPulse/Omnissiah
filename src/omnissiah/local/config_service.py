"""The one reader and writer of a local install's operator settings.

`LocalConfigService` is what the `omnissiah` CLI, the `omnissiah mcp` server and the local
UI call to read and change the settings an operator controls: the manifest scopes with
their opt-in flag and effective autonomy, runtime autonomy overrides in `autonomy.json`,
SME pause state, the global kill switch and the global daily cap in the config TOML.
Going through one service keeps every frontend in step.

The config is loaded afresh on every call, so an edit made by any frontend, or by hand,
applies to the next call without a restart. Writes to the config file change only the
setting asked for, keep the rest of the file byte for byte, and replace the file
atomically after the result passes `load_config`; a write that would leave the config
invalid is refused with `ConfigWriteError` and the file is left untouched.

A scope's opt-in flag is written to the manifest the same way: only that scope's
`enabled` line changes or is added, every other byte is kept, comments included, and the
result must parse as the same manifest with only that flag changed and pass the schema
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
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from omnissiah.core.manifest import Autonomy, ManifestError, load_manifest, parse_manifest
from omnissiah.core.registry import SmeStatus
from omnissiah.local import control
from omnissiah.local.autonomy import FileAutonomyOverrides, overrides_path
from omnissiah.local.config import (
    ConfigError,
    default_config_path,
    load_config,
    override_variable,
)
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.traffic_store import SqliteTrafficStore

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import AgentId, Event
    from omnissiah.core.registry import KillSwitchState, Sme
    from omnissiah.local.config import LocalConfig

DAILY_BUDGET_KEY = "daily_budget_usd"
DAILY_BUDGET_PROBLEM = f"{DAILY_BUDGET_KEY}: must be a positive number of US dollars"
TABLE_HEADER = re.compile(r"\s*\[")
COMMENT = re.compile(r"\s*#")
ENABLED_KEY = "enabled"
YAML_ID_LINE = re.compile(r"^(?P<lead>[ \t]*(?:-[ \t]+)?)id[ \t]*:[^\n]*\n?$")
YAML_ENABLED_LINE = re.compile(
    r"^(?P<head>[ \t]*(?:-[ \t]+)?enabled[ \t]*:[ \t]*)"
    r"(?P<value>[^\s#]+)"
    r"(?P<tail>[^\n]*\n?)$"
)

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
    """

    rows: tuple[control.SmeRow, ...]
    kill_switch: KillSwitchState | None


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
            The SMEs with their effective autonomy, queue, lease and caps, and the switch.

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
        try:
            rows = await control.status_rows(store, queue, manifest, levels, traffic)
            killed = await store.kill_switch()
        finally:
            traffic.close()
            queue.close()
            store.close()
        return StatusView(rows=tuple(rows), kill_switch=killed)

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
        it atomically replaces the file. A running `up` applies it once it reloads the
        manifest; the next `up` or `plan` applies it at once.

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
                written in flow style. The file is unchanged.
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
        edited = _with_scope_enabled(text, index, enabled=enabled)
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

    async def wake(self, agent_id: AgentId, note: str = "") -> Event:
        """Queue a manual wake for an SME, claimable at once.

        Args:
            agent_id: The SME to wake.
            note: Why, which the SME sees as the event's subject.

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
            return await control.wake(store, queue, agent_id, note=note, clock=self._clock)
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

    @staticmethod
    def _overrides(config: LocalConfig) -> FileAutonomyOverrides:
        """Open the runtime autonomy overrides in the data directory.

        Args:
            config: The config.

        Returns:
            The overrides store.
        """
        return FileAutonomyOverrides(overrides_path(config.data_dir))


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


def _flag_only_changed(before: str, after: str, index: int, *, enabled: bool) -> bool:
    """Tell whether an edit set one scope's `enabled` flag and changed nothing else.

    Args:
        before: The manifest YAML before the edit.
        after: The manifest YAML after it.
        index: The scope's position in `scopes`.
        enabled: The value the flag was meant to get.

    Returns:
        True if `after` parses as `before` with only that scope's flag set to `enabled`.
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
    cast("dict[str, object]", patched[index])[ENABLED_KEY] = enabled
    if not isinstance(expected, dict):
        return False
    return actual == {**cast("dict[str, object]", expected), "scopes": patched}


def _with_scope_enabled(text: str, index: int, *, enabled: bool) -> str | None:
    """Set one scope's `enabled` flag in manifest YAML, keeping every other byte.

    An existing `enabled` line has its value replaced; otherwise the line is added
    straight after the scope's `id` line, at the same indentation. Each candidate line is
    tried in turn, and the first edit that changes only that scope's flag wins.

    Args:
        text: The manifest YAML.
        index: The scope's position in `scopes`.
        enabled: The value to write.

    Returns:
        The edited YAML, or None if no line edit sets the flag and nothing else.
    """
    literal = "true" if enabled else "false"
    lines = text.splitlines(keepends=True)
    for position, line in enumerate(lines):
        found = YAML_ENABLED_LINE.match(line)
        if found is None:
            continue
        edited = [*lines]
        edited[position] = f"{found['head']}{literal}{found['tail']}"
        candidate = "".join(edited)
        if _flag_only_changed(text, candidate, index, enabled=enabled):
            return candidate
    for position, line in enumerate(lines):
        found = YAML_ID_LINE.match(line)
        if found is None:
            continue
        edited = [*lines]
        if not edited[position].endswith("\n"):
            edited[position] += "\n"
        indent = " " * len(found["lead"].expandtabs())
        edited.insert(position + 1, f"{indent}{ENABLED_KEY}: {literal}\n")
        candidate = "".join(edited)
        if _flag_only_changed(text, candidate, index, enabled=enabled):
            return candidate
    return None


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
        ConfigWriteError: If the check fails. The temporary file is removed and the file
            is unchanged.
    """
    mode = stat.S_IMODE(path.stat().st_mode)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(mode)
        check(temporary)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
