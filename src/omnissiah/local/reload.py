"""Hot reload: config and manifest edits reach a running `omnissiah up`.

`ConfigWatcher` fingerprints the config file and the manifest it names on every check,
which `omnissiah up` runs on a short interval. When either file's bytes change, whether
the local UI, the CLI, the MCP server or a hand edit changed them, the watcher loads and
validates both afresh and compares the result with the settings the supervisor runs on:

- Only the global daily ceiling or scope daily budgets changed: `on_budgets` swaps the
  budgets in place, so the next reservation uses them and nothing else is disturbed.
- Anything else changed, such as a scope opted in or out, a scope added or removed, or
  a manifest autonomy level: `on_rebuild` asks for a rebuild. `omnissiah up` stops
  claiming, lets every running turn finish, and wires local mode again from the new
  settings, so a newly opted-in scope gets its SME and an opted-out one takes no new
  wakes after its current turn.
- Nothing that matters changed, such as a comment: nothing happens.

An edit that does not load, fails validation, or changes something only a restart can
change, such as `data_dir`, is refused: the supervisor keeps the last good settings, the
problem is logged once as an error, and it is written to the reload state file, which
`omnissiah status` and the local config service read. The next edit is checked afresh.

The reload state file (`reload.json` in the data directory) records when the running
settings were applied, the last refused edit, and whether a rebuild is waiting for turns
to finish. `omnissiah up` removes it on exit, so it exists only while `up` runs.
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime  # noqa: TC003
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, ValidationError

from omnissiah.core.manifest import ManifestError, load_manifest, scope_budget_problems
from omnissiah.local.config import ConfigError, load_config

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from datetime import timedelta

    from omnissiah.core.manifest import Manifest
    from omnissiah.local.config import LocalConfig

logger = logging.getLogger(__name__)

RELOAD_STATE_FILE = "reload.json"
MISSING = b"\x00missing"

type SettingsHook = Callable[[Settings], None]
type ProblemCheck = Callable[[Settings], Sequence[str]]


class Change(StrEnum):
    """How a candidate's settings differ from the running ones.

    Attributes:
        NONE: Nothing the supervisor reads changed.
        BUDGETS: Only the global ceiling or scope daily budgets changed.
        REBUILD: Something changed that needs local mode wired again.
    """

    NONE = "none"
    BUDGETS = "budgets"
    REBUILD = "rebuild"


class ReloadState(BaseModel):
    """What the running `omnissiah up` last did with the config and manifest.

    Attributes:
        applied_at: When the settings it runs on were applied.
        error: Why the last edit was refused, or None if the last edit applied.
        failed_at: When the last edit was refused, or None.
        pending: Whether a rebuild is waiting for running turns to finish.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    applied_at: datetime
    error: str | None = None
    failed_at: datetime | None = None
    pending: bool = False


@dataclass(frozen=True, slots=True)
class Settings:
    """A loaded config and manifest, and the file bytes they were loaded from.

    Attributes:
        config: The config.
        manifest: The full manifest, opted-out scopes included.
        fingerprint: The digest of the config and manifest files they came from.
    """

    config: LocalConfig
    manifest: Manifest
    fingerprint: str


def reload_state_path(data_dir: Path) -> Path:
    """Locate the reload state file in a data directory.

    Args:
        data_dir: The data directory.

    Returns:
        The file's path.
    """
    return data_dir / RELOAD_STATE_FILE


def read_reload_state(data_dir: Path) -> ReloadState | None:
    """Read the running `omnissiah up`'s reload state.

    Args:
        data_dir: The data directory.

    Returns:
        The state, or None when `up` is not running or the file is unreadable.
    """
    try:
        return ReloadState.model_validate_json(reload_state_path(data_dir).read_bytes())
    except (OSError, ValidationError):
        return None


def write_reload_state(data_dir: Path, state: ReloadState) -> None:
    """Replace the reload state file atomically.

    Args:
        data_dir: The data directory.
        state: The state to record.
    """
    path = reload_state_path(data_dir)
    descriptor, name = tempfile.mkstemp(dir=data_dir, prefix=f".{RELOAD_STATE_FILE}.")
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(state.model_dump_json())
    Path(name).replace(path)


