"""Tests for the `omnissiah mcp` server, driven in-process through an MCP client."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, get_args

import pytest
from mcp import Client
from mcp.types import TextContent
from typer.testing import CliRunner

from omnissiah.cli import app
from omnissiah.cli import mcp as cli_mcp
from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import AgentId, SessionRef
from omnissiah.core.registry import ChangeKind, Sme, SmeChange, SmeStatus
from omnissiah.local.app import UpError
from omnissiah.local.autonomy import FileAutonomyOverrides, overrides_path
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.plan import RepoPlan, ScopePlan, UpPlan
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.reload import ReloadState, write_reload_state
from omnissiah.mcp import LocalBackend, build_server
from omnissiah.mcp.backend import MANIFEST_LEVEL, AutonomyLevel
from tests.fakes import InMemoryKeychain

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from mcp.types import CallToolResult

    from omnissiah.local.config import Keychain, LocalConfig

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
READY_ENV = {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-sentinel", "STANDUPLESS_API_TOKEN": "tok-sentinel"}
TOOLS = {
    "status",
    "wake",
    "ask",
    "pause",
    "resume",
    "autonomy",
    "scope_enabled",
    "logs",
    "attach",
    "config_check",
    "plan",
}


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


async def _offline_plan(
    config: LocalConfig, environ: Mapping[str, str], keychain: Keychain
) -> UpPlan:
    """Return a fixed plan without touching the network.

    Args:
        config: The config, unused.
        environ: The environment, unused.
        keychain: The keychain, unused.

    Returns:
        One attached scope, one unreachable repository and two unlisted scopes.
    """
    del config, environ, keychain
    scope = ScopePlan(
        scope_id="omnissiah",
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
        autonomy=Autonomy.PROPOSE,
        agent_id=CORE,
        name="Omnissiah",
    )
    repo = RepoPlan("WebbPulse/Omnissiah", "the GitHub App is not installed on it")
    return UpPlan(scopes=(scope,), unlisted=2, repos=(repo,))


async def _unreachable_plan(
    config: LocalConfig, environ: Mapping[str, str], keychain: Keychain
) -> UpPlan:
    """Fail as an unreachable tracker does.

    Args:
        config: The config, unused.
        environ: The environment, unused.
        keychain: The keychain, unused.

    Raises:
        UpError: Always.
    """
    del config, environ, keychain
    msg = "cannot read the tracker: offline"
    raise UpError(msg)


def _backend(
    config: Path, environ: Mapping[str, str] | None = None, *, planner: bool = True
) -> LocalBackend:
    """Build a local backend with an empty keychain and an offline planner.

    Args:
        config: The config file.
        environ: The environment; empty by default.
        planner: Whether the plan succeeds; False makes the tracker unreachable.

    Returns:
        The backend.
    """
    return LocalBackend(
        config,
        {} if environ is None else environ,
        InMemoryKeychain(),
        _offline_plan if planner else _unreachable_plan,
    )


def _call(
    backend: LocalBackend, name: str, arguments: dict[str, Any] | None = None
) -> CallToolResult:
    """Call one tool through an in-process MCP client.

    Args:
        backend: The backend the server runs over.
        name: The tool.
        arguments: Its arguments.

    Returns:
        The tool result.
    """

    async def go() -> CallToolResult:
        async with Client(build_server(backend)) as client:
            return await client.call_tool(name, arguments or {})

    return asyncio.run(go())


def _ok(backend: LocalBackend, name: str, arguments: dict[str, Any] | None = None) -> Any:  # noqa: ANN401
    """Call a tool that must succeed and return its structured result.

    Args:
        backend: The backend the server runs over.
        name: The tool.
        arguments: Its arguments.

    Returns:
        The structured content.
    """
    result = _call(backend, name, arguments)
    assert not result.is_error, _text(result)
    return result.structured_content


def _text(result: CallToolResult) -> str:
    """Join a result's text content.

    Args:
        result: The tool result.

    Returns:
        The text.
    """
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def _error(backend: LocalBackend, name: str, arguments: dict[str, Any] | None = None) -> str:
    """Call a tool that must fail and return its error text.

    Args:
        backend: The backend the server runs over.
        name: The tool.
        arguments: Its arguments.

    Returns:
        The error message.
    """
    result = _call(backend, name, arguments)
    assert result.is_error
    return _text(result)


def test_lists_every_operator_tool(tmp_path: Path) -> None:
    """The server offers each CLI operation as a tool."""
    server = build_server(_backend(_setup(tmp_path)))

    async def go() -> set[str]:
        async with Client(server) as client:
            return {tool.name for tool in (await client.list_tools()).tools}

    assert asyncio.run(go()) == TOOLS


def test_status_lists_smes_and_the_kill_switch(tmp_path: Path) -> None:
    """`status` returns every SME and the kill switch's state."""
    backend = _backend(_setup(tmp_path))
    report = _ok(backend, "status")
    assert report["kill_switch"] == "kill switch: off"
    assert [sme["agent_id"] for sme in report["smes"]] == [CORE]
    assert report["smes"][0]["status"] == "dormant"
    assert report["smes"][0]["autonomy"] == "propose"


