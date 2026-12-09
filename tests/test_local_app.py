"""Tests for the wiring `omnissiah up` runs on."""

import json
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnissiah.adapters.linear import LinearClient
from omnissiah.core import Runtime, Tracker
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
    RuntimeConfig,
    Secret,
    Wake,
)
from omnissiah.core.registry import (
    ChangeKind,
    PauseOrigin,
    Sme,
    SmeChange,
    SmeStatus,
    TrackerProject,
)
from omnissiah.local import control
from omnissiah.local.app import (
    FollowUpRuntime,
    KeychainCredentials,
    LogAuditSink,
    PollerInputs,
    RuntimeInputs,
    SmeTools,
    UpError,
    UpInputs,
    assemble,
    build_pollers,
    log_path,
    open_tracker,
    overridden_manifest,
    registry_scopes,
    run_up,
    start_logging,
    stop_logging,
    tracker_scopes,
)
from omnissiah.local.autonomy import FileAutonomyOverrides, overrides_path
from omnissiah.local.config import LocalConfig, load_config
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.observability import Redactor
from tests.fakes import (
    InMemoryAuditSink,
    InMemoryLockQueue,
    InMemoryTracker,
    ManualClock,
    ScriptedRuntime,
    StaticCredentialProvider,
)

pytestmark = pytest.mark.anyio

CORE = AgentId("project-OMNI")
NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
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


class DictKeychain:
    """An in-memory keychain."""

    def __init__(self, entries: dict[tuple[str, str], str]) -> None:
        """Create the keychain.

        Args:
            entries: Stored values keyed by service and account.
        """
        self.entries = entries

    def get_password(self, service: str, username: str) -> str | None:
        """Look up a stored value.

        Args:
            service: The service name.
            username: The account name.

        Returns:
            The stored value, or None.
        """
        return self.entries.get((service, username))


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


async def _call(tools: SmeTools, name: str, **arguments: object) -> str:
    """Build a turn's toolset and call one tool the way the SDK does.

    Args:
        tools: The toolset factory.
        name: The tool's name.
        **arguments: The model's arguments.

    Returns:
        The result's text.
    """
    toolset = await tools(CORE)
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


def test_keychain_credentials_prefer_the_keychain() -> None:
    """The keychain entry wins over the variable, which is the fallback."""
    environ = {"TOKEN": "from-env"}
    keychain = DictKeychain({("omnissiah", "acct"): "from-keychain"})
    found = KeychainCredentials(
        AuthMode.SUBSCRIPTION, keychain, "omnissiah", "acct", "TOKEN", environ
    ).lookup()
    assert found is not None
    assert found.reveal() == "from-keychain"
    fallback = KeychainCredentials(
        AuthMode.SUBSCRIPTION, DictKeychain({}), "omnissiah", "acct", "TOKEN", environ
    ).lookup()
    assert fallback is not None
    assert fallback.reveal() == "from-env"
    assert (
        KeychainCredentials(AuthMode.API_KEY, keychain, "omnissiah", None, "MISSING", {}).lookup()
        is None
    )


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
        AuthMode.SUBSCRIPTION, DictKeychain({}), "omnissiah", None, "TOKEN", environ
    )


async def test_assemble_wires_tools_runtime_and_pollers(tmp_path: Path) -> None:
    """`assemble` syncs the registry and hands the runtime the verifier-backed tools."""
    config = _config(tmp_path)
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    captured: list[RuntimeInputs] = []

    async def opener(
        _config: LocalConfig, _token: KeychainCredentials, _stack: AsyncExitStack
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
        manifest=parse_manifest(MANIFEST),
        claude=_credentials(),
        tracker_token=_credentials(),
        redactor=Redactor(["t"]),
        runtime_factory=factory,
        tracker_opener=opener,
    )
    async with AsyncExitStack() as stack:
        supervisor = await assemble(inputs, stack)
        (runtime_inputs,) = captured
        profile = await runtime_inputs.profiles(CORE)
        assert profile.model == "claude-opus-5-5"
        assert runtime_inputs.workdir(CORE) == config.data_dir / "work" / CORE
        assert await _call(runtime_inputs.tools, "wake_me_in", duration="1h", reason="r")
        assert supervisor.paused_until is None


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


async def test_run_up_refuses_without_a_claude_credential(tmp_path: Path) -> None:
    """`run_up` fails before opening anything when no Claude credential is found."""
    config = _config(tmp_path)
    with pytest.raises(UpError, match="no Claude credential"):
        await run_up(config, {}, DictKeychain({}), echo=None)
    assert not config.data_dir.exists()
