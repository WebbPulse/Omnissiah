"""Tests for the cloud control backend, driven through the MCP server and the CLI."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from mcp import Client
from mcp.types import TextContent
from typer.testing import CliRunner

from omnissiah.cli import mcp as cli_mcp
from omnissiah.cli.app import app
from omnissiah.cloud.registry_store import DynamoRegistry
from omnissiah.cloud.router.aws import S3RoutingTables, queue_name
from omnissiah.cloud.router.registry_sync import RegistrySyncer
from omnissiah.core.manifest import (
    Autonomy,
    Model,
    TrackerScope,
    TrackerScopeKind,
    load_manifest,
)
from omnissiah.core.models import Actor, ActorKind, AgentId
from omnissiah.core.registry import (
    ADHOC_AGENT_ID,
    ChangeKind,
    Sme,
    SmeChange,
    SmeStatus,
    TrackerProject,
)
from omnissiah.mcp import build_server
from omnissiah.mcp.cloud import (
    ASK_UNAVAILABLE,
    ATTACH_UNAVAILABLE,
    PLAN_UNAVAILABLE,
    SCOPE_ENABLED_UNAVAILABLE,
    CloudBackend,
    CloudClients,
    CloudConfig,
    aws_clients,
    load_cloud_config,
)
from tests.dynamodb_fakes import FakeDynamoDB
from tests.fakes import InMemoryTracker
from tests.ingress.support import AwsError
from tests.router.support import FakeQueues, FakeS3

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping, Sequence
    from pathlib import Path

    from mcp.types import CallToolResult

    from omnissiah.cloud.router.routing import RoutingTable
    from omnissiah.core.interfaces import Tracker
    from omnissiah.mcp import ControlBackend

pytestmark = pytest.mark.component

ORG = "org-1"
TABLE = "omnissiah-registry"
PREFIX = "omnissiah"
WAKE_QUEUE = "https://sqs/omnissiah-wakes"
ROUTER_LOGS = "/aws/lambda/omnissiah-router"
TURN_LOGS = "/ecs/omnissiah-turn"
CORE = AgentId("project-OMNI")
OLD = AgentId("project-OLD")
NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)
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
DEPLOYMENT = f"""\
org_id = "{ORG}"
region = "us-east-1"
manifest = "manifest.yaml"
registry_table = "{TABLE}"
agent_queue_prefix = "{PREFIX}"
agent_dead_letter_arn = "arn:aws:sqs:us-east-1:123456789012:omnissiah-agent-dlq.fifo"
wake_queue_url = "{WAKE_QUEUE}"
log_groups = ["{ROUTER_LOGS}", "{TURN_LOGS}"]
log_window_hours = 3
"""
SME = Sme(
    agent_id=CORE,
    tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
    name="Omnissiah",
    status=SmeStatus.DORMANT,
    autonomy=Autonomy.PROPOSE,
    model=Model.OPUS,
    scope_ids=("omnissiah",),
)


@dataclass
class DepthQueues(FakeQueues):
    """Fake SQS queues that also report their depth.

    Attributes:
        depths: Each queue's visible message count, by URL.
        attributes_error: An error every attribute read raises, if set.
        blank: Whether attribute reads answer without a depth.
    """

    depths: dict[str, int] = field(default_factory=dict[str, int])
    attributes_error: Exception | None = None
    blank: bool = False

    def get_queue_attributes(
        self,
        *,
        QueueUrl: str,  # noqa: N803
        AttributeNames: Sequence[str],  # noqa: N803
    ) -> Mapping[str, object]:
        """Report a queue's depth.

        Args:
            QueueUrl: The queue.
            AttributeNames: The attributes asked for.

        Returns:
            The response.

        Raises:
            Exception: The configured error, if set.
        """
        if self.attributes_error is not None:
            raise self.attributes_error
        if self.blank:
            return {}
        assert AttributeNames == ["ApproximateNumberOfMessages"]
        return {"Attributes": {"ApproximateNumberOfMessages": str(self.depths.get(QueueUrl, 0))}}


@dataclass
class FakeLogs:
    """Fake CloudWatch Logs, paging one event at a time.

    Attributes:
        events: Each group's events as epoch-millisecond timestamps and messages.
        calls: Each request made.
        error: An error every read raises, if set.
    """

    events: dict[str, list[tuple[int, str]]] = field(
        default_factory=dict[str, "list[tuple[int, str]]"]
    )
    calls: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    error: Exception | None = None

    def filter_log_events(self, **kwargs: object) -> Mapping[str, object]:
        """Return the next matching event of one group.

        Args:
            **kwargs: The request.

        Returns:
            One event, with a token while more follow.

        Raises:
            Exception: The configured error, if set.
        """
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        group, start, end = kwargs["logGroupName"], kwargs["startTime"], kwargs["endTime"]
        assert isinstance(group, str)
        assert isinstance(start, int)
        assert isinstance(end, int)
        found = [
            {"timestamp": stamp, "message": message}
            for stamp, message in self.events.get(group, [])
            if start <= stamp <= end
        ]
        token = kwargs.get("nextToken")
        index = 0 if token is None else int(str(token))
        page: dict[str, object] = {"events": found[index : index + 1]}
        if index + 1 < len(found):
            page["nextToken"] = str(index + 1)
        return page


@dataclass
class World:
    """The fake AWS a cloud backend talks to.

    Attributes:
        dynamodb: The registry table.
        queues: Every SQS queue.
        logs: CloudWatch Logs.
        built: How many times clients were built.
    """

    dynamodb: FakeDynamoDB = field(default_factory=FakeDynamoDB)
    queues: DepthQueues = field(default_factory=DepthQueues)
    logs: FakeLogs = field(default_factory=FakeLogs)
    built: int = 0

    def clients(self, config: CloudConfig) -> CloudClients:
        """Hand the backend the fakes.

        Args:
            config: The deployment.

        Returns:
            The fake clients.
        """
        assert config.org_id == ORG
        self.built += 1
        return CloudClients(
            dynamodb=self.dynamodb,
            agent_sqs=self.queues,
            wake_sqs=self.queues,
            depth_sqs=self.queues,
            logs=self.logs,
        )

    def registry(self) -> DynamoRegistry:
        """Open the org's registry.

        Returns:
            The registry.
        """
        return DynamoRegistry(self.dynamodb, TABLE, org_id=ORG)


def _deploy(tmp_path: Path, world: World, smes: Sequence[Sme] = (SME,)) -> CloudBackend:
    """Write a deployment and manifest, register SMEs, and open a backend.

    Args:
        tmp_path: The directory to write into.
        world: The fake AWS.
        smes: The SMEs to register.

    Returns:
        The backend.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "cloud.toml"
    path.write_text(DEPLOYMENT)
    changes = [SmeChange(kind=ChangeKind.CREATED, after=sme) for sme in smes]
    asyncio.run(world.registry().apply(changes))
    return CloudBackend(path, clients=world.clients, clock=lambda: NOW)


