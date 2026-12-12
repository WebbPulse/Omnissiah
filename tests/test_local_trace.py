"""Tests for the journal and for tracing a thread, an issue or an SME across the local stores."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, NoReturn, cast

import pytest
from typer.testing import CliRunner

from omnissiah.cli import app
from omnissiah.core.ask import ask_event
from omnissiah.core.delegation import DelegationAnswer, DelegationChain, DelegationKind
from omnissiah.core.models import (
    AgentId,
    AuditEvent,
    AuditOutcome,
    AuthMode,
    Event,
    IssueKey,
    RuntimeConfig,
    Secret,
    SessionRef,
    TurnOutcome,
    TurnResult,
    Wake,
    WakeReason,
)
from omnissiah.local import audit_store, chat_store, delegation_store, journal_store
from omnissiah.local.audit_store import AuditReader, SqliteAuditSink
from omnissiah.local.chat_store import (
    ChatMessage,
    ChatTurn,
    SqliteChatStore,
    TurnStarted,
    TurnState,
)
from omnissiah.local.delegation_store import DelegationEntry, SqliteDelegationStore
from omnissiah.local.journal_store import (
    JournaledLockQueue,
    JournaledRuntime,
    JournalKind,
    JournalReader,
    SqliteJournal,
)
from omnissiah.local.trace import (
    TargetKind,
    TraceKind,
    TraceSources,
    errors,
    format_errors,
    format_trace,
    parse_since,
    trace,
)
from tests.fakes import InMemoryLockQueue, ManualClock, ScriptedRuntime, StaticCredentialProvider

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytestmark = [pytest.mark.anyio, pytest.mark.component]

ROOT: Final = AgentId("root")
PROJECT: Final = AgentId("project-OMNI")
WEB: Final = AgentId("project-WEB")
ISSUE: Final = IssueKey("OMNI-7")
T0: Final = datetime(2026, 12, 11, 9, tzinfo=UTC)
CONFIG: Final = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "standupless"
workspace_id = "ws-1"
"""
MANIFEST: Final = """\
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


def _at(seconds: float) -> datetime:
    """Name a time some seconds after `T0`.

    Args:
        seconds: How long after.

    Returns:
        The time.
    """
    return T0 + timedelta(seconds=seconds)


def _audit(  # noqa: PLR0913
    agent_id: AgentId,
    tool: str,
    at: datetime,
    *,
    outcome: AuditOutcome = AuditOutcome.DONE,
    detail: str = "",
    issue: IssueKey | None = None,
    cause: tuple[str, ...] = (),
) -> AuditEvent:
    """Build an audit event.

    Args:
        agent_id: The SME that called the tool.
        tool: The tool.
        at: When.
        outcome: How it went.
        detail: Why it failed, if it did.
        issue: The issue it named.
        cause: The events behind the turn that called it.

    Returns:
        The event.
    """
    return AuditEvent(
        agent_id=agent_id,
        tool=tool,
        outcome=outcome,
        at=at,
        target=str(issue or ""),
        detail=detail,
        issue=issue,
        cause=cause,
    )


@dataclass
class World:
    """The local stores a trace reads, with one chat thread's work recorded in them.

    Attributes:
        chat: The chat store.
        delegations: The delegation store.
        journal: The journal's writer.
        audit: The audit trail's writer.
        clock: The journal's clock.
        thread_id: The chat thread the work started on.
        ask_id: The thread's ask to the root.
    """

    chat: SqliteChatStore
    delegations: SqliteDelegationStore
    journal: SqliteJournal
    audit: SqliteAuditSink
    clock: ManualClock
    thread_id: str = ""
    ask_id: str = ""

    def sources(self, data_dir: Path) -> TraceSources:
        """Bind the readers a trace uses.

        Args:
            data_dir: The data directory.

        Returns:
            The sources.
        """
        return TraceSources(
            chat=self.chat,
            delegations=self.delegations,
            journal=JournalReader(data_dir),
            audit=AuditReader(data_dir),
        )

    async def journal_at(  # noqa: PLR0913
        self,
        seconds: float,
        kind: JournalKind,
        agent_id: AgentId,
        event_ids: tuple[str, ...],
        *,
        detail: dict[str, object],
        issues: tuple[str, ...] = (),
    ) -> None:
        """Write one journal row at a time after `T0`.

        Args:
            seconds: How long after `T0`.
            kind: The row's kind.
            agent_id: The agent.
            event_ids: The events.
            detail: The row's fields.
            issues: The issues the events concern.
        """
        self.clock.now = _at(seconds)
        await self.journal.record(kind, agent_id, event_ids, issues=issues, detail=detail)


async def _populate(world: World) -> None:
    """Record a chat ask that the root delegates to a project SME.

    Args:
        world: The stores.
    """
    thread = await world.chat.create_thread("ship v2")
    ask = ask_event(ROOT, T0, "ship v2")
    world.thread_id = thread.id
    world.ask_id = ask.event_id
    await world.chat.start_turn(
        ChatTurn(
            turn_id=ask.event_id,
            thread_id=thread.id,
            agent_id=ROOT,
            message="ship v2",
            asked_at=T0,
            state=TurnState.COMPLETED,
            stream_seq=0,
        )
    )
    await world.chat.add_message(
        thread.id,
        ChatMessage(id="m1", role="user", text="ship v2", created_at=T0, turn_id=ask.event_id),
    )
    await world.journal_at(
        1,
        JournalKind.WAKE_QUEUED,
        ROOT,
        (ask.event_id,),
        detail={"reasons": ["ask"], "subjects": [""]},
    )
    await world.journal_at(
        2, JournalKind.TURN_STARTED, ROOT, (ask.event_id,), detail={"session": None}
    )
    await world.journal_at(
        3.5, JournalKind.WAKE_QUEUED, WEB, ("x1",), detail={"reasons": ["comment"]}
    )
    await world.delegations.open(
        DelegationEntry(
            delegation_id="d1",
            caller=ROOT,
            target=PROJECT,
            kind=DelegationKind.DELEGATE,
            request="ship v2",
            chain=DelegationChain((ROOT,)),
            sent_at=_at(4),
            cause=(ask.event_id,),
        )
    )
    await world.journal_at(
        5,
        JournalKind.WAKE_QUEUED,
        PROJECT,
        ("d1",),
        detail={"reasons": ["delegation"], "subjects": ["ship v2"], "not_before": None},
        issues=(ISSUE,),
    )
    await world.journal_at(
        8,
        JournalKind.TURN_SETTLED,
        PROJECT,
        ("d1",),
        detail={"outcome": "completed", "cost_micro_usd": 12_000, "notes": []},
        issues=(ISSUE,),
    )
    await world.delegations.answer("d1", DelegationAnswer(ok=True, text="shipped"), _at(9))
    await world.delegations.link_reply("r1", "d1")
    await world.journal_at(
        10, JournalKind.WAKE_QUEUED, ROOT, ("r1",), detail={"reasons": ["delegation"]}
    )
    await world.chat.link_follow_ups(("s1",), (ask.event_id,))
    await world.journal_at(
        11, JournalKind.WAKE_QUEUED, ROOT, ("s1",), detail={"reasons": ["subagent_finished"]}
    )
    await world.journal_at(
        12,
        JournalKind.TURN_SETTLED,
        ROOT,
        ("r1", "s1"),
        detail={"outcome": "failed", "error": "boom", "notes": ["sdk error"]},
    )
    await world.chat.add_message(
        thread.id,
        ChatMessage(
            id="m2",
            role="assistant",
            text="v2 is out",
            created_at=_at(13),
            turn_id=ask.event_id,
            cost_usd=0.5,
        ),
    )
    for event in (
        _audit(ROOT, "spawn_subagent", _at(3), cause=(ask.event_id,)),
        _audit(
            PROJECT,
            "set_issue_status",
            _at(6),
            outcome=AuditOutcome.FAILED,
            detail="boom",
            issue=ISSUE,
            cause=("d1",),
        ),
        _audit(PROJECT, "open_pull_request", _at(7), issue=ISSUE, cause=("d1",)),
        _audit(WEB, "add_comment", _at(7.5), cause=("x1",)),
    ):
        await world.audit.record(event)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    """Open every store a trace reads, under one data directory.

    Args:
        tmp_path: The data directory.

    Yields:
        The stores.
    """
    clock = ManualClock(T0)
    opened = World(
        chat=SqliteChatStore(tmp_path, clock=clock),
        delegations=SqliteDelegationStore(tmp_path),
        journal=SqliteJournal(tmp_path, clock=clock),
        audit=SqliteAuditSink(tmp_path, clock=clock),
        clock=clock,
    )
    yield opened
    opened.chat.close()
    opened.delegations.close()
    opened.journal.close()
    opened.audit.close()


async def test_a_thread_trace_follows_its_delegations_in_time_order(
    world: World, tmp_path: Path
) -> None:
    """A thread's trace joins chat, journal, delegations and audit, downstream SMEs included."""
    await _populate(world)
    result = await trace(world.sources(tmp_path), world.thread_id)
    assert result.target_kind is TargetKind.THREAD
    assert [(item.kind, item.agent_id) for item in result.items] == [
        (TraceKind.CHAT_ASKED, "operator"),
        (TraceKind.WAKE_QUEUED, ROOT),
        (TraceKind.TURN_STARTED, ROOT),
        (TraceKind.SUBAGENT_SPAWNED, ROOT),
        (TraceKind.DELEGATION_OPENED, ROOT),
        (TraceKind.WAKE_QUEUED, PROJECT),
        (TraceKind.TOOL_CALL, PROJECT),
        (TraceKind.PR_OPENED, PROJECT),
        (TraceKind.TURN_SETTLED, PROJECT),
        (TraceKind.DELEGATION_ANSWERED, PROJECT),
        (TraceKind.WAKE_QUEUED, ROOT),
        (TraceKind.SUBAGENT_FINISHED, ROOT),
        (TraceKind.TURN_SETTLED, ROOT),
        (TraceKind.CHAT_REPLIED, ROOT),
    ]
    assert [item.kind for item in result.items if item.failed] == [
        TraceKind.TOOL_CALL,
        TraceKind.TURN_SETTLED,
    ]
    texts = {item.kind: item.text for item in result.items if item.agent_id == PROJECT}
    assert texts[TraceKind.TURN_SETTLED].startswith("completed, $0.0120")
    assert texts[TraceKind.TOOL_CALL] == f"set_issue_status failed {ISSUE}: boom"
    assert result.items[0].text == f"to {ROOT}: ship v2"
    assert result.items[-1].text == "v2 is out ($0.5000)"
    assert result.items[-2].text.startswith("failed, boom, sdk error")
    assert result.items[5].issue == ISSUE


