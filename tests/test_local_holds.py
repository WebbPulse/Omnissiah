"""Tests for recording, reading and clearing why an SME's pending wake is held."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.core.models import AgentId, Event, TurnOutcome, TurnResult, Wake, WakeReason
from omnissiah.core.rewake import Rewake
from omnissiah.local.holds import HeldWake, Hold, HoldKind, record_hold
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.supervisor import Supervisor
from tests.fakes import EPOCH, InMemoryRegistryStore, InMemorySessionStore, ManualClock
from tests.test_local_supervisor import (
    ALPHA,
    CONFIG,
    FlakyQueue,
    GatedRuntime,
    Harness,
    VirtualTime,
    sme,
    wake,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.anyio, pytest.mark.component]

CORE: Final = AgentId("project-OMNI")
WEB: Final = AgentId("project-WEB")
NOW: Final = datetime(2026, 12, 8, 12, tzinfo=UTC)


@dataclass
class RecordingHolds:
    """Keeps every hold it is given.

    Attributes:
        holds: The agent, time and reason of each hold, in order.
        fail: Whether to raise instead of recording.
    """

    holds: list[tuple[AgentId, datetime, Hold]] = field(
        default_factory=list[tuple[AgentId, datetime, Hold]]
    )
    fail: bool = False

    async def record_hold(self, agent_id: AgentId, until: datetime, hold: Hold) -> None:
        """Record a hold, or raise if told to.

        Args:
            agent_id: The agent.
            until: When the wake may run.
            hold: Why.

        Raises:
            RuntimeError: If `fail` is set.
        """
        if self.fail:
            msg = "store unavailable"
            raise RuntimeError(msg)
        self.holds.append((agent_id, until, hold))


def _comment(agent_id: AgentId, event_id: str) -> Wake:
    """Build a wake of one comment event.

    Args:
        agent_id: The agent.
        event_id: The event's ID.

    Returns:
        The wake.
    """
    event = Event(
        event_id=event_id,
        agent_id=agent_id,
        reason=WakeReason.COMMENT,
        occurred_at=NOW,
        subject="OMNI-1",
    )
    return Wake(agent_id=agent_id, events=(event,))


def _queue(tmp_path: Path) -> tuple[SqliteLockQueue, ManualClock]:
    """Open a lock queue on a test clock set to `NOW`.

    Args:
        tmp_path: The data directory.

    Returns:
        The queue and its clock.
    """
    clock = ManualClock(NOW)
    return SqliteLockQueue(tmp_path, clock=clock), clock


def test_a_hold_describes_its_kind_attempt_and_detail() -> None:
    """A hold reads as its label, then its attempt, then its detail."""
    assert Hold(HoldKind.REWAKE).describe() == "scheduled re-wake"
    assert Hold(HoldKind.FAILURE_BACKOFF, attempt=3).describe() == "failure backoff (attempt 3)"
    assert Hold(HoldKind.BUDGET, detail="daily budget").describe() == "budget: daily budget"


async def test_record_hold_skips_a_missing_recorder_time_or_reason() -> None:
    """Nothing is recorded without a recorder, a time and a reason."""
    recorder = RecordingHolds()
    hold = Hold(HoldKind.RATE_LIMIT)
    await record_hold(None, CORE, NOW, hold)
    await record_hold(recorder, CORE, None, hold)
    await record_hold(recorder, CORE, NOW, None)
    assert recorder.holds == []
    await record_hold(recorder, CORE, NOW, hold)
    assert recorder.holds == [(CORE, NOW, hold)]


async def test_record_hold_logs_a_failing_recorder(caplog: pytest.LogCaptureFixture) -> None:
    """A recorder that raises is logged, not raised."""
    with caplog.at_level(logging.ERROR):
        await record_hold(RecordingHolds(fail=True), CORE, NOW, Hold(HoldKind.AUTH_RETRY))
    assert "could not record why a wake is held" in caplog.text


async def test_held_reports_the_recorded_reason_and_pending_count(tmp_path: Path) -> None:
    """A recorded reason describes the wake while its time is still the wake's."""
    queue, _ = _queue(tmp_path)
    until = NOW + timedelta(minutes=4)
    await queue.enqueue(_comment(CORE, "e1"), not_before=until)
    await queue.enqueue(_comment(CORE, "e2"))
    hold = Hold(HoldKind.FAILURE_BACKOFF, attempt=2)
    await queue.record_hold(CORE, until, hold)
    assert await queue.held() == [HeldWake(CORE, until, 2, hold)]


