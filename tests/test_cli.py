"""Tests for the `omnissiah` operator commands, run through Typer."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from omnissiah.cli import app
from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import AgentId, SessionRef
from omnissiah.core.registry import ChangeKind, PauseOrigin, Sme, SmeChange, SmeStatus
from omnissiah.core.subagents import SubagentReport, SubagentStatus
from omnissiah.local.autonomy import FileAutonomyOverrides, overrides_path
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.subagent_store import SqliteSubagentStore

pytestmark = pytest.mark.component

CORE = AgentId("project-OMNI")
NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
CONFIG = """\
manifest = "manifest.yaml"
data_dir = "data"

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
"""


def _setup(tmp_path: Path, *, with_sme: bool = True) -> Path:
    """Write a config and manifest, and optionally register the core SME.

    Args:
        tmp_path: The directory to write into.
        with_sme: Whether the registry holds the core SME.

    Returns:
        The config file path.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    if with_sme:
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
        asyncio.run(store.apply([SmeChange(kind=ChangeKind.CREATED, after=sme)]))
        store.close()
    return path


def _invoke(*args: str) -> tuple[int, str]:
    """Run the CLI.

    Args:
        *args: The command line.

    Returns:
        The exit code and the combined output.
    """
    result = CliRunner().invoke(app, list(args))
    return result.exit_code, result.output


def test_status_with_no_smes_points_at_up(tmp_path: Path) -> None:
    """An empty registry tells the operator to run `up`."""
    config = _setup(tmp_path, with_sme=False)
    code, output = _invoke("status", "-c", str(config))
    assert code == 0
    assert "omnissiah up" in output


def test_wake_pause_status_resume(tmp_path: Path) -> None:
    """Wake queues an event, pause and resume flip the SME, and status shows both."""
    config = str(_setup(tmp_path))
    assert _invoke("wake", CORE, "-c", config, "-m", "look") == (0, f"Queued a wake for {CORE}.\n")
    code, _ = _invoke("pause", "all", "-c", config)
    assert code == 0
    code, output = _invoke("status", "-c", config)
    assert code == 0
    assert CORE in output
    assert "paused" in output
    code, _ = _invoke("resume", CORE, "-c", config)
    assert code == 0
    assert "paused" not in _invoke("status", "-c", config)[1]


def test_status_counts_the_swarm(tmp_path: Path) -> None:
    """`status` ends with the swarm: SMEs plus the subagents each spawned, by state."""
    config = str(_setup(tmp_path))
    store = SqliteSubagentStore(tmp_path / "data")
    report = SubagentReport("fix-login", SubagentStatus.RUNNING)
    asyncio.run(store.changed(CORE, "WebbPulse/Omnissiah", report))
    store.close()
    code, output = _invoke("status", "-c", config)
    assert code == 0
    assert (
        "Swarm: 2 agents, 1 SMEs and 1 subagents (0 queued, 1 running, 0 finished, 0 failed)"
        in output
    )
    assert f"  {CORE}: 1 subagents (0 queued, 1 running, 0 finished, 0 failed)" in output


def test_wake_unknown_sme_fails(tmp_path: Path) -> None:
    """Waking an SME the registry does not have exits non-zero."""
    config = str(_setup(tmp_path))
    code, _ = _invoke("wake", "project-NOPE", "-c", config)
    assert code != 0


def test_autonomy_writes_the_overrides_file(tmp_path: Path) -> None:
    """`autonomy` writes the scope's override, and `manifest` clears it."""
    config = str(_setup(tmp_path))
    overrides = FileAutonomyOverrides(overrides_path(tmp_path / "data"))
    code, output = _invoke("autonomy", "omnissiah", "shadow", "-c", config)
    assert code == 0
    assert "shadow" in output
    assert asyncio.run(overrides.levels()) == {"omnissiah": Autonomy.SHADOW}
    assert "shadow*" in _invoke("status", "-c", config)[1]
    code, output = _invoke("autonomy", "omnissiah", "manifest", "-c", config)
    assert code == 0
    assert "propose" in output
    assert asyncio.run(overrides.levels()) == {}


def test_autonomy_refuses_bad_level_and_scope(tmp_path: Path) -> None:
    """An unknown level or scope exits non-zero and writes nothing."""
    config = str(_setup(tmp_path))
    assert _invoke("autonomy", "omnissiah", "yolo", "-c", config)[0] != 0
    assert _invoke("autonomy", "nope", "act", "-c", config)[0] != 0
    assert not overrides_path(tmp_path / "data").exists()


def test_logs_filters_by_sme(tmp_path: Path) -> None:
    """`logs --sme` prints only the lines logged for that SME."""
    config = str(_setup(tmp_path, with_sme=False))
    log = tmp_path / "data" / "logs" / "omnissiah.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(f'{{"sme_id": "{CORE}", "message": "a"}}\n{{"sme_id": "x", "message": "b"}}\n')
    code, output = _invoke("logs", "--sme", CORE, "-c", config)
    assert code == 0
    assert '"a"' in output
    assert '"b"' not in output


def test_up_refuses_a_config_without_credentials(tmp_path: Path) -> None:
    """`up` checks the config first and exits non-zero when a credential is missing."""
    config = str(_setup(tmp_path, with_sme=False))
    environ = {
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        "CLAUDE_CODE_OAUTH_TOKEN": "",
        "STANDUPLESS_API_TOKEN": "",
    }
    result = CliRunner().invoke(app, ["up", "-c", config], env=environ)
    assert result.exit_code == 1
    assert "error:" in result.output