async def test_a_follow_up_reply_names_its_sme(world: World, tmp_path: Path) -> None:
    """A reply posted by a wake rather than a chat turn is credited to the SME it woke."""
    await _populate(world)
    for message in (
        ChatMessage(
            id="m3",
            role="assistant",
            text="the team sent more",
            created_at=_at(14),
            turn_id="r2",
            agent_id=ROOT,
        ),
        ChatMessage(
            id="m4", role="assistant", text="relayed earlier", created_at=_at(15), turn_id="r1"
        ),
    ):
        await world.chat.add_message(world.thread_id, message)
    result = await trace(world.sources(tmp_path), world.thread_id)
    replies = [item for item in result.items if item.kind is TraceKind.CHAT_REPLIED]
    assert [(item.agent_id, item.text) for item in replies] == [
        (ROOT, "v2 is out ($0.5000)"),
        (ROOT, "the team sent more"),
        (ROOT, "relayed earlier"),
    ]


async def test_a_trace_since_a_time_drops_earlier_steps(world: World, tmp_path: Path) -> None:
    """A trace from a time keeps only the steps at or after it."""
    await _populate(world)
    result = await trace(world.sources(tmp_path), world.thread_id, since=_at(7))
    assert all(item.at >= _at(7) for item in result.items)
    assert result.items[0].kind is TraceKind.PR_OPENED
    assert TraceKind.CHAT_ASKED not in {item.kind for item in result.items}
    assert TraceKind.CHAT_REPLIED in {item.kind for item in result.items}