def _call(
    backend: ControlBackend, name: str, arguments: dict[str, Any] | None = None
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


def _text(result: CallToolResult) -> str:
    """Join a result's text content.

    Args:
        result: The tool result.

    Returns:
        The text.
    """
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def _ok(backend: ControlBackend, name: str, arguments: dict[str, Any] | None = None) -> Any:  # noqa: ANN401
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


def _error(backend: ControlBackend, name: str, arguments: dict[str, Any] | None = None) -> str:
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


def _url(agent_id: AgentId) -> str:
    """Name an agent queue's fake URL.

    Args:
        agent_id: The agent.

    Returns:
        The URL the fake queues answer with.
    """
    return f"https://sqs/{queue_name(PREFIX, ORG, agent_id)}"


def _millis(moment: datetime) -> int:
    """Turn a time into epoch milliseconds.

    Args:
        moment: The time.

    Returns:
        The milliseconds.
    """
    return int(moment.timestamp() * 1000)


def test_load_resolves_the_manifest_against_the_file(tmp_path: Path) -> None:
    """The manifest path is read relative to the deployment file."""
    path = tmp_path / "cloud.toml"
    path.write_text(DEPLOYMENT)
    config = load_cloud_config(path)
    assert config.manifest == tmp_path / "manifest.yaml"
    assert config.profile is None
    assert config.log_window_hours == 3


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (None, "cannot read cloud deployment file"),
        ("org_id = ", "is not valid TOML"),
        (DEPLOYMENT.replace('org_id = "org-1"\n', ""), "org_id: Field required"),
        (DEPLOYMENT + 'surprise = "x"\n', "surprise: Extra inputs are not permitted"),
        (DEPLOYMENT.replace(f'["{ROUTER_LOGS}", "{TURN_LOGS}"]', "[]"), "log_groups"),
    ],
)
def test_invalid_deployment_files_are_tool_errors(
    tmp_path: Path, content: str | None, expected: str
) -> None:
    """A missing, malformed or invalid deployment file fails every tool with why."""
    path = tmp_path / "cloud.toml"
    if content is not None:
        path.write_text(content)
    world = World()
    backend = CloudBackend(path, clients=world.clients, clock=lambda: NOW)
    assert expected in _error(backend, "status")
    report = _ok(backend, "config_check")
    assert report["ok"] is False
    assert expected in report["problems"][0]
    assert world.built == 0