def test_status_with_no_smes_is_empty(tmp_path: Path) -> None:
    """An empty registry reports no SMEs."""
    assert _ok(_backend(_setup(tmp_path, with_sme=False)), "status")["smes"] == []


def test_status_has_no_reload_state_while_up_is_not_running(tmp_path: Path) -> None:
    """Without a running `up`, `status` reports no reload state."""
    assert _ok(_backend(_setup(tmp_path)), "status")["reload"] is None


def test_status_reports_a_refused_edit_and_its_reason(tmp_path: Path) -> None:
    """After `up` refuses an edit, `status` returns the reason and when it happened."""
    path = _setup(tmp_path)
    failed_at = datetime(2026, 12, 8, 12, 5, tzinfo=UTC)
    write_reload_state(
        tmp_path / "data",
        ReloadState(
            applied_at=NOW, error="data_dir changed: restart to apply", failed_at=failed_at
        ),
    )
    reload = _ok(_backend(path), "status")["reload"]
    assert reload["error"] == "data_dir changed: restart to apply"
    assert datetime.fromisoformat(reload["failed_at"]) == failed_at
    assert datetime.fromisoformat(reload["applied_at"]) == NOW
    assert reload["pending"] is False


def test_status_reports_a_pending_rebuild(tmp_path: Path) -> None:
    """While a rebuild waits for running turns, `status` says so."""
    path = _setup(tmp_path)
    write_reload_state(tmp_path / "data", ReloadState(applied_at=NOW, pending=True))
    reload = _ok(_backend(path), "status")["reload"]
    assert reload["pending"] is True
    assert reload["error"] is None


def test_ask_refuses_while_up_is_not_running(tmp_path: Path) -> None:
    """`ask` refuses up front when no `omnissiah up` could take the turn."""
    message = _error(_backend(_setup(tmp_path)), "ask", {"sme": CORE, "message": "hello"})
    assert "`omnissiah up` is not running" in message


def test_ask_refuses_an_unknown_sme(tmp_path: Path) -> None:
    """`ask` names an SME the registry does not hold."""
    config = _setup(tmp_path)
    write_reload_state(tmp_path / "data", ReloadState(applied_at=NOW))
    message = _error(_backend(config), "ask", {"sme": "nobody", "message": "hello"})
    assert "nobody" in message


def test_wake_queues_the_note(tmp_path: Path) -> None:
    """`wake` queues a wake whose event carries the operator's message."""
    backend = _backend(_setup(tmp_path))
    report = _ok(backend, "wake", {"sme": CORE, "note": "look at OMNI-44"})
    assert report["agent_id"] == CORE
    assert report["note"] == "look at OMNI-44"
    queue = SqliteLockQueue(tmp_path / "data")
    try:
        entries = asyncio.run(queue.snapshot())
    finally:
        queue.close()
    assert [(entry.agent_id, entry.pending_events) for entry in entries] == [(CORE, 1)]
    assert _ok(backend, "status")["smes"][0]["pending_events"] == 1


def test_wake_unknown_sme_is_a_tool_error(tmp_path: Path) -> None:
    """Waking an SME the registry lacks fails as a tool error naming it."""
    assert "project-NOPE" in _error(_backend(_setup(tmp_path)), "wake", {"sme": "project-NOPE"})


def test_pause_and_resume(tmp_path: Path) -> None:
    """`pause all` pauses the SME, a second pause changes nothing, and `resume` lifts it."""
    backend = _backend(_setup(tmp_path))
    assert _ok(backend, "pause", {"target": "all"}) == {"paused": True, "changed": [CORE]}
    assert _ok(backend, "pause", {"target": CORE})["changed"] == []
    assert _ok(backend, "status")["smes"][0]["status"] == "paused"
    assert _ok(backend, "resume", {"target": CORE}) == {"paused": False, "changed": [CORE]}
    assert _ok(backend, "status")["smes"][0]["status"] == "dormant"