async def test_an_issue_trace_starts_from_the_issues_events(world: World, tmp_path: Path) -> None:
    """An issue's trace covers the work on it and what it fed back, not unrelated SMEs."""
    await _populate(world)
    result = await trace(world.sources(tmp_path), ISSUE)
    assert result.target_kind is TargetKind.ISSUE
    kinds = [item.kind for item in result.items]
    assert TraceKind.PR_OPENED in kinds
    assert TraceKind.DELEGATION_ANSWERED in kinds
    assert TraceKind.CHAT_ASKED not in kinds
    assert WEB not in {item.agent_id for item in result.items}
    assert any(item.agent_id == ROOT and "r1" in item.text for item in result.items)


async def test_an_agent_trace_reads_that_smes_steps(world: World, tmp_path: Path) -> None:
    """An SME's trace holds its own journal and audit rows and its delegations."""
    await _populate(world)
    result = await trace(world.sources(tmp_path), PROJECT)
    assert result.target_kind is TargetKind.AGENT
    own = [item for item in result.items if not item.kind.value.startswith("delegation")]
    assert {item.agent_id for item in own} == {PROJECT}
    assert {TraceKind.DELEGATION_OPENED, TraceKind.DELEGATION_ANSWERED} <= {
        item.kind for item in result.items
    }
    nobody = await trace(world.sources(tmp_path), "project-NOPE")
    assert nobody.items == ()


