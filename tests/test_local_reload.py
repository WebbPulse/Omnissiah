"""Tests for hot reload: config and manifest edits reaching a running `omnissiah up`."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import pytest

from omnissiah.core.manifest import Autonomy
from omnissiah.local import reload as reload_module
from omnissiah.local.config import load_config
from omnissiah.local.reload import (
    Change,
    ConfigWatcher,
    ReloadState,
    Settings,
    classify,
    clear_reload_state,
    current_settings,
    read_reload_state,
    reload_lines,
    reload_state_path,
    write_reload_state,
)
from tests.fakes import ManualClock

pytestmark = [pytest.mark.anyio, pytest.mark.unit]

START: Final = datetime(2026, 12, 10, 9, tzinfo=UTC)
CONFIG: Final = """\
manifest = "manifest.yaml"
data_dir = "data"
{extra}
[tracker]
kind = "standupless"
workspace_id = "ws-test"
api_url = "http://127.0.0.1:9"
"""
MANIFEST: Final = """\
version: 1
scopes:
  - id: omnissiah
    tracker: {{kind: project, id: OMNI}}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
    checks: [pytest]
    model: claude-opus-5-5
    autonomy: {autonomy}
{budget}  - id: standupless
    tracker: {{kind: project, id: STUP}}
    repos:
      - repo: WebbPulse/Standupless
        paths: ["**"]
    checks: [pytest]
    model: claude-opus-5-5
    enabled: {enabled}