def test_pause_unknown_sme_is_a_tool_error(tmp_path: Path) -> None:
    """Pausing an SME the registry lacks fails as a tool error."""
    assert "project-NOPE" in _error(_backend(_setup(tmp_path)), "pause", {"target": "project-NOPE"})


def test_autonomy_override_and_clear(tmp_path: Path) -> None:
    """`autonomy` writes the override, and `manifest` clears it back to the manifest level."""
    backend = _backend(_setup(tmp_path))
    overrides = FileAutonomyOverrides(overrides_path(tmp_path / "data"))
    report = _ok(backend, "autonomy", {"scope": "omnissiah", "level": "shadow"})
    assert report == {"scope_id": "omnissiah", "autonomy": "shadow", "overridden": True}
    assert asyncio.run(overrides.levels()) == {"omnissiah": Autonomy.SHADOW}
    assert _ok(backend, "status")["smes"][0]["overridden"] is True
    report = _ok(backend, "autonomy", {"scope": "omnissiah", "level": MANIFEST_LEVEL})
    assert report == {"scope_id": "omnissiah", "autonomy": "propose", "overridden": False}
    assert asyncio.run(overrides.levels()) == {}


def test_autonomy_refuses_unknown_scope_and_level(tmp_path: Path) -> None:
    """An unknown scope or level fails and writes nothing."""
    backend = _backend(_setup(tmp_path))
    assert "nope" in _error(backend, "autonomy", {"scope": "nope", "level": "act"})
    _error(backend, "autonomy", {"scope": "omnissiah", "level": "yolo"})
    assert not overrides_path(tmp_path / "data").exists()


def test_autonomy_levels_match_the_enum() -> None:
    """The tool's level choices are every autonomy level plus `manifest`."""
    assert set(get_args(AutonomyLevel)) == {level.value for level in Autonomy} | {MANIFEST_LEVEL}


def test_scope_enabled_opts_a_scope_out_and_back_in(tmp_path: Path) -> None:
    """`scope_enabled` writes the manifest flag as `omnissiah scope disable` and `enable` do."""
    backend = _backend(_setup(tmp_path))
    manifest = tmp_path / "manifest.yaml"
    report = _ok(backend, "scope_enabled", {"scope": "omnissiah", "enabled": False})
    assert report == {"scope_id": "omnissiah", "enabled": False, "changed": True}
    assert manifest.read_text() == MANIFEST.replace(
        "  - id: omnissiah\n", "  - id: omnissiah\n    enabled: false\n"
    )
    report = _ok(backend, "scope_enabled", {"scope": "omnissiah", "enabled": False})
    assert report == {"scope_id": "omnissiah", "enabled": False, "changed": False}
    report = _ok(backend, "scope_enabled", {"scope": "omnissiah", "enabled": True})
    assert report == {"scope_id": "omnissiah", "enabled": True, "changed": True}
    assert "enabled: true" in manifest.read_text()


def test_scope_enabled_refuses_an_unknown_scope(tmp_path: Path) -> None:
    """An unknown scope is a tool error naming it, and the manifest is unchanged."""
    backend = _backend(_setup(tmp_path))
    assert "nope" in _error(backend, "scope_enabled", {"scope": "nope", "enabled": False})
    assert (tmp_path / "manifest.yaml").read_text() == MANIFEST


def test_logs_filters_by_sme_and_count(tmp_path: Path) -> None:
    """`logs` returns the last lines, only the named SME's when asked."""
    backend = _backend(_setup(tmp_path, with_sme=False))
    log = tmp_path / "data" / "logs" / "omnissiah.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(
        f'{{"sme_id": "{CORE}", "message": "a"}}\n'
        '{"sme_id": "x", "message": "b"}\n'
        f'{{"sme_id": "{CORE}", "message": "c"}}\n'
    )
    lines = _ok(backend, "logs", {"sme": CORE})["lines"]
    assert [json.loads(line)["message"] for line in lines] == ["a", "c"]
    assert len(_ok(backend, "logs", {"lines": 1})["lines"]) == 1
    _error(backend, "logs", {"lines": 0})