async def test_a_failed_delegation_answer_is_marked_failed(world: World, tmp_path: Path) -> None:
    """A delegation whose target's turn ended without an answer is a failed step."""
    await world.delegations.open(
        DelegationEntry(
            delegation_id="d2",
            caller=ROOT,
            target=WEB,
            kind=DelegationKind.ASK,
            request="is the site up?",
            chain=DelegationChain((ROOT,)),
            sent_at=T0,
        )
    )
    await world.delegations.answer("d2", DelegationAnswer(ok=False, text="turn failed"), _at(1))
    result = await trace(world.sources(tmp_path), WEB)
    assert [(item.kind, item.failed) for item in result.items] == [
        (TraceKind.DELEGATION_OPENED, False),
        (TraceKind.DELEGATION_ANSWERED, True),
    ]
    assert result.items[0].text == f"ask to {WEB}: is the site up?"
    assert result.items[1].text == f"failed to {ROOT}: turn failed"


async def test_errors_groups_failures_by_tool_and_message(world: World, tmp_path: Path) -> None:
    """Failed calls group by tool and message, most frequent then most recent first."""
    await _populate(world)
    failed = AuditOutcome.FAILED
    for event in (
        _audit(WEB, "add_comment", _at(15), outcome=failed, detail="timeout"),
        _audit(
            WEB,
            "set_issue_status",
            _at(20),
            outcome=failed,
            detail="boom",
            issue=IssueKey("WEB-9"),
        ),
        _audit(ROOT, "open_pull_request", _at(21), outcome=failed, detail="403"),
    ):
        await world.audit.record(event)
    report = await errors(AuditReader(tmp_path), T0)
    assert [(group.tool, group.error, group.count) for group in report.groups] == [
        ("set_issue_status", "boom", 2),
        ("open_pull_request", "403", 1),
        ("add_comment", "timeout", 1),
    ]
    first = report.groups[0]
    assert (first.agent_id, first.issue, first.latest_at) == (WEB, "WEB-9", _at(20))
    lines = format_errors(report)
    assert lines[0].startswith("failed tool calls since")
    assert "2x set_issue_status: boom" in lines[1]
    assert "WEB-9" in lines[1]
    later = await errors(AuditReader(tmp_path), _at(30))
    assert later.groups == ()
    assert format_errors(later)[0].startswith("no failed tool calls since")


async def test_format_trace_marks_failed_steps(world: World, tmp_path: Path) -> None:
    """The text timeline has a heading and marks failed steps with `!!`."""
    await _populate(world)
    result = await trace(world.sources(tmp_path), world.thread_id)
    lines = format_trace(result)
    assert lines[0] == f"trace of thread {world.thread_id}: {len(result.items)} steps"
    assert sum(" !! " in line for line in lines) == 2
    assert any("pr.opened" in line and ISSUE in line for line in lines)