"""


class Hooks:
    """Records what the watcher handed over.

    Attributes:
        budgets: The settings handed over as budget-only changes.
        rebuilds: The settings handed over for a rebuild.
    """

    def __init__(self) -> None:
        """Start with nothing handed over."""
        self.budgets: list[Settings] = []
        self.rebuilds: list[Settings] = []


def write_config(tmp_path: Path, extra: str = "") -> None:
    """Write the config file.

    Args:
        tmp_path: The directory.
        extra: Top-level keys to add.
    """
    (tmp_path / "config.toml").write_text(CONFIG.format(extra=extra))


def write_manifest(
    tmp_path: Path,
    *,
    autonomy: str = "observe",
    budget: str = "",
    enabled: str = "false",
) -> None:
    """Write the manifest file.

    Args:
        tmp_path: The directory.
        autonomy: The first scope's autonomy.
        budget: Extra lines for the first scope, such as its daily budget.
        enabled: Whether the second scope is opted in.
    """
    (tmp_path / "manifest.yaml").write_text(
        MANIFEST.format(autonomy=autonomy, budget=budget, enabled=enabled)
    )


def running(tmp_path: Path) -> Settings:
    """Write the default files and load them as the running settings.

    Args:
        tmp_path: The directory.

    Returns:
        The settings.
    """
    write_config(tmp_path)
    write_manifest(tmp_path)
    (tmp_path / "data").mkdir()
    return current_settings(load_config(tmp_path / "config.toml", {}))


def watcher(
    tmp_path: Path,
    clock: ManualClock,
    *,
    problems: list[str] | None = None,
) -> tuple[ConfigWatcher, Hooks]:
    """Watch the default files.

    Args:
        tmp_path: The directory.
        clock: The clock.
        problems: What the rebuild check reports, or None for nothing.

    Returns:
        The watcher, and what it handed over.
    """
    hooks = Hooks()
    found = [] if problems is None else problems
    watching = ConfigWatcher(
        running(tmp_path),
        environ={},
        on_budgets=hooks.budgets.append,
        on_rebuild=hooks.rebuilds.append,
        clock=clock,
        problems=lambda _settings: found,
    )
    watching.start()
    return watching, hooks


def state(tmp_path: Path) -> ReloadState:
    """Read the recorded reload state, which must exist.

    Args:
        tmp_path: The directory.

    Returns:
        The state.
    """
    found = read_reload_state(tmp_path / "data")
    assert found is not None
    return found


def test_unchanged_files_hand_nothing_over(tmp_path: Path) -> None:
    """Checks with no edit in between do nothing, and record when the config applied."""
    watching, hooks = watcher(tmp_path, ManualClock(START))
    assert watching.check() is None
    assert watching.check() is None
    assert (hooks.budgets, hooks.rebuilds) == ([], [])
    assert state(tmp_path) == ReloadState(applied_at=START)


def test_a_comment_only_edit_changes_nothing(tmp_path: Path) -> None:
    """An edit that leaves every setting alone is no change."""
    watching, hooks = watcher(tmp_path, ManualClock(START))
    path = tmp_path / "manifest.yaml"
    path.write_text("# a note\n" + path.read_text())
    assert watching.check() is Change.NONE
    assert (hooks.budgets, hooks.rebuilds) == ([], [])


def test_a_global_ceiling_change_swaps_only_the_budgets(tmp_path: Path) -> None:
    """A new global daily cap is handed over as a budget change, applied now."""
    clock = ManualClock(START)
    watching, hooks = watcher(tmp_path, clock)
    clock.advance(timedelta(minutes=3))
    write_config(tmp_path, "daily_budget_usd = 5.0\n")
    assert watching.check() is Change.BUDGETS
    ((applied,),) = [hooks.budgets]
    assert applied.config.daily_budget_usd == pytest.approx(5.0)
    assert hooks.rebuilds == []
    assert watching.running is applied
    assert state(tmp_path) == ReloadState(applied_at=clock.now)


def test_a_scope_budget_change_swaps_only_the_budgets(tmp_path: Path) -> None:
    """A new scope daily budget is handed over as a budget change."""
    watching, hooks = watcher(tmp_path, ManualClock(START))
    write_manifest(tmp_path, budget="    daily_budget_usd: 2.5\n")
    assert watching.check() is Change.BUDGETS
    (applied,) = hooks.budgets
    assert applied.manifest.scope("omnissiah").daily_budget_usd == pytest.approx(2.5)


def test_opting_a_scope_in_asks_for_a_rebuild_and_waits_for_it(tmp_path: Path) -> None:
    """Opting a scope in hands its settings over for a rebuild, then checks pause."""
    clock = ManualClock(START)
    watching, hooks = watcher(tmp_path, clock)
    clock.advance(timedelta(minutes=1))
    write_manifest(tmp_path, enabled="true")
    assert watching.check() is Change.REBUILD
    (rebuild,) = hooks.rebuilds
    assert rebuild.manifest.scope("standupless").enabled
    assert state(tmp_path) == ReloadState(applied_at=START, pending=True)
    write_manifest(tmp_path, enabled="false")
    assert watching.check() is None
    assert watching.running is rebuild
    assert hooks.budgets == []


def test_an_autonomy_edit_rebuilds(tmp_path: Path) -> None:
    """A manifest autonomy level needs local mode wired again."""
    watching, hooks = watcher(tmp_path, ManualClock(START))
    write_manifest(tmp_path, autonomy="act")
    assert watching.check() is Change.REBUILD
    (rebuild,) = hooks.rebuilds
    assert rebuild.manifest.scope("omnissiah").autonomy is Autonomy.ACT


def test_removing_a_scope_rebuilds(tmp_path: Path) -> None:
    """A scope removed from the manifest needs local mode wired again."""
    watching, hooks = watcher(tmp_path, ManualClock(START))
    text = (tmp_path / "manifest.yaml").read_text()
    (tmp_path / "manifest.yaml").write_text(text[: text.index("  - id: standupless")])
    assert watching.check() is Change.REBUILD
    (rebuild,) = hooks.rebuilds
    assert [scope.id for scope in rebuild.manifest.scopes] == ["omnissiah"]


def test_a_malformed_config_is_refused_logged_and_recorded_until_fixed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A config that does not parse keeps the running settings, once fixed it applies."""
    clock = ManualClock(START)
    watching, hooks = watcher(tmp_path, clock)
    before = watching.running
    caplog.set_level(logging.ERROR, logger=reload_module.__name__)
    clock.advance(timedelta(minutes=2))
    (tmp_path / "config.toml").write_text("manifest = [unclosed\n")
    assert watching.check() is None
    assert watching.check() is None
    assert watching.running is before
    assert caplog.text.count("config reload refused") == 1
    refused = state(tmp_path)
    assert refused.applied_at == START
    assert refused.failed_at == clock.now
    assert refused.error
    write_config(tmp_path, "daily_budget_usd = 3.0\n")
    assert watching.check() is Change.BUDGETS
    assert state(tmp_path) == ReloadState(applied_at=clock.now)
    assert len(hooks.budgets) == 1


def test_a_malformed_manifest_is_refused(tmp_path: Path) -> None:
    """A manifest that fails the schema keeps the running settings."""
    watching, hooks = watcher(tmp_path, ManualClock(START))
    write_manifest(tmp_path, autonomy="reckless")
    assert watching.check() is None
    assert (hooks.budgets, hooks.rebuilds) == ([], [])
    error = state(tmp_path).error
    assert error is not None
    assert error.startswith("manifest: ")


