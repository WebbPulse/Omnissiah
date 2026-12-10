"""Tests for the local audit trail: the SQLite sink, the fan-out, and the read model."""

import asyncio
import sqlite3
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import pytest

from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentId,
    AuditEvent,
    AuditOutcome,
    Event,
    IssueKey,
    Wake,
    WakeReason,
)
from omnissiah.local.audit_store import (
    DATABASE_NAME,
    MAX_PAGE_SIZE,
    AuditReader,
    FanOutAuditSink,
    SqliteAuditSink,
    turn_of,
)
from omnissiah.local.config import DEFAULT_AUDIT_RETENTION_DAYS, ConfigError, load_config
from omnissiah.observability import TrackerAuditMirror
from tests.fakes import InMemoryAuditSink, InMemoryTracker

pytestmark = pytest.mark.component

NOW: Final = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
OMNI: Final = AgentId("project-OMNI")
CAR: Final = AgentId("project-CAR")
ISSUE: Final = IssueKey("OMNI-1")
BOT: Final = Actor("app-1", "omnissiah", ActorKind.APP)
CONFIG: Final = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "standupless"
workspace_id = "ws-1"
"""


def _event(
    tool: str = "get_issue",
    *,
    outcome: AuditOutcome = AuditOutcome.DONE,
    issue: IssueKey | None = ISSUE,
    cause: tuple[str, ...] = ("e1",),
    writes: bool = False,
) -> AuditEvent:
    """Build an audit event.

    Args:
        tool: The tool's name.
        outcome: Its outcome.
        issue: The issue it named.
        cause: The wake events behind it.
        writes: Whether it writes.

    Returns:
        The event.
    """
    return AuditEvent(
        agent_id=OMNI,
        tool=tool,
        outcome=outcome,
        at=NOW,
        target=str(issue or ""),
        detail="",
        writes=writes,
        issue=issue,
        cause=cause,
    )


def _record(data_dir: Path, *events: AuditEvent, now: datetime = NOW) -> None:
    """Store events through a fresh sink, then close it.

    Args:
        data_dir: The data directory.
        *events: The events, in order.
        now: The sink's clock.
    """
    sink = SqliteAuditSink(data_dir, clock=lambda: now)
    try:

        async def write() -> None:
            """Record every event."""
            for event in events:
                await sink.record(event)

        asyncio.run(write())
    finally:
        sink.close()


def test_a_missing_store_reads_as_empty(tmp_path: Path) -> None:
    """Before anything is recorded, every read is empty and nothing is created."""
    reader = AuditReader(tmp_path)
    page = asyncio.run(reader.page())
    assert page.entries == ()
    assert page.next_before is None
    assert asyncio.run(reader.latest()).entries == ()
    assert not (tmp_path / DATABASE_NAME).exists()


def test_every_field_round_trips(tmp_path: Path) -> None:
    """A stored event reads back with every field, its cause and its turn."""
    event = replace(
        _event(
            "set_issue_status",
            outcome=AuditOutcome.SHADOWED,
            writes=True,
            cause=("e1", "e2"),
        ),
        shadow=True,
    )
    _record(tmp_path, event)
    [entry] = asyncio.run(AuditReader(tmp_path).page()).entries
    assert entry.seq == 1
    assert entry.at == NOW
    assert entry.agent_id == OMNI
    assert entry.tool == "set_issue_status"
    assert entry.outcome is AuditOutcome.SHADOWED
    assert entry.target == ISSUE
    assert entry.writes
    assert entry.shadow
    assert entry.issue == ISSUE
    assert entry.cause == ("e1", "e2")
    assert entry.turn == turn_of(("e1", "e2"))


def test_turns_are_stable_and_empty_without_a_cause() -> None:
    """The same wake events name the same turn; no cause names none."""
    assert turn_of(("e1", "e2")) == turn_of(["e1", "e2"])
    assert turn_of(("e1",)) != turn_of(("e2",))
    assert turn_of(()) == ""


def test_filters_by_agent_issue_and_turn(tmp_path: Path) -> None:
    """Each filter keeps only the matching actions, newest first."""
    _record(
        tmp_path,
        _event("get_issue", cause=("e1",)),
        _event("comment", issue=IssueKey("OMNI-2"), cause=("e2",)),
        replace(_event("get_issue", issue=IssueKey("CAR-1"), cause=("e3",)), agent_id=CAR),
        _event("set_issue_status", cause=("e1",)),
    )
    reader = AuditReader(tmp_path)
    by_agent = asyncio.run(reader.page(agent=OMNI)).entries
    assert [entry.tool for entry in by_agent] == ["set_issue_status", "comment", "get_issue"]
    by_issue = asyncio.run(reader.page(issue="OMNI-2")).entries
    assert [entry.tool for entry in by_issue] == ["comment"]
    by_turn = asyncio.run(reader.page(turn=turn_of(("e1",)))).entries
    assert [entry.tool for entry in by_turn] == ["set_issue_status", "get_issue"]
    assert (
        asyncio.run(reader.page(agent="", issue="", turn="")).entries
        == asyncio.run(reader.page()).entries
    )


def test_paging_is_stable_while_new_actions_arrive(tmp_path: Path) -> None:
    """Reading older pages by `before` neither repeats nor skips while the writer appends."""
    sink = SqliteAuditSink(tmp_path, clock=lambda: NOW)
    reader = AuditReader(tmp_path)
    try:

        async def scenario() -> list[int]:
            """Write, page, write more, then page on.

            Returns:
                Every sequence number read, in page order.
            """
            for index in range(5):
                await sink.record(_event(f"tool-{index}"))
            seen: list[int] = []
            page = await reader.page(limit=2)
            seen.extend(entry.seq for entry in page.entries)
            for index in range(5, 8):
                await sink.record(_event(f"tool-{index}"))
            while page.next_before is not None:
                page = await reader.page(before=page.next_before, limit=2)
                seen.extend(entry.seq for entry in page.entries)
            return seen

        assert asyncio.run(scenario()) == [5, 4, 3, 2, 1]
    finally:
        sink.close()


def test_page_size_is_clamped(tmp_path: Path) -> None:
    """A limit below one reads one action; the maximum is enforced."""
    _record(tmp_path, *(_event(f"tool-{index}") for index in range(3)))
    reader = AuditReader(tmp_path)
    assert len(asyncio.run(reader.page(limit=0)).entries) == 1
    assert len(asyncio.run(reader.page(limit=MAX_PAGE_SIZE + 10)).entries) == 3


def test_since_reads_newer_actions_oldest_first(tmp_path: Path) -> None:
    """Following reads only what was stored after a sequence number, in order."""
    _record(tmp_path, *(_event(f"tool-{index}") for index in range(4)))
    entries = asyncio.run(AuditReader(tmp_path).since(2))
    assert [entry.seq for entry in entries] == [3, 4]


def test_latest_is_each_agents_newest_action(tmp_path: Path) -> None:
    """The latest read holds one entry per SME, its most recent action."""
    _record(
        tmp_path,
        _event("first"),
        replace(_event("car", issue=None), agent_id=CAR),
        _event("second"),
    )
    entries = asyncio.run(AuditReader(tmp_path).latest()).entries
    assert [(entry.agent_id, entry.tool) for entry in entries] == [(CAR, "car"), (OMNI, "second")]


def test_retention_drops_old_actions_on_open_and_hourly(tmp_path: Path) -> None:
    """Rows past the window go when the sink opens and on the next hourly sweep."""
    old = NOW - timedelta(days=31)
    _record(
        tmp_path,
        replace(_event("old"), at=old),
        replace(_event("recent"), at=NOW - timedelta(days=1)),
        now=old,
    )
    sink = SqliteAuditSink(tmp_path, retention=timedelta(days=30), clock=lambda: NOW)
    reader = AuditReader(tmp_path)
    try:
        assert [entry.tool for entry in asyncio.run(reader.page()).entries] == ["recent"]
        asyncio.run(sink.record(replace(_event("later"), at=NOW + timedelta(days=29, hours=1))))
        tools = [entry.tool for entry in asyncio.run(reader.page()).entries]
        assert tools == ["later"]
    finally:
        sink.close()


def test_reads_never_wait_on_a_writer_holding_the_write_lock(tmp_path: Path) -> None:
    """While another connection holds the write lock, a read answers at once."""
    _record(tmp_path, _event("committed"))
    writer = sqlite3.connect(tmp_path / DATABASE_NAME, isolation_level=None, timeout=0)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO audit_events "
            "(at, agent_id, tool, outcome, target, detail, writes, shadow, issue, cause, turn) "
            "VALUES (0, 'project-OMNI', 'uncommitted', 'done', '', '', 0, 0, NULL, '[]', '')"
        )
        started = time.monotonic()
        entries = asyncio.run(AuditReader(tmp_path).page()).entries
        assert time.monotonic() - started < 1
        assert [entry.tool for entry in entries] == ["committed"]
        writer.execute("COMMIT")
    finally:
        writer.close()
    tools = [entry.tool for entry in asyncio.run(AuditReader(tmp_path).page()).entries]
    assert tools == ["uncommitted", "committed"]


def test_the_reader_opens_the_store_read_only(tmp_path: Path) -> None:
    """Reading leaves the store unchanged, so it cannot have written."""
    _record(tmp_path, _event())
    path = tmp_path / DATABASE_NAME
    before = path.read_bytes()
    asyncio.run(AuditReader(tmp_path).page())
    asyncio.run(AuditReader(tmp_path).latest())
    assert path.read_bytes() == before


def test_fan_out_reaches_every_sink_in_order(tmp_path: Path) -> None:
    """Each event reaches the in-memory sink and the store."""
    memory = InMemoryAuditSink()
    stored = SqliteAuditSink(tmp_path, clock=lambda: NOW)
    try:
        asyncio.run(FanOutAuditSink(memory, stored).record(_event()))
    finally:
        stored.close()
    assert [event.tool for event in memory.events] == ["get_issue"]
    assert len(asyncio.run(AuditReader(tmp_path).page()).entries) == 1


@pytest.mark.parametrize("sessions", [True, False])
def test_the_mirror_persists_reads_shadowed_and_mirrored_actions(
    tmp_path: Path, *, sessions: bool
) -> None:
    """Inside the mirror, every action of a turn is stored with the turn's cause."""
    tracker = InMemoryTracker(BOT) if sessions else InMemoryTracker(BOT, capabilities=frozenset())
    stored = SqliteAuditSink(tmp_path, clock=lambda: NOW)
    mirror = TrackerAuditMirror(FanOutAuditSink(InMemoryAuditSink(), stored), tracker)
    wake = Wake(OMNI, (Event("w1", OMNI, WakeReason.MENTION, NOW, issue=ISSUE),))

    async def turn() -> None:
        """Run one turn's worth of actions through the mirror."""
        async with mirror.turn(wake):
            await mirror.record(_event("get_issue", cause=()))
            await mirror.record(
                replace(
                    _event("comment", outcome=AuditOutcome.SHADOWED, writes=True, cause=()),
                    shadow=True,
                )
            )
            await mirror.record(_event("set_issue_status", writes=True, cause=()))
            await mirror.record(_event("merge", outcome=AuditOutcome.DENIED, writes=True, cause=()))

    try:
        asyncio.run(turn())
    finally:
        stored.close()
    entries = asyncio.run(AuditReader(tmp_path).page(turn=turn_of(("w1",)))).entries
    assert [entry.tool for entry in entries] == [
        "merge",
        "set_issue_status",
        "comment",
        "get_issue",
    ]
    assert all(entry.cause == ("w1",) for entry in entries)