@pytest.mark.parametrize(
    ("text", "window"),
    [
        ("30s", timedelta(seconds=30)),
        ("15m", timedelta(minutes=15)),
        ("1h", timedelta(hours=1)),
        ("2d", timedelta(days=2)),
        ("1w", timedelta(weeks=1)),
    ],
)
def test_parse_since_reads_a_window(text: str, window: timedelta) -> None:
    """A number and a unit read as a window."""
    assert parse_since(text) == window


@pytest.mark.parametrize("text", ["", "1", "h", "1y", "-1h", "1.5h"])
def test_parse_since_refuses_anything_else(text: str) -> None:
    """Anything but a whole number and a unit is refused."""
    with pytest.raises(ValueError, match="cannot read"):
        parse_since(text)


def _event(agent_id: AgentId, event_id: str, reason: WakeReason = WakeReason.COMMENT) -> Event:
    """Build an event about `ISSUE`.

    Args:
        agent_id: The agent it wakes.
        event_id: Its ID.
        reason: Why it wakes the agent.

    Returns:
        The event.
    """
    return Event(
        event_id=event_id,
        agent_id=agent_id,
        reason=reason,
        occurred_at=T0,
        subject="a comment",
        issue=ISSUE,
    )


async def test_the_journaled_queue_records_each_step(tmp_path: Path) -> None:
    """Enqueue, claim, completion and release each write a journal row."""
    clock = ManualClock(T0)
    journal = SqliteJournal(tmp_path, clock=clock)
    queue = JournaledLockQueue(InMemoryLockQueue(clock), journal)
    later = _at(300)
    await queue.enqueue(Wake(agent_id=PROJECT, events=(_event(PROJECT, "e1"),)))
    lease = await queue.claim("worker-1", timedelta(minutes=1))
    assert lease is not None
    lease = await queue.renew(lease, timedelta(minutes=1))
    await queue.complete(lease)
    await queue.enqueue(Wake(agent_id=WEB, events=(_event(WEB, "e2"),)), not_before=None)
    held = await queue.claim("worker-1", timedelta(minutes=1))
    assert held is not None
    await queue.release(held, retry_at=later)
    assert await queue.claim("worker-1", timedelta(minutes=1)) is None
    journal.close()
    reader = JournalReader(tmp_path)
    rows = await reader.entries()
    assert [(row.kind, row.agent_id) for row in rows] == [
        (JournalKind.WAKE_QUEUED, PROJECT),
        (JournalKind.WAKE_CLAIMED, PROJECT),
        (JournalKind.WAKE_COMPLETED, PROJECT),
        (JournalKind.WAKE_QUEUED, WEB),
        (JournalKind.WAKE_CLAIMED, WEB),
        (JournalKind.WAKE_RELEASED, WEB),
    ]
    assert rows[0].detail == {"reasons": ["comment"], "subjects": ["a comment"], "not_before": None}
    assert rows[1].detail == {"holder": "worker-1"}
    assert rows[-1].detail == {"retry_at": later.isoformat()}
    assert rows[0].issues == (ISSUE,)
    assert [row.kind for row in await reader.entries(agent=WEB, events=["e2"])] == [
        JournalKind.WAKE_QUEUED,
        JournalKind.WAKE_CLAIMED,
        JournalKind.WAKE_RELEASED,
    ]
    assert len(await reader.entries(issue=ISSUE)) == len(rows)
    assert await reader.entries(issue="OMNI-404") == ()
    assert await reader.entries(since=_at(1)) == ()