def clear_reload_state(data_dir: Path) -> None:
    """Remove the reload state file, as `omnissiah up` does on exit.

    Args:
        data_dir: The data directory.
    """
    reload_state_path(data_dir).unlink(missing_ok=True)


def _read(path: Path) -> bytes:
    """Read a file's bytes, or a marker if it cannot be read.

    Args:
        path: The file.

    Returns:
        The bytes, or `MISSING`.
    """
    try:
        return path.read_bytes()
    except OSError:
        return MISSING


def fingerprint(config_path: Path, manifest_path: Path) -> str:
    """Digest a config file and a manifest file together.

    Args:
        config_path: The config file.
        manifest_path: The manifest file.

    Returns:
        A digest that changes whenever either file's bytes or the manifest's path do.
    """
    digest = hashlib.sha256()
    for part in (_read(config_path), str(manifest_path).encode(), _read(manifest_path)):
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    return digest.hexdigest()


def current_settings(config: LocalConfig) -> Settings:
    """Load the manifest of an already loaded config, fingerprinting both files first.

    Args:
        config: The config `omnissiah up` starts with.

    Returns:
        The settings.

    Raises:
        ManifestError: If the manifest is invalid.
    """
    seen = fingerprint(config.source, config.manifest)
    return Settings(config, load_manifest(config.manifest), seen)


def _without_budgets(settings: Settings) -> tuple[LocalConfig, Manifest]:
    """Strip every budget setting, to compare what is left.

    Args:
        settings: The settings.

    Returns:
        The config and manifest with no ceiling, no strict budget check and no scope
        budgets.
    """
    config = replace(settings.config, daily_budget_usd=None, strict_scope_budgets=False)
    scopes = tuple(replace(scope, daily_budget_usd=None) for scope in settings.manifest.scopes)
    return config, replace(settings.manifest, scopes=scopes)


def classify(running: Settings, candidate: Settings) -> Change:
    """Decide how a candidate's settings reach a supervisor running on others.

    Args:
        running: The settings the supervisor runs on.
        candidate: The settings just loaded.

    Returns:
        The kind of change.
    """
    if (running.config, running.manifest) == (candidate.config, candidate.manifest):
        return Change.NONE
    if _without_budgets(running) == _without_budgets(candidate):
        return Change.BUDGETS
    return Change.REBUILD


def _no_problems(_settings: Settings) -> Sequence[str]:
    """Find nothing wrong with a candidate.

    Returns:
        No problems.
    """
    return ()