def test_attach_before_and_after_the_first_turn(tmp_path: Path) -> None:
    """`attach` fails before the SME has a session, then returns the resume command."""
    backend = _backend(_setup(tmp_path))
    assert "no session" in _error(backend, "attach", {"sme": CORE})
    store = SqliteRegistryStore(tmp_path / "data")
    asyncio.run(store.record_wake(CORE, NOW, SessionRef(CORE, "proj", "s-1")))
    store.close()
    report = _ok(backend, "attach", {"sme": CORE})
    assert report["session_id"] == "s-1"
    assert report["command"].endswith("claude --resume s-1")
    assert "project-NOPE" in _error(backend, "attach", {"sme": "project-NOPE"})


def test_config_check_reports_missing_credentials(tmp_path: Path) -> None:
    """Without credentials the check fails, naming what is missing."""
    report = _ok(_backend(_setup(tmp_path)), "config_check")
    assert report["ok"] is False
    assert report["problems"]
    assert report["tracker"] == "standupless"


def test_config_check_passes_and_reveals_no_secret(tmp_path: Path) -> None:
    """With credentials the check passes, and no token appears in the result."""
    result = _call(_backend(_setup(tmp_path), READY_ENV), "config_check")
    assert result.structured_content is not None
    assert result.structured_content["ok"] is True
    for secret in READY_ENV.values():
        assert secret not in _text(result)


def test_config_check_reports_an_unloadable_config(tmp_path: Path) -> None:
    """A config that does not parse is a failed check, not a tool error."""
    path = tmp_path / "config.toml"
    path.write_text("manifest = [")
    report = _ok(_backend(path), "config_check")
    assert report["ok"] is False
    assert report["source"] is None


def test_plan_summarises_scopes_and_repos(tmp_path: Path) -> None:
    """`plan` returns each scope's SME, each repository's reach and the problems."""
    report = _ok(_backend(_setup(tmp_path), READY_ENV), "plan")
    assert report["scopes"][0]["agent_id"] == CORE
    assert report["scopes"][0]["tracker"] == "project OMNI"
    assert report["scopes"][0]["enabled"] is True
    assert report["repos"][0]["problem"]
    assert report["unlisted"] == 2
    assert report["problems"] == ["repo WebbPulse/Omnissiah: the GitHub App is not installed on it"]


def test_plan_refuses_an_unready_config(tmp_path: Path) -> None:
    """`plan` checks the config first and does not rehearse without credentials."""
    assert "CLAUDE_CODE_OAUTH_TOKEN" in _error(_backend(_setup(tmp_path)), "plan")


def test_plan_reports_an_unreachable_tracker(tmp_path: Path) -> None:
    """A tracker that cannot be read is a tool error."""
    backend = _backend(_setup(tmp_path), READY_ENV, planner=False)
    assert "cannot read the tracker" in _error(backend, "plan")


def test_tools_fail_cleanly_on_an_invalid_config(tmp_path: Path) -> None:
    """A config that does not load is a tool error, not a crash."""
    path = tmp_path / "config.toml"
    path.write_text("manifest = [")
    _error(_backend(path), "status")


def test_status_fails_cleanly_on_an_invalid_manifest(tmp_path: Path) -> None:
    """A manifest that does not load is a tool error."""
    path = _setup(tmp_path)
    (tmp_path / "manifest.yaml").write_text("version: 1\nscopes: nope\n")
    _error(_backend(path), "status")


def test_cli_registers_the_mcp_command() -> None:
    """`omnissiah mcp --help` describes the server."""
    result = CliRunner().invoke(app, ["mcp", "--help"])
    assert result.exit_code == 0
    assert "MCP server" in result.output


def test_cli_serves_the_local_backend_over_stdio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`omnissiah mcp -c` runs the server over stdio for that config."""
    runs: list[tuple[Path | None, str]] = []

    class RecordingServer:
        """Stands in for the MCP server and records how it is run."""

        def __init__(self, backend: LocalBackend) -> None:
            """Keep the backend.

            Args:
                backend: The backend the server was built over.
            """
            self.backend = backend

        def run(self, transport: str) -> None:
            """Record the run.

            Args:
                transport: The transport asked for.
            """
            runs.append((self.backend.config, transport))

    monkeypatch.setattr(cli_mcp, "build_server", RecordingServer)
    config = _setup(tmp_path)
    result = CliRunner().invoke(app, ["mcp", "-c", str(config)])
    assert result.exit_code == 0, result.output
    assert runs == [(config, "stdio")]
