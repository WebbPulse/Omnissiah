"""One event's trace and log lines, from poll to the GitHub API call its turn makes."""

from __future__ import annotations

import asyncio
import io
import itertools
import json
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

import httpx
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, format_trace_id

from omnissiah.adapters.github import GitHubAppAuth, GitHubForge, RepoRef
from omnissiah.adapters.polling import CursorFile, PollLoop, lock_queue_sink
from omnissiah.core import (
    AgentId,
    AuthMode,
    Event,
    RuntimeStatus,
    TurnOutcome,
    TurnResult,
    WakeReason,
)
from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind, parse_manifest
from omnissiah.core.models import Actor, ActorKind, IssueKey, Secret
from omnissiah.core.registry import DEFAULT_AUTONOMY, Sme, SmeStatus
from omnissiah.local.supervisor import Supervisor, SupervisorConfig
from omnissiah.local.traced_queue import TracedLockQueue
from omnissiah.observability import (
    REDACTED,
    Attr,
    JsonFormatter,
    Redactor,
    SpanName,
    configure_logging,
    configure_tracing,
    reset_tracing,
)
from omnissiah.tools import RepoAccess, SmeToolset, ToolContext
from tests.fakes import (
    EPOCH,
    InMemoryAuditSink,
    InMemoryEventSource,
    InMemoryForge,
    InMemoryLockQueue,
    InMemoryRegistryStore,
    InMemorySessionStore,
    InMemoryTracker,
    InMemoryWorkspace,
    ManualClock,
    StaticCredentialProvider,
)

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.trace import SpanContext

    from omnissiah.core import SessionRef, Wake

pytestmark = [pytest.mark.anyio, pytest.mark.component]

SME = AgentId("project-OMNI")
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
REPO = RepoRef("WebbPulse", "omnissiah")
ISSUE = IssueKey("OMNI-1")
PR = 5
TOKEN = "loaded-credential-value-1234"  # noqa: S105
API = "https://api.github.com"
MANIFEST = parse_manifest(
    """
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos: [{repo: WebbPulse/omnissiah, paths: ["**"]}]
    checks: [pytest]
    autonomy: observe
    model: claude-opus-5-5
verification:
  pytest: {command: [uv, run, pytest]}
"""
)
CONFIG = SupervisorConfig(
    idle_interval=timedelta(milliseconds=10),
    shutdown_grace=timedelta(seconds=5),
    holder="pipeline",
)
PULL: dict[str, object] = {
    "mergeable_state": "clean",
    "number": PR,
    "title": "OMNI-1: Build it",
    "html_url": f"https://github.com/WebbPulse/omnissiah/pull/{PR}",
    "state": "open",
    "merged_at": None,
    "draft": False,
    "user": {"login": "omnissiah[bot]", "id": 7, "type": "Bot"},
    "head": {"ref": "tw/omni-1", "sha": "a" * 40, "repo": {"id": 1}},
    "base": {"ref": "staging", "sha": "c" * 40, "repo": {"id": 1}},
}

logger = logging.getLogger("tests.pipeline")


@pytest.fixture
def spans() -> Generator[InMemorySpanExporter]:
    """Yield an exporter that collects every span ended while the test runs."""
    exporter = InMemorySpanExporter()
    configure_tracing("omnissiah-test", exporter, batch=False)
    yield exporter
    reset_tracing()


@pytest.fixture
def log_lines() -> Generator[io.StringIO]:
    """Yield the stream every JSON log line is written to, masking the loaded credential."""
    stream = io.StringIO()
    handler = configure_logging(stream=stream, redactor=Redactor([TOKEN]))
    yield stream
    logging.getLogger().removeHandler(handler)