class ConfigWatcher:
    """Applies config and manifest edits to a running supervisor, or refuses them."""

    def __init__(  # noqa: PLR0913
        self,
        running: Settings,
        *,
        environ: Mapping[str, str],
        on_budgets: SettingsHook,
        on_rebuild: SettingsHook,
        clock: Callable[[], datetime],
        problems: ProblemCheck = _no_problems,
    ) -> None:
        """Watch the files the running settings were loaded from.

        Args:
            running: The settings the supervisor runs on.
            environ: The process environment the config is loaded with.
            on_budgets: Applies settings whose only change is to the daily budgets.
            on_rebuild: Asks for local mode to be wired again from these settings.
            clock: Returns the current, timezone-aware time.
            problems: Finds what keeps a candidate needing a rebuild from running, such
                as a missing credential.
        """
        self._running = running
        self._environ = environ
        self._on_budgets = on_budgets
        self._on_rebuild = on_rebuild
        self._clock = clock
        self._problems = problems
        self._seen = running.fingerprint
        self._manifest_path = running.config.manifest
        self._state = ReloadState(applied_at=clock())

    @property
    def running(self) -> Settings:
        """The settings last applied, or handed over for a rebuild."""
        return self._running

    @property
    def state(self) -> ReloadState:
        """What the watcher last did."""
        return self._state

    def start(self) -> None:
        """Record that the running settings were just applied."""
        self._record(ReloadState(applied_at=self._clock()))

    def check(self) -> Change | None:
        """Apply or refuse the files' current contents if they changed since last seen.

        Returns:
            The change applied, or None if the files are unchanged since the last check,
            a rebuild is already waiting, or the edit was refused.
        """
        if self._state.pending:
            return None
        config_path = self._running.config.source
        seen = fingerprint(config_path, self._manifest_path)
        if seen == self._seen:
            return None
        self._seen = seen
        try:
            config = load_config(config_path, self._environ)
            self._manifest_path = config.manifest
            self._seen = fingerprint(config_path, config.manifest)
            candidate = Settings(config, load_manifest(config.manifest), self._seen)
        except ConfigError as error:
            self._refuse(error.problems)
            return None
        except ManifestError as error:
            self._refuse([f"manifest: {problem}" for problem in error.problems])
            return None
        change = classify(self._running, candidate)
        problems = self._candidate_problems(candidate, change)
        if problems:
            self._refuse(problems)
            return None
        return self._apply(candidate, change)

    async def watch(
        self, interval: timedelta, sleep: Callable[[timedelta], Awaitable[None]]
    ) -> None:
        """Check on an interval until cancelled, logging rather than raising on failure.

        Args:
            interval: How long between checks.
            sleep: Waits for a duration.
        """
        while True:
            try:
                self.check()
            except Exception:
                logger.exception("checking the config for changes failed")
            await sleep(interval)

    def _candidate_problems(self, candidate: Settings, change: Change) -> list[str]:
        """Find what keeps a candidate from running.

        Args:
            candidate: The settings just loaded.
            change: How they differ from the running ones.

        Returns:
            One line per problem; empty if the candidate may be applied.
        """
        config = candidate.config
        problems: list[str] = []
        if config.data_dir != self._running.config.data_dir:
            problems.append("data_dir: changing it needs `omnissiah up` restarted")
        if config.strict_scope_budgets:
            problems.extend(
                f"manifest: {problem}"
                for problem in scope_budget_problems(candidate.manifest, config.daily_budget_usd)
            )
        if not problems and change is Change.REBUILD:
            problems.extend(self._problems(candidate))
        return problems

    def _apply(self, candidate: Settings, change: Change) -> Change:
        """Hand a valid candidate to the supervisor by the kind of change.

        Args:
            candidate: The settings just loaded.
            change: How they differ from the running ones.

        Returns:
            The change.
        """
        self._running = candidate
        now = self._clock()
        if change is Change.NONE:
            if self._state.error is not None:
                self._record(ReloadState(applied_at=self._state.applied_at))
            return change
        if change is Change.BUDGETS:
            self._on_budgets(candidate)
            logger.info("config reloaded: daily budgets applied to the next reservation")
            self._record(ReloadState(applied_at=now))
            return change
        logger.info("config changed: rebuilding once running turns finish")
        self._record(ReloadState(applied_at=self._state.applied_at, pending=True))
        self._on_rebuild(candidate)
        return change

    def _refuse(self, problems: Sequence[str]) -> None:
        """Keep the running settings, and log and record why an edit was refused.

        Args:
            problems: What is wrong with the edit.
        """
        error = "; ".join(problems)
        logger.error(
            "config reload refused; keeping the running config", extra={"problems": list(problems)}
        )
        self._record(self._state.model_copy(update={"error": error, "failed_at": self._clock()}))

    def _record(self, state: ReloadState) -> None:
        """Keep a new state and write it to the data directory, logging a failed write.

        Args:
            state: The state.
        """
        self._state = state
        try:
            write_reload_state(self._running.config.data_dir, state)
        except OSError:
            logger.exception("writing the reload state failed")


def reload_lines(state: ReloadState | None) -> list[str]:
    """Describe a reload state for `omnissiah status`, saying nothing when all is well.

    Args:
        state: The state, or None when `omnissiah up` is not running.

    Returns:
        A line for a refused edit and one for a rebuild waiting on running turns, or
        nothing when the running settings are the latest edit.
    """
    if state is None:
        return []
    lines: list[str] = []
    if state.error is not None:
        failed = "" if state.failed_at is None else f" at {state.failed_at:%Y-%m-%d %H:%M:%S %Z}"
        lines.append(
            f"CONFIG EDIT REFUSED{failed}: {state.error}. `omnissiah up` keeps the config "
            f"applied at {state.applied_at:%Y-%m-%d %H:%M:%S %Z}."
        )
    if state.pending:
        lines.append("config changed: `omnissiah up` rebuilds once running turns finish.")
    return lines
