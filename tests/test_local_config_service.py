"""Tests for the local config service the CLI, the MCP server and the local UI share."""

import asyncio
import math
from datetime import UTC, datetime
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from typer.testing import CliRunner

from omnissiah.cli import app
from omnissiah.core.manifest import (
    Autonomy,
    ManifestError,
    Model,
    TrackerScope,
    TrackerScopeKind,
    load_manifest,
)
from omnissiah.core.models import AgentId, WakeReason
from omnissiah.core.registry import ChangeKind, Sme, SmeChange, SmeStatus
from omnissiah.local import control
from omnissiah.local.config import ConfigError
from omnissiah.local.config_service import (
    ConfigWriteError,
    GlobalCap,
    LocalConfigService,
    ScopeEnabled,
)
from omnissiah.local.registry_store import SqliteRegistryStore
from tests.fakes import ManualClock

pytestmark = [pytest.mark.anyio, pytest.mark.component]

CORE = AgentId("project-OMNI")
NOW = datetime(2026, 12, 10, 9, tzinfo=UTC)
BUDGET_VAR = "OMNISSIAH_DAILY_BUDGET_USD"
CONFIG = """\
# Omnissiah local config, kept by hand.
manifest = "manifest.yaml"
data_dir = "data"  # beside this file

# The tracker it watches.
[tracker]
kind = "standupless"
workspace_id = "ws-1"
"""
MANIFEST = """\
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
  - id: site
    tracker: {kind: project, id: WEB}
    repos:
      - repo: WebbPulse/WebbPulse-Site
        paths: ["**"]
    checks: [pytest]
    autonomy: observe
    model: claude-opus-5-5
"""


def _setup(tmp_path: Path, config: str = CONFIG) -> Path:
    """Write a config and its manifest.

    Args:
        tmp_path: The directory to write into.
        config: The config file's text.

    Returns:
        The config file path.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(config)
    return path


async def _register(tmp_path: Path) -> None:
    """Register the core SME, carrying the `omnissiah` scope, in the data directory.

    Args:
        tmp_path: The directory holding the config.
    """
    store = SqliteRegistryStore(tmp_path / "data")
    sme = Sme(
        agent_id=CORE,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
        name="Omnissiah",
        status=SmeStatus.DORMANT,
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        scope_ids=("omnissiah",),
    )
    try:
        await store.apply([SmeChange(kind=ChangeKind.CREATED, after=sme)])
    finally:
        store.close()


async def _ready(tmp_path: Path, config: str = CONFIG) -> LocalConfigService:
    """Write a config and manifest, register the core SME and bind a service.

    Args:
        tmp_path: The directory to write into.
        config: The config file's text.

    Returns:
        The service.
    """
    path = _setup(tmp_path, config)
    await _register(tmp_path)
    return _service(path)


def _service(path: Path, environ: dict[str, str] | None = None) -> LocalConfigService:
    """Bind a service to a config file on a fixed clock.

    Args:
        path: The config file.
        environ: The environment; empty by default.

    Returns:
        The service.
    """
    return LocalConfigService(path, environ or {}, clock=ManualClock(NOW))


async def test_scopes_list_every_manifest_scope_with_its_sme(tmp_path: Path) -> None:
    """Every manifest scope is listed, with its SME when one exists."""
    service = await _ready(tmp_path)
    views = await service.scopes()
    assert [view.scope_id for view in views] == ["omnissiah", "site"]
    core, site = views
    assert (core.agent_id, core.autonomy, core.source, core.paused) == (
        CORE,
        Autonomy.PROPOSE,
        "manifest",
        False,
    )
    assert core.tracker == "project OMNI"
    assert (site.agent_id, site.sme_status, site.paused) == (None, None, False)


async def test_autonomy_override_and_clear_show_their_source(tmp_path: Path) -> None:
    """An override changes the effective autonomy and its source until it is cleared."""
    service = await _ready(tmp_path)
    setting = await service.set_autonomy("omnissiah", Autonomy.SHADOW)
    assert (setting.autonomy, setting.source) == (Autonomy.SHADOW, "override")
    core = (await service.scopes())[0]
    assert (core.manifest_autonomy, core.autonomy, core.source) == (
        Autonomy.PROPOSE,
        Autonomy.SHADOW,
        "override",
    )
    assert await service.autonomy_overrides() == {"omnissiah": Autonomy.SHADOW}
    cleared = await service.set_autonomy("omnissiah", None)
    assert (cleared.autonomy, cleared.source) == (Autonomy.PROPOSE, "manifest")
    assert await service.autonomy_overrides() == {}


async def test_autonomy_refuses_an_unknown_scope(tmp_path: Path) -> None:
    """An override for a scope the manifest lacks is refused and nothing is written."""
    service = await _ready(tmp_path)
    with pytest.raises(control.UnknownScopeError):
        await service.set_autonomy("nope", Autonomy.ACT)
    assert not (tmp_path / "data" / "autonomy.json").exists()


async def test_pause_and_resume_show_in_scopes_and_status(tmp_path: Path) -> None:
    """Pausing flips the scope's SME, and a second pause changes nothing."""
    service = await _ready(tmp_path)
    change = await service.set_paused("all", paused=True)
    assert (change.paused, change.changed) == (True, (CORE,))
    assert (await service.set_paused(CORE, paused=True)).changed == ()
    assert (await service.scopes())[0].paused
    assert [row.status for row in (await service.status()).rows] == [SmeStatus.PAUSED]
    assert (await service.set_paused(CORE, paused=False)).changed == (CORE,)
    assert not (await service.scopes())[0].paused