class _Raising(ScriptedRuntime):
    """A runtime whose turns raise."""

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Raise.

        Args:
            wake: The wake.
            session: The session.

        Raises:
            RuntimeError: Always.
        """
        del wake, session
        msg = "transport closed"
        raise RuntimeError(msg)


def _runtime(results: tuple[TurnResult, ...] = ()) -> ScriptedRuntime:
    """Build a scripted runtime.

    Args:
        results: Its turns' results.

    Returns:
        The runtime.
    """
    config = RuntimeConfig(model="claude-opus-5-5", auth_mode=AuthMode.SUBSCRIPTION)
    return ScriptedRuntime(
        config, StaticCredentialProvider(AuthMode.SUBSCRIPTION, Secret("x")), results
    )


async def test_the_journaled_runtime_records_start_and_settlement(tmp_path: Path) -> None:
    """A turn's start, outcome, cost, notes and absorbed events are journaled."""
    journal = SqliteJournal(tmp_path, clock=ManualClock(T0))
    absorbed = _event(PROJECT, "e9")
    result = TurnResult(
        agent_id=PROJECT,
        outcome=TurnOutcome.COMPLETED,
        session=None,
        cost_micro_usd=4_200,
        notes=("ok",),
        absorbed=(absorbed,),
    )
    runtime = JournaledRuntime(_runtime((result,)), journal)
    await runtime.preflight()
    session = SessionRef(agent_id=PROJECT, project_key="work", session_id="s-1")
    assert await runtime.run_turn(Wake(PROJECT, (_event(PROJECT, "e1"),)), session) == result
    failing = JournaledRuntime(_Raising(_runtime().config, _runtime().credentials), journal)
    with pytest.raises(RuntimeError):
        await failing.run_turn(Wake(PROJECT, (_event(PROJECT, "e2"),)), None)
    journal.close()
    rows = await JournalReader(tmp_path).entries()
    assert [(row.kind, row.event_ids) for row in rows] == [
        (JournalKind.TURN_STARTED, ("e1",)),
        (JournalKind.TURN_SETTLED, ("e1", "e9")),
        (JournalKind.TURN_STARTED, ("e2",)),
        (JournalKind.TURN_SETTLED, ("e2",)),
    ]
    assert rows[0].detail == {"session": "s-1"}
    assert rows[1].detail == {"outcome": "completed", "cost_micro_usd": 4_200, "notes": ["ok"]}
    assert rows[2].detail == {"session": None}
    assert rows[3].detail == {"outcome": "raised", "error": "RuntimeError"}


async def test_the_journal_drops_old_rows_and_logs_failed_writes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Rows past the retention window are pruned on open, and a failed write is only logged."""
    assert await JournalReader(tmp_path / "none").entries() == ()
    clock = ManualClock(T0)
    journal = SqliteJournal(tmp_path, retention=timedelta(days=1), clock=clock)
    await journal.record(JournalKind.WAKE_COMPLETED, PROJECT, ("e1",))
    journal.close()
    clock.advance(timedelta(days=2))
    reopened = SqliteJournal(tmp_path, retention=timedelta(days=1), clock=clock)
    assert await JournalReader(tmp_path).entries() == ()
    reopened.close()
    with caplog.at_level(logging.ERROR):
        await reopened.record(JournalKind.WAKE_COMPLETED, PROJECT, ("e2",))
    assert "could not write a journal row" in caplog.text


def _cli_world(tmp_path: Path) -> tuple[str, str]:
    """Write a config and manifest, and record a thread's work at the current time.

    Args:
        tmp_path: The directory to write into.

    Returns:
        The config file path and the thread's ID.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    config = tmp_path / "config.toml"
    config.write_text(CONFIG)
    data_dir = tmp_path / "data"
    now = datetime.now(UTC)
    chat = SqliteChatStore(data_dir)
    sink = SqliteAuditSink(data_dir)

    async def record() -> str:
        """Record an ask and a failed tool call behind it.

        Returns:
            The thread's ID.
        """
        thread = await chat.create_thread(None)
        ask = ask_event(ROOT, now, "hello")
        await chat.start_turn(
            ChatTurn(
                turn_id=ask.event_id,
                thread_id=thread.id,
                agent_id=ROOT,
                message="hello",
                asked_at=now,
                state=TurnState.COMPLETED,
                stream_seq=0,
            )
        )
        await chat.add_message(
            thread.id,
            ChatMessage(id="m1", role="user", text="hello", created_at=now, turn_id=ask.event_id),
        )
        await sink.record(
            _audit(
                ROOT,
                "set_issue_status",
                now,
                outcome=AuditOutcome.FAILED,
                detail="boom",
                cause=(ask.event_id,),
            )
        )
        return thread.id

    try:
        thread_id = asyncio.run(record())
    finally:
        chat.close()
        sink.close()
    return str(config), thread_id