def test_attach_prints_the_resume_command(tmp_path: Path) -> None:
    """`attach` fails before the first turn, then prints how to resume the session."""
    config = str(_setup(tmp_path))
    assert _invoke("attach", CORE, "-c", config)[0] != 0
    store = SqliteRegistryStore(tmp_path / "data")
    asyncio.run(store.record_wake(CORE, NOW, SessionRef(CORE, "proj", "s-1")))
    store.close()
    code, output = _invoke("attach", CORE, "-c", config)
    assert code == 0
    assert "claude --resume s-1" in output
    assert "transcript:" in output


def test_status_explains_unlisted_pauses(tmp_path: Path) -> None:
    """Status marks an SME paused for being outside the manifest and says how to run it."""
    config = str(_setup(tmp_path))
    store = SqliteRegistryStore(tmp_path / "data")
    web = Sme(
        agent_id=AgentId("project-WEB"),
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "WEB"),
        name="Web",
        status=SmeStatus.PAUSED,
        autonomy=Autonomy.OBSERVE,
        model=Model.OPUS,
        paused_by=PauseOrigin.MANIFEST,
    )
    asyncio.run(store.apply([SmeChange(kind=ChangeKind.CREATED, after=web)]))
    store.close()
    code, output = _invoke("status", "-c", config)
    assert code == 0
    assert "paused (unlisted)" in output
    assert "omnissiah resume" in output


def test_kill_switch_on_status_off(tmp_path: Path) -> None:
    """`kill-switch on` engages it durably, `status` shows it, and `off` releases it."""
    config = str(_setup(tmp_path))
    assert _invoke("kill-switch", "status", "-c", config) == (0, "kill switch: off\n")
    code, output = _invoke("kill-switch", "on", "-m", "runaway SME", "-c", config)
    assert code == 0
    assert "KILL SWITCH ON" in output
    assert "runaway SME" in output
    code, output = _invoke("kill-switch", "on", "-c", config)
    assert code == 0
    assert "already on" in output
    assert "runaway SME" in output
    code, output = _invoke("status", "-c", config)
    assert code == 0
    assert output.startswith("KILL SWITCH ON")
    assert CORE in output
    store = SqliteRegistryStore(tmp_path / "data")
    state = asyncio.run(store.kill_switch())
    store.close()
    assert state is not None
    assert state.reason == "runaway SME"
    code, output = _invoke("kill-switch", "off", "-c", config)
    assert code == 0
    assert "Released" in output
    assert "already off" in _invoke("kill-switch", "off", "-c", config)[1]
    assert "KILL SWITCH" not in _invoke("status", "-c", config)[1]


def test_help_points_at_the_runbooks() -> None:
    """The kill switch and pause help name the oncall runbooks."""
    for command in ("kill-switch", "pause"):
        output = _invoke(command, "--help")[1]
        assert "Omnissiah oncall runbooks" in " ".join(output.replace("│", " ").split())


def test_scope_disable_and_enable_write_the_manifest_flag(tmp_path: Path) -> None:
    """`scope disable` writes `enabled: false`, `scopes` shows it, and `enable` reverses it."""
    config = str(_setup(tmp_path))
    manifest = tmp_path / "manifest.yaml"
    code, output = _invoke("scope", "disable", "omnissiah", "-c", config)
    assert code == 0
    assert output.startswith("Opted omnissiah out.")
    assert manifest.read_text() == MANIFEST.replace(
        "  - id: omnissiah\n", "  - id: omnissiah\n    enabled: false\n"
    )
    code, output = _invoke("scopes", "-c", config)
    assert code == 0
    assert output.splitlines()[0].split() == [
        "SCOPE",
        "ENABLED",
        "AUTONOMY",
        "SOURCE",
        "PAUSED",
        "SME",
    ]
    assert output.splitlines()[1].split()[:2] == ["omnissiah", "no"]
    code, output = _invoke("scope", "enable", "omnissiah", "-c", config)
    assert code == 0
    assert output.startswith("Opted omnissiah in.")
    assert _invoke("scopes", "-c", config)[1].splitlines()[1].split()[:2] == ["omnissiah", "yes"]


def test_scope_enable_on_an_opted_in_scope_changes_nothing(tmp_path: Path) -> None:
    """Opting in a scope that is already opted in leaves the manifest byte for byte."""
    config = str(_setup(tmp_path))
    code, output = _invoke("scope", "enable", "omnissiah", "-c", config)
    assert (code, output) == (0, "Nothing to change: omnissiah is already opted in.\n")
    assert (tmp_path / "manifest.yaml").read_text() == MANIFEST


def test_scope_disable_refuses_an_unknown_scope(tmp_path: Path) -> None:
    """An unknown scope exits non-zero, names the scope, and leaves the manifest alone."""
    config = str(_setup(tmp_path))
    code, output = _invoke("scope", "disable", "nope", "-c", config)
    assert code == 1
    assert "no scope 'nope' in the manifest" in output
    assert (tmp_path / "manifest.yaml").read_text() == MANIFEST


def test_scope_disable_refuses_a_flow_style_scope(tmp_path: Path) -> None:
    """A scope the editor cannot change safely exits non-zero and leaves the manifest alone."""
    config = str(_setup(tmp_path))
    flow = (
        "version: 1\n"
        "scopes:\n"
        "  - {id: omnissiah, tracker: {kind: project, id: OMNI},"
        " repos: [{repo: WebbPulse/Omnissiah, paths: ['**']}], checks: [pytest],"
        " autonomy: propose, model: claude-opus-5-5}\n"
    )
    (tmp_path / "manifest.yaml").write_text(flow)
    code, output = _invoke("scope", "disable", "omnissiah", "-c", config)
    assert code == 1
    assert "set it by hand" in output
    assert (tmp_path / "manifest.yaml").read_text() == flow