async def test_pause_refuses_an_unknown_sme(tmp_path: Path) -> None:
    """Pausing an SME the registry lacks is refused."""
    service = await _ready(tmp_path)
    with pytest.raises(control.UnknownSmeError):
        await service.set_paused("project-NOPE", paused=True)


async def test_wake_queues_a_manual_event_at_the_service_clock(tmp_path: Path) -> None:
    """A wake is a manual event stamped with the service's clock."""
    service = await _ready(tmp_path)
    event = await service.wake(CORE, "look")
    assert (event.reason, event.subject, event.occurred_at) == (WakeReason.MANUAL, "look", NOW)


async def test_kill_switch_engage_twice_then_release(tmp_path: Path) -> None:
    """Engaging reports whether it was already on, and release returns the old state."""
    service = await _ready(tmp_path)
    assert await service.kill_switch() is None
    first = await service.engage_kill_switch("incident")
    assert (first.already_engaged, first.state.reason, first.state.engaged_at) == (
        False,
        "incident",
        NOW,
    )
    assert (await service.engage_kill_switch("again")).already_engaged
    assert (await service.status()).kill_switch is not None
    assert await service.release_kill_switch() is not None
    assert await service.kill_switch() is None


async def test_reads_fail_on_an_invalid_config(tmp_path: Path) -> None:
    """A config that does not load is reported, not guessed at."""
    service = await _ready(tmp_path, '[tracker]\nkind = "bogus"\n')
    with pytest.raises(ConfigError):
        await service.scopes()


def test_global_cap_reports_its_source(tmp_path: Path) -> None:
    """The cap is unset, from the file, or from the environment over the file."""
    path = _setup(tmp_path)
    assert _service(path).global_cap() == GlobalCap(daily_budget_usd=None, source="unset")
    _service(path).set_global_cap(5)
    assert _service(path).global_cap() == GlobalCap(daily_budget_usd=5.0, source="file")
    assert _service(path, {BUDGET_VAR: "7"}).global_cap() == GlobalCap(
        daily_budget_usd=7.0, source="environment"
    )


def test_set_global_cap_inserts_it_at_top_level_keeping_comments(tmp_path: Path) -> None:
    """A new cap goes above the first table, and every other line is kept as it was."""
    path = _setup(tmp_path)
    cap = _service(path).set_global_cap(12.5)
    assert cap == GlobalCap(daily_budget_usd=12.5, source="file")
    assert path.read_text() == CONFIG.replace(
        'data_dir = "data"  # beside this file\n',
        'data_dir = "data"  # beside this file\ndaily_budget_usd = 12.5\n',
    )


def test_set_global_cap_replaces_the_value_and_keeps_its_comment(tmp_path: Path) -> None:
    """Changing an existing cap rewrites only its value."""
    before = CONFIG.replace(
        'manifest = "manifest.yaml"\n',
        'daily_budget_usd = 3  # dollars\nmanifest = "manifest.yaml"\n',
    )
    path = _setup(tmp_path, before)
    _service(path).set_global_cap(12.5)
    assert path.read_text() == before.replace("= 3  #", "= 12.5  #")