def _invoke(*args: str) -> tuple[int, str]:
    """Run the CLI.

    Args:
        *args: The command line.

    Returns:
        The exit code and the combined output.
    """
    result = CliRunner().invoke(app, list(args))
    return result.exit_code, result.output


def test_the_trace_command_prints_a_thread_and_its_errors(tmp_path: Path) -> None:
    """`trace` prints a thread's timeline, and `trace --errors` the grouped failures."""
    config, thread_id = _cli_world(tmp_path)
    code, output = _invoke("trace", thread_id, "-c", config, "--since", "1h")
    assert code == 0
    assert f"trace of thread {thread_id}: 2 steps" in output
    assert "!! tool.call" in output
    code, output = _invoke("trace", thread_id, "-c", config, "--json")
    assert code == 0
    assert json.loads(output)["target_kind"] == "thread"
    code, output = _invoke("trace", "--errors", "-c", config)
    assert code == 0
    assert "1x set_issue_status: boom" in output
    code, output = _invoke("trace", "--errors", "-c", config, "--since", "2d", "--json")
    assert code == 0
    groups = cast("list[dict[str, object]]", json.loads(output)["groups"])
    assert [group["tool"] for group in groups] == ["set_issue_status"]


def test_the_trace_command_refuses_bad_arguments(tmp_path: Path) -> None:
    """A missing target, a target with --errors, a bad window and a bad config all fail."""
    config, thread_id = _cli_world(tmp_path)
    assert _invoke("trace", "-c", config)[0] == 1
    assert _invoke("trace", thread_id, "--errors", "-c", config)[0] == 1
    code, output = _invoke("trace", "--errors", "--since", "soon", "-c", config)
    assert code == 1
    assert "cannot read 'soon'" in output
    assert _invoke("trace", "--errors", "-c", str(tmp_path / "missing.toml"))[0] == 1


def _delegation(delegation_id: str, sent_at: datetime) -> DelegationEntry:
    """Build an open delegation from the root to the project SME.

    Args:
        delegation_id: Its ID.
        sent_at: When it was sent.

    Returns:
        The delegation.
    """
    return DelegationEntry(
        delegation_id=delegation_id,
        caller=ROOT,
        target=PROJECT,
        kind=DelegationKind.DELEGATE,
        request="ship v3",
        chain=DelegationChain((ROOT,)),
        sent_at=sent_at,
    )


async def test_read_only_stores_read_but_refuse_every_write(tmp_path: Path) -> None:
    """Read-only chat and delegation stores read what is stored, write nothing, create nothing."""
    missing = tmp_path / "none"
    chat = SqliteChatStore(missing, read_only=True)
    delegations = SqliteDelegationStore(missing, read_only=True)
    try:
        assert await chat.threads() == ()
        assert await delegations.of_agent(ROOT) == ()
        with pytest.raises(sqlite3.OperationalError, match="attempt to write a readonly database"):
            await chat.create_thread("never")
        with pytest.raises(sqlite3.OperationalError, match="attempt to write a readonly database"):
            await delegations.open(_delegation("d0", T0))
    finally:
        chat.close()
        delegations.close()
    assert not missing.exists()
    writer = SqliteChatStore(tmp_path)
    thread = await writer.create_thread("kept")
    writer.close()
    delegation_writer = SqliteDelegationStore(tmp_path)
    await delegation_writer.open(_delegation("d3", T0))
    delegation_writer.close()
    chat = SqliteChatStore(tmp_path, read_only=True)
    delegations = SqliteDelegationStore(tmp_path, read_only=True)
    try:
        assert [found.id for found in await chat.threads()] == [thread.id]
        assert [entry.delegation_id for entry in await delegations.of_agent(ROOT)] == ["d3"]
        with pytest.raises(sqlite3.OperationalError, match="attempt to write a readonly database"):
            await chat.rename(thread.id, "renamed")
        with pytest.raises(sqlite3.OperationalError, match="attempt to write a readonly database"):
            await delegations.answer("d3", DelegationAnswer(ok=True, text="done"), T0)
    finally:
        chat.close()
        delegations.close()