def test_status_reports_registry_depths_and_overrides(tmp_path: Path) -> None:
    """Status reads SMEs, effective autonomy, queue depth and the kill switch."""
    world = World()
    retired = replace(SME, agent_id=OLD, name="Old", status=SmeStatus.RETIRED)
    backend = _deploy(tmp_path, world, (SME, retired))
    world.queues.queues[queue_name(PREFIX, ORG, CORE)] = ({}, {})
    world.queues.depths[_url(CORE)] = 4
    asyncio.run(world.registry().set_level("omnissiah", Autonomy.SHADOW))
    report = _ok(backend, "status")
    assert report["kill_switch"] == "kill switch: off"
    old, core = report["smes"]
    assert core["agent_id"] == CORE
    assert core["pending_events"] == 4
    assert core["autonomy"] == "shadow"
    assert core["overridden"] is True
    assert core["lease_holder"] is None
    assert old["status"] == "retired"
    assert old["pending_events"] == 0
    assert world.queues.lookups == 1


def test_status_lists_the_smes_a_registry_sync_stored(tmp_path: Path) -> None:
    """After the router's scheduled sync, status lists every SME of the deployment."""
    world = World()
    backend = _deploy(tmp_path, world, ())
    tracker = InMemoryTracker(Actor("app-1", "omnissiah", ActorKind.APP))
    tracker.add_project(TrackerProject("OMNI", "Omnissiah"))

    @asynccontextmanager
    async def open_tracker(table: RoutingTable | None) -> AsyncGenerator[Tracker]:
        """Hand out the deployment's tracker.

        Args:
            table: The org's routing table, unused.

        Yields:
            The tracker.
        """
        del table
        yield tracker

    syncer = RegistrySyncer(
        tables=S3RoutingTables(client=FakeS3(), bucket="config", clock=lambda: NOW),
        manifests=lambda _: load_manifest(tmp_path / "manifest.yaml"),
        registries=lambda org_id: DynamoRegistry(world.dynamodb, TABLE, org_id=org_id),
        trackers=open_tracker,
    )
    assert _ok(backend, "status")["smes"] == []

    asyncio.run(syncer.sync([ORG]))

    smes = {sme["agent_id"]: sme for sme in _ok(backend, "status")["smes"]}
    assert set(smes) == {CORE, ADHOC_AGENT_ID}
    assert smes[CORE]["status"] == "dormant"
    assert smes[CORE]["autonomy"] == "propose"