def test_set_global_cap_none_removes_the_line(tmp_path: Path) -> None:
    """Removing the cap deletes its line and nothing else."""
    path = _setup(tmp_path)
    _service(path).set_global_cap(4)
    assert _service(path).set_global_cap(None) == GlobalCap(daily_budget_usd=None, source="unset")
    assert path.read_text() == CONFIG


def test_set_global_cap_appends_when_the_file_has_no_tables(tmp_path: Path) -> None:
    """A file with no table and no final newline gets the cap on its own last line."""
    config = 'manifest = "manifest.yaml"\ntracker.kind = "standupless"'
    path = _setup(tmp_path, config)
    _service(path).set_global_cap(2)
    assert path.read_text() == config + "\ndaily_budget_usd = 2.0\n"


@pytest.mark.parametrize("value", [0.0, -1.0, math.nan, math.inf])
def test_set_global_cap_refuses_a_non_positive_or_non_finite_value(
    tmp_path: Path, value: float
) -> None:
    """An invalid cap is refused with a typed error and the file is left untouched."""
    path = _setup(tmp_path)
    with pytest.raises(ConfigWriteError) as raised:
        _service(path).set_global_cap(value)
    assert raised.value.problems == ("daily_budget_usd: must be a positive number of US dollars",)
    assert path.read_text() == CONFIG


def test_set_global_cap_refuses_when_the_result_would_not_load(tmp_path: Path) -> None:
    """A write that leaves an invalid config is refused, untouched and with no temp file."""
    broken = CONFIG.replace('kind = "standupless"', 'kind = "bogus"')
    path = _setup(tmp_path, broken)
    with pytest.raises(ConfigWriteError) as raised:
        _service(path).set_global_cap(10)
    assert any("tracker.kind" in problem for problem in raised.value.problems)
    assert path.read_text() == broken
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["config.toml", "manifest.yaml"]


def test_set_global_cap_refuses_a_file_it_cannot_edit_safely(tmp_path: Path) -> None:
    """A cap written as a quoted key is not edited blindly; the file stays as it was."""
    quoted = '"daily_budget_usd" = 3\n' + CONFIG
    path = _setup(tmp_path, quoted)
    with pytest.raises(ConfigWriteError):
        _service(path).set_global_cap(10)
    assert path.read_text() == quoted


def test_set_global_cap_replaces_the_file_atomically_with_its_mode(tmp_path: Path) -> None:
    """The cap lands by renaming a new file over the old one, keeping its permissions."""
    path = _setup(tmp_path)
    path.chmod(0o600)
    inode = path.stat().st_ino
    _service(path).set_global_cap(9)
    assert path.stat().st_ino != inode
    assert path.stat().st_mode & 0o777 == 0o600
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["config.toml", "manifest.yaml"]


def test_set_global_cap_validates_without_the_environment_override(tmp_path: Path) -> None:
    """The written value is checked on its own, and the override still wins afterwards."""
    path = _setup(tmp_path)
    cap = _service(path, {BUDGET_VAR: "7"}).set_global_cap(3)
    assert cap == GlobalCap(daily_budget_usd=7.0, source="environment")
    assert "daily_budget_usd = 3.0" in path.read_text()


COMMENTED_MANIFEST = """\
# Scopes Omnissiah may run, kept by hand.
version: 1
scopes:
  - id: omnissiah  # the core
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
  # The site is on hold.
  - tracker:
      kind: project
      id: site
    id: site
    repos:
      - repo: WebbPulse/WebbPulse-Site
        paths: ["**"]
    checks: [pytest]
    model: claude-opus-5-5
"""


def _manifest_service(tmp_path: Path, manifest: str = COMMENTED_MANIFEST) -> LocalConfigService:
    """Write a config and a given manifest, and bind a service.

    Args:
        tmp_path: The directory to write into.
        manifest: The manifest's text.

    Returns:
        The service.
    """
    path = _setup(tmp_path)
    (tmp_path / "manifest.yaml").write_text(manifest)
    return _service(path)