def _refuse_read_write(path: Path, *_: object) -> NoReturn:
    """Stand in for `open_database`, failing any read-write open.

    Args:
        path: The database the caller tried to open read-write.

    Raises:
        AssertionError: Always.
    """
    msg = f"opened {path} read-write"
    raise AssertionError(msg)


def _snapshot(data_dir: Path) -> dict[str, tuple[bytes, int]]:
    """Read every store database's bytes and modification time.

    Args:
        data_dir: The data directory.

    Returns:
        Each database's bytes and modification time in nanoseconds, by file name.
    """
    return {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(data_dir.glob("*.sqlite3"))
    }


def test_the_trace_command_opens_every_store_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`trace` prints from every store but opens none read-write and changes no database."""
    config, thread_id = _cli_world(tmp_path)
    data_dir = tmp_path / "data"
    now = datetime.now(UTC)
    stale = SqliteChatStore(data_dir, clock=lambda: now - timedelta(days=30))
    journal = SqliteJournal(data_dir)
    delegations = SqliteDelegationStore(data_dir)

    async def record() -> None:
        """Log a chat event past retention, journal a wake and open a delegation."""
        await stale.append_event(thread_id, TurnStarted(turn_id="old"))
        await journal.record(JournalKind.WAKE_QUEUED, ROOT, ("e1",), detail={"reasons": ["ask"]})
        await delegations.open(_delegation("d1", now))

    try:
        asyncio.run(record())
    finally:
        stale.close()
        journal.close()
        delegations.close()
    before = _snapshot(data_dir)
    assert set(before) == {
        "audit.sqlite3",
        "chat.sqlite3",
        "delegations.sqlite3",
        "journal.sqlite3",
    }
    for module in (chat_store, delegation_store, journal_store, audit_store):
        monkeypatch.setattr(module, "open_database", _refuse_read_write)
    code, output = _invoke("trace", ROOT, "-c", config)
    assert code == 0, output
    assert f"trace of agent {ROOT}: 3 steps" in output
    assert "wake.queued" in output
    assert "delegation.opened" in output
    assert "!! tool.call" in output
    code, output = _invoke("trace", ROOT, "-c", config, "--json")
    assert code == 0, output
    items = cast("list[dict[str, object]]", json.loads(output)["items"])
    assert sorted(str(item["kind"]) for item in items) == [
        "delegation.opened",
        "tool.call",
        "wake.queued",
    ]
    code, output = _invoke("trace", thread_id, "-c", config)
    assert code == 0, output
    assert f"trace of thread {thread_id}: 2 steps" in output
    code, output = _invoke("trace", "--errors", "-c", config)
    assert code == 0, output
    assert "1x set_issue_status: boom" in output
    assert _snapshot(data_dir) == before
    reader = SqliteChatStore(data_dir, read_only=True)
    try:
        assert [stored.seq for stored in asyncio.run(reader.events(thread_id, after=0))] == [1]
    finally:
        reader.close()


def test_the_trace_command_creates_no_store_that_does_not_exist(tmp_path: Path) -> None:
    """`trace` on a data directory with no stores prints nothing found and creates no file."""
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    config = tmp_path / "config.toml"
    config.write_text(CONFIG)
    data_dir = tmp_path / "data"
    code, output = _invoke("trace", ROOT, "-c", str(config))
    assert code == 0, output
    assert f"trace of agent {ROOT}: 0 steps" in output
    assert not data_dir.exists()
    data_dir.mkdir()
    code, output = _invoke("trace", ROOT, "-c", str(config), "--json")
    assert code == 0, output
    assert json.loads(output)["items"] == []
    code, output = _invoke("trace", "--errors", "-c", str(config))
    assert code == 0, output
    assert "no failed tool calls since" in output
    assert list(data_dir.iterdir()) == []