def private_pem() -> str:
    """Generate an RSA private key for the GitHub App.

    Returns:
        The PEM-encoded key.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


@dataclass(slots=True)
class ToolCallingRuntime:
    """A runtime whose turn logs a line and reads the pull request through the toolset."""

    toolset: SmeToolset
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    results: list[str] = field(default_factory=list[str])

    async def preflight(self) -> RuntimeStatus:
        """Report a subscription login.

        Returns:
            The runtime status.
        """
        return RuntimeStatus(auth_mode=AuthMode.SUBSCRIPTION, autocompact_threshold_tokens=1)

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Log, call `get_pull_request` and complete.

        Args:
            wake: The wake.
            session: The session to resume.

        Returns:
            A completed turn.
        """
        logger.info("turn holds %s", TOKEN)
        (tool,) = [tool for tool in self.toolset.tools if tool.name == "get_pull_request"]
        result = await tool.handler({"repo": str(REPO), "number": PR})
        self.results.append(json.dumps(result))
        self.finished.set()
        return TurnResult(
            agent_id=wake.agent_id, outcome=TurnOutcome.COMPLETED, session=session, cost_micro_usd=0
        )


def context_of(span: ReadableSpan) -> SpanContext:
    """Read a finished span's context.

    Args:
        span: The span.

    Returns:
        Its context.
    """
    assert span.context is not None
    return span.context


def by_name(spans: InMemorySpanExporter) -> dict[str, ReadableSpan]:
    """Index the finished spans by name, each name once.

    Args:
        spans: The exporter.

    Returns:
        The spans by name.
    """
    finished = spans.get_finished_spans()
    named = {span.name: span for span in finished}
    assert len(named) == len(finished)
    return named


async def run_one_event(tmp_path: Path) -> ToolCallingRuntime:
    """Poll one event, then run the supervisor until its turn has called the forge.

    Args:
        tmp_path: Where the poll cursor is kept.

    Returns:
        The runtime that took the turn.
    """
    clock = ManualClock()
    source = InMemoryEventSource()
    source.publish(Event("comment:1", SME, WakeReason.COMMENT, EPOCH, issue=ISSUE, pull_request=PR))
    queue = TracedLockQueue(InMemoryLockQueue(clock))
    poll = PollLoop(source, CursorFile(tmp_path / "cursor"), lock_queue_sink(queue))
    registry = InMemoryRegistryStore()
    registry.smes[SME] = Sme(
        agent_id=SME,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
        name="omnissiah",
        status=SmeStatus.DORMANT,
        autonomy=DEFAULT_AUTONOMY,
        model=Model.FABLE,
        scope_ids=(),
    )
    async with httpx.AsyncClient() as client:
        app = GitHubAppAuth(
            "123", StaticCredentialProvider(AuthMode.API_KEY, Secret(private_pem())), client=client
        )
        forge = GitHubForge(REPO, app, client=client)
        access = RepoAccess(
            forge=forge,
            identity=BOT,
            workspace=InMemoryWorkspace(InMemoryForge(BOT)),
            worktrees=tmp_path / "worktrees",
        )
        context = ToolContext(
            agent_id=SME,
            autonomy=Autonomy.OBSERVE,
            tracker=InMemoryTracker(BOT, clock=clock),
            manifest=MANIFEST,
            repos={str(REPO): access},
        )
        runtime = ToolCallingRuntime(SmeToolset(context, InMemoryAuditSink(), clock=clock))
        supervisor = Supervisor(
            queue=queue,
            registry=registry,
            sessions=InMemorySessionStore(clock),
            runtime=runtime,
            project_key=lambda agent_id: f"work-{agent_id}",
            config=CONFIG,
        )
        await poll.poll_once()
        task = asyncio.create_task(supervisor.run())
        await asyncio.wait_for(runtime.finished.wait(), timeout=10)
        supervisor.stop()
        await asyncio.wait_for(task, timeout=10)
    return runtime