def test_status_shows_an_engaged_kill_switch_and_a_missing_queue(tmp_path: Path) -> None:
    """An agent without a queue has nothing pending; an engaged switch is reported."""
    world = World()
    backend = _deploy(tmp_path, world)
    asyncio.run(world.registry().engage_kill_switch("incident", NOW))
    report = _ok(backend, "status")
    assert report["kill_switch"].startswith("KILL SWITCH ON")
    assert report["smes"][0]["pending_events"] == 0
    assert report["smes"][0]["autonomy"] == "propose"
    assert report["smes"][0]["overridden"] is False


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ("lookup", "finding queue"),
        ("attributes", "reading queue"),
        ("blank", "reported no depth"),
    ],
)
def test_queue_depth_failures_are_tool_errors(tmp_path: Path, setup: str, expected: str) -> None:
    """A failed or empty depth read fails status, naming only the error type."""
    world = World()
    backend = _deploy(tmp_path, world)
    world.queues.queues[queue_name(PREFIX, ORG, CORE)] = ({}, {})
    if setup == "lookup":
        world.queues.fail = AwsError("AccessDenied")
    elif setup == "attributes":
        world.queues.attributes_error = AwsError("AccessDenied")
    else:
        world.queues.blank = True
    message = _error(backend, "status")
    assert expected in message
    assert "boom" not in message


def test_a_queue_without_a_url_is_a_tool_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lookup that answers without a URL fails status."""
    world = World()
    backend = _deploy(tmp_path, world)

    def no_url(*, QueueName: str) -> Mapping[str, object]:  # noqa: N803
        """Answer without a URL.

        Args:
            QueueName: The name.

        Returns:
            An empty response.
        """
        del QueueName
        return {}

    monkeypatch.setattr(world.queues, "get_queue_url", no_url)
    assert "has no URL" in _error(backend, "status")


def test_status_with_an_invalid_manifest_is_a_tool_error(tmp_path: Path) -> None:
    """Status needs a valid manifest to work out effective autonomy."""
    world = World()
    backend = _deploy(tmp_path, world)
    (tmp_path / "manifest.yaml").write_text("version: 1\nscopes: nope\n")
    _error(backend, "status")


def test_wake_queues_the_event_and_a_due_wake(tmp_path: Path) -> None:
    """A wake sends a manual event to the agent's queue and a due wake to the router."""
    world = World()
    backend = _deploy(tmp_path, world)
    report = _ok(backend, "wake", {"sme": CORE, "note": "look at OMNI-206"})
    assert report["agent_id"] == CORE
    assert datetime.fromisoformat(report["queued_at"]) == NOW
    assert queue_name(PREFIX, ORG, CORE) in world.queues.queues
    [(url, body, group, _)] = world.queues.sent
    assert url == _url(CORE)
    assert group
    assert "look at OMNI-206" in body
    [(wake_url, due, delay)] = world.queues.delayed
    assert wake_url == WAKE_QUEUE
    assert delay == 0
    assert json.loads(due)["due"]["agent_id"] == CORE


def test_wake_refuses_unknown_and_retired_smes(tmp_path: Path) -> None:
    """Only a registered, live SME can be woken."""
    world = World()
    retired = replace(SME, agent_id=OLD, name="Old", status=SmeStatus.RETIRED)
    backend = _deploy(tmp_path, world, (SME, retired))
    assert "project-NOPE" in _error(backend, "wake", {"sme": "project-NOPE"})
    assert "retired" in _error(backend, "wake", {"sme": OLD})
    assert world.queues.sent == []


def test_a_failed_send_is_a_tool_error(tmp_path: Path) -> None:
    """A queue failure surfaces as an error naming only its type."""
    world = World()
    backend = _deploy(tmp_path, world)
    world.queues.fail = AwsError("AccessDenied")
    message = _error(backend, "wake", {"sme": CORE})
    assert "AwsError" in message
    assert "boom" not in message


def test_pause_and_resume_change_the_registry(tmp_path: Path) -> None:
    """Pause and resume move SMEs in the cloud registry."""
    world = World()
    other = replace(SME, agent_id=AgentId("project-STUP"), name="Standupless")
    backend = _deploy(tmp_path, world, (SME, other))
    assert _ok(backend, "pause", {"target": CORE})["changed"] == [CORE]
    assert asyncio.run(world.registry().get(CORE)).status is SmeStatus.PAUSED
    assert _ok(backend, "pause", {"target": "all"})["changed"] == ["project-STUP"]
    report = _ok(backend, "resume", {"target": "all"})
    assert report == {"paused": False, "changed": [CORE, "project-STUP"]}
    assert asyncio.run(world.registry().get(CORE)).status is SmeStatus.DORMANT