async def test_scopes_show_each_scope_opt_in(tmp_path: Path) -> None:
    """`scopes` reports every scope opted in until the manifest opts one out."""
    service = await _ready(tmp_path)
    assert [view.enabled for view in await service.scopes()] == [True, True]
    service.set_scope_enabled("site", enabled=False)
    assert [view.enabled for view in await service.scopes()] == [True, False]


def test_disable_writes_enabled_false_under_the_id_and_keeps_comments(tmp_path: Path) -> None:
    """Opting out adds one `enabled: false` line under the scope's id; nothing else moves."""
    service = _manifest_service(tmp_path)
    result = service.set_scope_enabled("omnissiah", enabled=False)
    assert result == ScopeEnabled(scope_id="omnissiah", enabled=False, changed=True)
    expected = COMMENTED_MANIFEST.replace(
        "  - id: omnissiah  # the core\n", "  - id: omnissiah  # the core\n    enabled: false\n"
    )
    assert (tmp_path / "manifest.yaml").read_text() == expected
    assert load_manifest(tmp_path / "manifest.yaml").scope("omnissiah").enabled is False


def test_disable_finds_an_id_that_is_not_the_first_key(tmp_path: Path) -> None:
    """A scope whose tracker id equals its own id still gets the flag in the right place."""
    service = _manifest_service(tmp_path)
    service.set_scope_enabled("site", enabled=False)
    text = (tmp_path / "manifest.yaml").read_text()
    assert "    id: site\n    enabled: false\n" in text
    manifest = load_manifest(tmp_path / "manifest.yaml")
    assert [scope.enabled for scope in manifest.scopes] == [True, False]
    assert manifest.scope("site").tracker.id == "site"


def test_enable_rewrites_the_existing_line_in_place(tmp_path: Path) -> None:
    """Opting back in flips the existing flag and keeps its trailing comment."""
    opted_out = COMMENTED_MANIFEST.replace(
        "    autonomy: propose\n",
        "    enabled: false  # paused for the demo\n    autonomy: propose\n",
    )
    service = _manifest_service(tmp_path, opted_out)
    result = service.set_scope_enabled("omnissiah", enabled=True)
    assert result.changed is True
    assert (tmp_path / "manifest.yaml").read_text() == opted_out.replace(
        "enabled: false  #", "enabled: true  #"
    )


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], max_examples=25)
@given(
    scope_id=st.sampled_from(["omnissiah", "site"]),
    comment=st.text(st.characters(blacklist_categories=("Cc", "Cs", "Zl", "Zp")), max_size=40),
)
def test_setting_the_current_value_leaves_the_manifest_byte_identical(
    tmp_path: Path, scope_id: str, comment: str
) -> None:
    """Writing a flag a scope already has changes no byte and does not touch the file."""
    manifest = f"# {comment}\n{COMMENTED_MANIFEST}"
    service = _manifest_service(tmp_path, manifest)
    path = tmp_path / "manifest.yaml"
    original = path.read_bytes()
    inode = path.stat().st_ino
    result = service.set_scope_enabled(scope_id, enabled=True)
    assert result.changed is False
    assert path.read_bytes() == original
    assert path.stat().st_ino == inode


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], max_examples=25)
@given(
    scope_id=st.sampled_from(["omnissiah", "site"]),
    comment=st.text(st.characters(blacklist_categories=("Cc", "Cs", "Zl", "Zp")), max_size=40),
)
def test_disable_adds_one_line_and_keeps_every_other_byte(
    tmp_path: Path, scope_id: str, comment: str
) -> None:
    """Opting a scope out adds only its `enabled: false` line to the manifest."""
    manifest = f"# {comment}\n{COMMENTED_MANIFEST}"
    service = _manifest_service(tmp_path, manifest)
    service.set_scope_enabled(scope_id, enabled=False)
    after = (tmp_path / "manifest.yaml").read_text()
    assert after.count("enabled: false") == 1
    assert after.replace("    enabled: false\n", "", 1) == manifest


def test_disable_then_enable_round_trips_to_the_same_manifest(tmp_path: Path) -> None:
    """Opting out and back in leaves a manifest that loads exactly as the original."""
    service = _manifest_service(tmp_path)
    path = tmp_path / "manifest.yaml"
    before = load_manifest(path)
    service.set_scope_enabled("site", enabled=False)
    service.set_scope_enabled("site", enabled=True)
    assert load_manifest(path) == before