def test_fixing_a_refused_edit_back_to_the_running_settings_clears_the_error(
    tmp_path: Path,
) -> None:
    """Undoing a bad edit is no change, and the recorded error goes away."""
    watching, _hooks = watcher(tmp_path, ManualClock(START))
    write_manifest(tmp_path, autonomy="reckless")
    watching.check()
    write_manifest(tmp_path)
    assert watching.check() is Change.NONE
    assert state(tmp_path) == ReloadState(applied_at=START)


def test_a_data_dir_change_needs_a_restart(tmp_path: Path) -> None:
    """Moving the data directory is refused while `up` runs."""
    watching, hooks = watcher(tmp_path, ManualClock(START))
    text = (tmp_path / "config.toml").read_text().replace('"data"', '"elsewhere"')
    (tmp_path / "config.toml").write_text(text)
    assert watching.check() is None
    assert hooks.rebuilds == []
    assert "data_dir" in (state(tmp_path).error or "")


def test_strict_scope_budgets_over_the_ceiling_are_refused(tmp_path: Path) -> None:
    """With strict budgets, scope budgets above the ceiling are refused."""
    watching, hooks = watcher(tmp_path, ManualClock(START))
    write_config(tmp_path, "daily_budget_usd = 1.0\nstrict_scope_budgets = true\n")
    write_manifest(tmp_path, budget="    daily_budget_usd: 2.0\n")
    assert watching.check() is None
    assert hooks.budgets == []
    assert (state(tmp_path).error or "").startswith("manifest: ")


def test_a_rebuild_that_could_not_run_is_refused(tmp_path: Path) -> None:
    """A rebuild whose settings fail the run check, such as no credential, is refused."""
    watching, hooks = watcher(tmp_path, ManualClock(START), problems=["no Claude credential"])
    write_manifest(tmp_path, enabled="true")
    assert watching.check() is None
    assert hooks.rebuilds == []
    assert state(tmp_path).error == "no Claude credential"


def test_classify_compares_settings_not_bytes(tmp_path: Path) -> None:
    """Two loads of the same files are no change."""
    first = running(tmp_path)
    second = current_settings(load_config(tmp_path / "config.toml", {}))
    assert classify(first, second) is Change.NONE


async def test_watch_checks_on_its_interval_and_survives_a_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The watch loop logs a failed check and keeps checking."""
    watching, hooks = watcher(tmp_path, ManualClock(START))
    calls: list[timedelta] = []
    caplog.set_level(logging.ERROR, logger=reload_module.__name__)

    def boom(_settings: Settings) -> None:
        """Fail to apply.

        Raises:
            RuntimeError: Always.
        """
        msg = "swap failed"
        raise RuntimeError(msg)

    watching = ConfigWatcher(
        watching.running,
        environ={},
        on_budgets=boom,
        on_rebuild=hooks.rebuilds.append,
        clock=ManualClock(START),
    )

    async def sleep(delay: timedelta) -> None:
        """Count the wait, editing the config before the second check and ending at three.

        Args:
            delay: How long the loop waits.

        Raises:
            asyncio.CancelledError: On the third wait.
        """
        calls.append(delay)
        if len(calls) == 1:
            write_config(tmp_path, "daily_budget_usd = 4.0\n")
        if len(calls) == 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await watching.watch(timedelta(seconds=2), sleep)
    assert calls == [timedelta(seconds=2)] * 3
    assert "checking the config for changes failed" in caplog.text


def test_reload_state_round_trips_and_tolerates_a_bad_file(tmp_path: Path) -> None:
    """The state file reads back what was written, and a missing or bad file is None."""
    assert read_reload_state(tmp_path) is None
    recorded = ReloadState(applied_at=START, error="bad", failed_at=START, pending=True)
    write_reload_state(tmp_path, recorded)
    assert read_reload_state(tmp_path) == recorded
    reload_state_path(tmp_path).write_text("{not json")
    assert read_reload_state(tmp_path) is None
    clear_reload_state(tmp_path)
    clear_reload_state(tmp_path)
    assert not reload_state_path(tmp_path).exists()


def test_reload_lines_report_only_what_needs_attention() -> None:
    """Status says nothing when all is well, and names a refused edit and a pending rebuild."""
    assert reload_lines(None) == []
    assert reload_lines(ReloadState(applied_at=START)) == []
    lines = reload_lines(
        ReloadState(applied_at=START, error="manifest: bad", failed_at=START, pending=True)
    )
    assert lines == [
        (
            "CONFIG EDIT REFUSED at 2026-12-10 09:00:00 UTC: manifest: bad. `omnissiah up` "
            "keeps the config applied at 2026-12-10 09:00:00 UTC."
        ),
        "config changed: `omnissiah up` rebuilds once running turns finish.",
    ]