def test_pause_refuses_unknown_and_retired_smes(tmp_path: Path) -> None:
    """Pausing names a registered, live SME."""
    world = World()
    retired = replace(SME, agent_id=OLD, name="Old", status=SmeStatus.RETIRED)
    backend = _deploy(tmp_path, world, (SME, retired))
    assert "project-NOPE" in _error(backend, "pause", {"target": "project-NOPE"})
    _error(backend, "pause", {"target": OLD})


def test_autonomy_overrides_and_clears(tmp_path: Path) -> None:
    """Autonomy writes an override to the registry and `manifest` clears it."""
    world = World()
    backend = _deploy(tmp_path, world)
    report = _ok(backend, "autonomy", {"scope": "omnissiah", "level": "observe"})
    assert report == {"scope_id": "omnissiah", "autonomy": "observe", "overridden": True}
    assert asyncio.run(world.registry().levels()) == {"omnissiah": Autonomy.OBSERVE}
    report = _ok(backend, "autonomy", {"scope": "omnissiah", "level": "manifest"})
    assert report == {"scope_id": "omnissiah", "autonomy": "propose", "overridden": False}
    assert asyncio.run(world.registry().levels()) == {}


def test_autonomy_refuses_an_unknown_scope(tmp_path: Path) -> None:
    """A scope the manifest lacks is refused."""
    backend = _deploy(tmp_path, World())
    assert "nope" in _error(backend, "autonomy", {"scope": "nope", "level": "act"})


def test_logs_tail_structured_lines_across_groups_and_windows(tmp_path: Path) -> None:
    """Logs merge groups, skip platform lines, walk back past quiet hours and page."""
    world = World()
    backend = _deploy(tmp_path, world)
    early = NOW - timedelta(hours=2, minutes=30)
    world.logs.events = {
        ROUTER_LOGS: [
            (_millis(early), json.dumps({"sme_id": CORE, "n": 1})),
            (_millis(NOW - timedelta(minutes=5)), "START RequestId: x\n"),
            (_millis(NOW - timedelta(minutes=4)), json.dumps({"sme_id": CORE, "n": 3}) + "\n"),
            (_millis(NOW - timedelta(hours=5)), json.dumps({"sme_id": CORE, "n": 0})),
        ],
        TURN_LOGS: [
            (_millis(NOW - timedelta(minutes=10)), json.dumps({"sme_id": "project-STUP", "n": 2})),
            (_millis(NOW - timedelta(minutes=3)), "[]"),
        ],
    }
    report = _ok(backend, "logs", {"sme": CORE, "lines": 5})
    assert [json.loads(line)["n"] for line in report["lines"]] == [1, 3]
    assert any("nextToken" in call for call in world.logs.calls)
    everything = _ok(backend, "logs", {"lines": 2})
    assert [json.loads(line)["n"] for line in everything["lines"]] == [2, 3]


def test_logs_stop_once_they_have_enough(tmp_path: Path) -> None:
    """A tail met within the newest hour reads nothing older."""
    world = World()
    backend = _deploy(tmp_path, world)
    world.logs.events = {ROUTER_LOGS: [(_millis(NOW - timedelta(minutes=1)), '{"n": 1}')]}
    assert _ok(backend, "logs", {"lines": 1})["lines"] == ['{"n": 1}']
    assert {call["startTime"] for call in world.logs.calls} == {_millis(NOW - timedelta(hours=1))}


def test_a_failed_log_read_is_a_tool_error(tmp_path: Path) -> None:
    """A CloudWatch failure names the group and the error type only."""
    world = World()
    backend = _deploy(tmp_path, world)
    world.logs.error = AwsError("AccessDenied")
    message = _error(backend, "logs", {"lines": 3})
    assert ROUTER_LOGS in message
    assert "boom" not in message


def test_attach_and_plan_have_no_cloud_equivalent(tmp_path: Path) -> None:
    """Attach and plan explain why they do not apply to a cloud deployment."""
    backend = _deploy(tmp_path, World())
    assert ATTACH_UNAVAILABLE in _error(backend, "attach", {"sme": CORE})
    assert PLAN_UNAVAILABLE in _error(backend, "plan")