def test_set_scope_enabled_refuses_an_unknown_scope(tmp_path: Path) -> None:
    """A scope the manifest lacks is refused and the manifest is unchanged."""
    service = _manifest_service(tmp_path)
    with pytest.raises(control.UnknownScopeError):
        service.set_scope_enabled("nope", enabled=False)
    assert (tmp_path / "manifest.yaml").read_text() == COMMENTED_MANIFEST


def test_set_scope_enabled_refuses_a_flow_style_scope(tmp_path: Path) -> None:
    """A scope written as one flow mapping is not edited blindly; the file stays as it was."""
    flow = (
        "version: 1\n"
        "scopes:\n"
        '  - {id: a, tracker: {kind: project, id: A}, repos: [{repo: o/r, paths: ["**"]}],\n'
        "     checks: [], model: claude-opus-5-5}\n"
    )
    service = _manifest_service(tmp_path, flow)
    with pytest.raises(ConfigWriteError):
        service.set_scope_enabled("a", enabled=False)
    assert (tmp_path / "manifest.yaml").read_text() == flow


def test_set_scope_enabled_refuses_an_invalid_manifest(tmp_path: Path) -> None:
    """A manifest that does not load is reported and left alone."""
    service = _manifest_service(tmp_path, "version: 1\nscopes: nope\n")
    with pytest.raises(ManifestError):
        service.set_scope_enabled("a", enabled=False)


def test_set_scope_enabled_replaces_the_manifest_atomically_with_its_mode(tmp_path: Path) -> None:
    """The flag lands by renaming a new file over the old one, keeping its permissions."""
    service = _manifest_service(tmp_path)
    path = tmp_path / "manifest.yaml"
    path.chmod(0o640)
    inode = path.stat().st_ino
    service.set_scope_enabled("omnissiah", enabled=False)
    assert path.stat().st_ino != inode
    assert path.stat().st_mode & 0o777 == 0o640
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["config.toml", "manifest.yaml"]


def _invoke(*args: str) -> tuple[int, str]:
    """Run the CLI.

    Args:
        *args: The command line.

    Returns:
        The exit code and the combined output.
    """
    result = CliRunner().invoke(app, list(args), env={BUDGET_VAR: None})
    return result.exit_code, result.output


def test_cli_config_set_daily_budget_keeps_comments(tmp_path: Path) -> None:
    """`config set daily-budget` writes the cap and keeps the file's comments."""
    path = _setup(tmp_path)
    code, output = _invoke("config", "set", "daily-budget", "12.5", "-c", str(path))
    assert code == 0
    assert output == f"daily_budget_usd = 12.5 in {path}.\n"
    text = path.read_text()
    assert "daily_budget_usd = 12.5\n" in text
    assert "# The tracker it watches." in text
    assert _invoke("config", "set", "daily-budget", "off", "-c", str(path)) == (
        0,
        f"Removed daily_budget_usd from {path}.\n",
    )
    assert path.read_text() == CONFIG


@pytest.mark.parametrize("value", ["-3", "0", "lots", "nan", "inf"])
def test_cli_config_set_daily_budget_refuses_invalid_values(tmp_path: Path, value: str) -> None:
    """An invalid cap exits non-zero and leaves the file unchanged."""
    path = _setup(tmp_path)
    code, output = _invoke("config", "set", "daily-budget", "-c", str(path), "--", value)
    assert code == 1
    assert "daily_budget_usd: must be a positive number of US dollars" in output
    assert path.read_text() == CONFIG


def test_cli_scopes_lists_autonomy_source_and_pause(tmp_path: Path) -> None:
    """`scopes` shows every manifest scope with its opt-in, autonomy, source, pause and SME."""
    config = str(_setup(tmp_path))
    asyncio.run(_register(tmp_path))
    assert _invoke("autonomy", "omnissiah", "act", "-c", config)[0] == 0
    assert _invoke("pause", CORE, "-c", config)[0] == 0
    code, output = _invoke("scopes", "-c", config)
    assert code == 0
    assert output.splitlines() == [
        "SCOPE      ENABLED  AUTONOMY  SOURCE    PAUSED  SME",
        f"omnissiah  yes      act       override  yes     {CORE}",
        "site       yes      observe   manifest  no      - (created by `omnissiah up`)",
    ]