def test_retention_defaults_to_thirty_days(tmp_path: Path) -> None:
    """Without the setting the audit trail keeps 30 days."""
    (tmp_path / "config.toml").write_text(CONFIG)
    assert load_config(tmp_path / "config.toml", {}).audit_retention_days == 30
    assert DEFAULT_AUDIT_RETENTION_DAYS == 30


def test_retention_is_configurable(tmp_path: Path) -> None:
    """The file and the environment can each set the retention."""
    path = tmp_path / "config.toml"
    path.write_text("audit_retention_days = 7\n" + CONFIG)
    assert load_config(path, {}).audit_retention_days == 7
    environ = {"OMNISSIAH_AUDIT_RETENTION_DAYS": "90"}
    assert load_config(path, environ).audit_retention_days == 90


@pytest.mark.parametrize("value", ["0", "-3", "1.5", '"soon"'])
def test_rejects_a_retention_that_is_not_a_positive_whole_number(
    tmp_path: Path, value: str
) -> None:
    """Zero, negative, fractional and text retentions are config problems."""
    path = tmp_path / "config.toml"
    path.write_text(f"audit_retention_days = {value}\n" + CONFIG)
    with pytest.raises(ConfigError) as caught:
        load_config(path, {})
    assert any(problem.startswith("audit_retention_days:") for problem in caught.value.problems)