async def test_held_falls_back_to_rewake_or_deferred(tmp_path: Path) -> None:
    """Without a matching reason, a re-wake-only wake is a re-wake and anything else deferred."""
    queue, _ = _queue(tmp_path)
    due = NOW + timedelta(hours=1)
    await queue.enqueue(Rewake(CORE, due, "check CI").wake, not_before=due)
    later = NOW + timedelta(minutes=10)
    await queue.enqueue(_comment(WEB, "e3"), not_before=later)
    await queue.record_hold(WEB, NOW + timedelta(minutes=5), Hold(HoldKind.RATE_LIMIT))
    held = await queue.held()
    assert [(item.agent_id, item.hold.kind) for item in held] == [
        (CORE, HoldKind.REWAKE),
        (WEB, HoldKind.DEFERRED),
    ]
    assert held[1].not_before == later


async def test_held_skips_wakes_already_claimable(tmp_path: Path) -> None:
    """A wake whose time has come is not held."""
    queue, clock = _queue(tmp_path)
    until = NOW + timedelta(minutes=1)
    await queue.enqueue(_comment(CORE, "e1"), not_before=until)
    clock.advance(timedelta(minutes=2))
    assert await queue.held() == []


async def test_clear_hold_makes_the_wake_claimable_now(tmp_path: Path) -> None:
    """Clearing a hold returns the old time, forgets the reason and frees the wake."""
    queue, _ = _queue(tmp_path)
    until = NOW + timedelta(minutes=30)
    await queue.enqueue(_comment(CORE, "e1"), not_before=until)
    await queue.record_hold(CORE, until, Hold(HoldKind.AUTH_RETRY))
    assert await queue.claim("test", timedelta(minutes=1)) is None
    assert await queue.clear_hold(CORE) == until
    assert await queue.held() == []
    lease = await queue.claim("test", timedelta(minutes=1))
    assert lease is not None
    assert lease.agent_id == CORE
    assert await queue.clear_hold(CORE) is None
    assert await queue.clear_hold(WEB) is None


def _harness(runtime: GatedRuntime, holds: RecordingHolds) -> Harness:
    """Wire a supervisor that records holds to the supervisor tests' fakes.

    Args:
        runtime: The runtime.
        holds: Where holds are recorded.

    Returns:
        The harness.
    """
    clock = ManualClock()
    time = VirtualTime(clock)
    queue = FlakyQueue(clock)
    registry = InMemoryRegistryStore()
    registry.smes[ALPHA] = sme(ALPHA)
    supervisor = Supervisor(
        queue=queue,
        registry=registry,
        sessions=InMemorySessionStore(clock),
        runtime=runtime,
        project_key=lambda agent_id: f"work-{agent_id}",
        pollers=(),
        config=replace(CONFIG, idle_interval=CONFIG.failure_retry),
        holds=holds,
        clock=clock,
        sleep=time.sleep,
    )
    return Harness(clock, time, queue, registry, runtime, supervisor)


async def test_the_supervisor_records_a_failure_backoff_with_its_attempt() -> None:
    """A failed turn's release records a failure backoff on its first attempt."""
    runtime = GatedRuntime(
        outcomes={ALPHA: TurnResult(ALPHA, TurnOutcome.FAILED, None, 0, notes=("sdk error",))}
    )
    holds = RecordingHolds()
    h = _harness(runtime, holds)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert holds.holds == [
        (ALPHA, EPOCH + CONFIG.failure_retry, Hold(HoldKind.FAILURE_BACKOFF, attempt=1))
    ]
    await h.shutdown()


async def test_the_supervisor_records_an_auth_retry() -> None:
    """A turn that failed to authenticate records an auth retry."""
    runtime = GatedRuntime(outcomes={ALPHA: TurnResult(ALPHA, TurnOutcome.AUTH_FAILED, None, 0)})
    holds = RecordingHolds()
    h = _harness(runtime, holds)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert holds.holds == [(ALPHA, EPOCH + CONFIG.auth_retry, Hold(HoldKind.AUTH_RETRY))]
    await h.shutdown()