async def test_one_trace_spans_route_queue_turn_tool_call_and_api_call(
    tmp_path: Path, spans: InMemorySpanExporter, log_lines: io.StringIO
) -> None:
    """Routing, the queue hop, the turn, its tool call and the GitHub call share a trace."""
    del log_lines
    with respx.mock(base_url=API, assert_all_called=True) as github:
        github.get("/repos/WebbPulse/omnissiah/installation").respond(200, json={"id": 42})
        github.post("/app/installations/42/access_tokens").respond(
            201, json={"token": "ghs_minted", "expires_at": "2099-01-01T00:00:00Z"}
        )
        github.get(f"/repos/WebbPulse/omnissiah/pulls/{PR}").respond(200, json=PULL)
        runtime = await run_one_event(tmp_path)

    assert '"isError": true' not in runtime.results[0]
    named = by_name(spans)
    chain = [
        SpanName.ROUTE,
        SpanName.ENQUEUE,
        SpanName.DEQUEUE,
        SpanName.TURN,
        SpanName.TOOL_CALL,
        SpanName.FORGE_API,
    ]
    route = named[SpanName.ROUTE]
    assert route.parent is None
    trace_ids = set[int]()
    for parent_name, child_name in itertools.pairwise(chain):
        parent, child = named[parent_name], named[child_name]
        assert child.parent is not None
        assert child.parent.span_id == context_of(parent).span_id
        trace_ids.add(context_of(child).trace_id)
    assert trace_ids == {context_of(route).trace_id}
    assert context_of(named[SpanName.POLL]).trace_id != context_of(route).trace_id
    assert [named[name].kind for name in chain] == [
        SpanKind.INTERNAL,
        SpanKind.PRODUCER,
        SpanKind.CONSUMER,
        SpanKind.INTERNAL,
        SpanKind.INTERNAL,
        SpanKind.CLIENT,
    ]
    turn = named[SpanName.TURN].attributes or {}
    assert turn[Attr.SME_ID] == SME
    assert turn[Attr.EVENT_ID] == "comment:1"
    assert turn[Attr.TICKET_KEY] == ISSUE
    assert turn[Attr.PR] == PR
    assert turn[Attr.TURN_ID]
    assert (named[SpanName.TOOL_CALL].attributes or {})[Attr.TOOL_NAME] == "get_pull_request"
    api = named[SpanName.FORGE_API].attributes or {}
    assert api[Attr.TICKET_KEY] == ISSUE
    assert api[Attr.PR] == PR


async def test_log_lines_in_the_turn_carry_every_correlation_field_and_no_secret(
    tmp_path: Path, spans: InMemorySpanExporter, log_lines: io.StringIO
) -> None:
    """A line logged inside the turn names the SME, event, turn, trace, ticket and PR."""
    with respx.mock(base_url=API, assert_all_called=False) as github:
        github.get("/repos/WebbPulse/omnissiah/installation").respond(200, json={"id": 42})
        github.post("/app/installations/42/access_tokens").respond(
            201, json={"token": "ghs_minted", "expires_at": "2099-01-01T00:00:00Z"}
        )
        github.get(f"/repos/WebbPulse/omnissiah/pulls/{PR}").respond(200, json=PULL)
        await run_one_event(tmp_path)

    output = log_lines.getvalue()
    assert TOKEN not in output
    lines = [json.loads(line) for line in output.splitlines()]
    (line,) = [line for line in lines if line["logger"] == "tests.pipeline"]
    turn = by_name(spans)[SpanName.TURN]
    assert line["message"] == f"turn holds {REDACTED}"
    assert line["sme_id"] == SME
    assert line["event_id"] == "comment:1"
    assert line["turn_id"] == (turn.attributes or {})[Attr.TURN_ID]
    assert line["trace_id"] == format_trace_id(context_of(turn).trace_id)
    assert line["ticket_key"] == ISSUE
    assert line["pr"] == PR


def test_a_registered_credential_never_reaches_a_log_line() -> None:
    """A secret registered on the formatter's redactor is masked wherever it appears."""
    redactor = Redactor()
    formatter = JsonFormatter(redactor)
    redactor.add(TOKEN)
    record = logging.LogRecord(
        "x", logging.INFO, __file__, 1, "using %s", (TOKEN,), None, func=None
    )
    record.detail = f"header {TOKEN}"

    rendered = formatter.format(record)

    assert TOKEN not in rendered