def test_ask_has_no_cloud_equivalent(tmp_path: Path) -> None:
    """Ask explains that a cloud deployment does not take operator asks."""
    backend = _deploy(tmp_path, World())
    assert ASK_UNAVAILABLE in _error(backend, "ask", {"sme": CORE, "message": "hello"})


def test_scope_opt_in_has_no_cloud_equivalent(tmp_path: Path) -> None:
    """Scope opt-in explains that a cloud manifest is republished, and writes nothing."""
    backend = _deploy(tmp_path, World())
    arguments = {"scope": "omnissiah", "enabled": False}
    assert SCOPE_ENABLED_UNAVAILABLE in _error(backend, "scope_enabled", arguments)
    assert (tmp_path / "manifest.yaml").read_text() == MANIFEST


def test_config_check_passes_for_a_reachable_deployment(tmp_path: Path) -> None:
    """A valid file, a valid manifest and a readable registry check out."""
    backend = _deploy(tmp_path, World())
    report = _ok(backend, "config_check")
    assert report["ok"] is True
    assert report["problems"] == []
    assert report["source"] == str(backend.deployment)
    assert report["auth"] == "aws"
    assert report["manifest"] == str(tmp_path / "manifest.yaml")


def test_config_check_lists_manifest_and_registry_problems(tmp_path: Path) -> None:
    """A bad manifest and an unreadable registry are both reported."""
    world = World()
    backend = _deploy(tmp_path, world)
    (tmp_path / "manifest.yaml").write_text("version: 1\nscopes: nope\n")
    world.dynamodb.tables[TABLE][("registry#org-1", "kill-switch")] = {
        "pk": {"S": "registry#org-1"},
        "sk": {"S": "kill-switch"},
    }
    report = _ok(backend, "config_check")
    assert report["ok"] is False
    assert len(report["problems"]) == 2
    assert "lacks its body or version" in report["problems"][1]


def test_clients_that_cannot_be_built_are_tool_errors(tmp_path: Path) -> None:
    """A failure to build AWS clients names only its type."""
    world = World()
    _deploy(tmp_path, world)

    def broken(config: CloudConfig) -> CloudClients:
        """Fail to build clients.

        Args:
            config: The deployment.

        Raises:
            RuntimeError: Always.
        """
        del config
        msg = "profile secret detail"
        raise RuntimeError(msg)

    backend = CloudBackend(tmp_path / "cloud.toml", clients=broken, clock=lambda: NOW)
    message = _error(backend, "status")
    assert "cannot reach AWS for org-1: RuntimeError" in message
    assert "secret" not in message


def test_aws_clients_builds_boto3_clients_for_the_region(tmp_path: Path) -> None:
    """The default factory builds offline boto3 clients in the deployment's region."""
    path = tmp_path / "cloud.toml"
    path.write_text(DEPLOYMENT)
    clients = aws_clients(load_cloud_config(path))
    assert clients.agent_sqs is clients.wake_sqs
    assert clients.agent_sqs is clients.depth_sqs
    for client in (clients.dynamodb, clients.agent_sqs, clients.logs):
        assert getattr(client, "meta").region_name == "us-east-1"  # noqa: B009


def test_cli_serves_the_cloud_backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`omnissiah mcp --cloud` runs the server over the cloud backend."""
    runs: list[tuple[object, str]] = []

    class RecordingServer:
        """Stands in for the MCP server and records how it is run."""

        def __init__(self, backend: ControlBackend) -> None:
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
            runs.append((self.backend, transport))

    monkeypatch.setattr(cli_mcp, "build_server", RecordingServer)
    path = tmp_path / "cloud.toml"
    result = CliRunner().invoke(app, ["mcp", "--cloud", str(path)])
    assert result.exit_code == 0, result.output
    [(backend, transport)] = runs
    assert isinstance(backend, CloudBackend)
    assert backend.deployment == path
    assert transport == "stdio"


def test_cli_refuses_both_a_local_config_and_a_cloud_deployment(tmp_path: Path) -> None:
    """`--config` and `--cloud` together are a usage error."""
    result = CliRunner().invoke(
        app, ["mcp", "-c", str(tmp_path / "c.toml"), "--cloud", str(tmp_path / "d.toml")]
    )
    assert result.exit_code == 2
    assert "give one" in result.output
