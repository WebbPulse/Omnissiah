"""Tests for resuming after a restart: stale leases released, wakes requeued, one turn each."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.core import AgentId, LeaseLostError
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.recovery import (
    LocalHolder,
    current_holder,
    parse_holder,
    process_alive,
    recover_after_restart,
    release_stale_leases,
    stale_holder,
)
from omnissiah.local.session_store import LocalSessionStore
from omnissiah.local.supervisor import Supervisor
from tests.fakes import InMemoryRegistryStore, ManualClock
from tests.test_local_supervisor import CONFIG, GatedRuntime, sme, wake

if TYPE_CHECKING:
    from pathlib import Path

    from claude_agent_sdk import SessionKey

pytestmark = [pytest.mark.anyio, pytest.mark.component]

ALPHA = AgentId("alpha")
BETA = AgentId("beta")
TTL = timedelta(minutes=10)
HOST = "build-host"
CRASHED = f"{HOST}:111"
RESTARTED = LocalHolder(HOST, 222)
DEAD = {111}


def alive(pid: int) -> bool:
    """Report every PID alive except the crashed process's.

    Args:
        pid: The process ID.

    Returns:
        False only for a dead PID.
    """
    return pid not in DEAD


def test_parse_holder_reads_host_and_pid() -> None:
    """`host:pid` parses, a host with colons keeps them, and other names do not parse."""
    assert parse_holder("laptop:4242") == LocalHolder("laptop", 4242)
    assert parse_holder("fe80::1:7") == LocalHolder("fe80::1", 7)
    assert parse_holder("test") is None
    assert parse_holder("laptop:x") is None
    assert parse_holder(":12") is None


def test_stale_holder_only_matches_dead_or_own_pids_on_this_host() -> None:
    """A dead PID or this PID on this host is stale; live and other-host holders are not."""
    is_stale = stale_holder(RESTARTED, alive)
    assert is_stale(CRASHED)
    assert is_stale(f"{HOST}:222")
    assert not is_stale(f"{HOST}:333")
    assert not is_stale("other-host:111")
    assert not is_stale("worker")


def test_this_process_is_alive_and_named_as_the_supervisor_names_it() -> None:
    """The probe sees this process, and the default holder parses back to it."""
    import os  # noqa: PLC0415

    assert process_alive(os.getpid())
    assert current_holder().pid == os.getpid()


async def _crash_mid_turn(data_dir: Path, clock: ManualClock) -> str:
    """Leave the lock queue as a process that died mid-turn leaves it.

    Args:
        data_dir: The data directory.
        clock: The queue's clock.

    Returns:
        The crashed lease's fencing token.
    """
    queue = SqliteLockQueue(data_dir, clock=clock)
    await queue.enqueue(wake(ALPHA, "e1"))
    lease = await queue.claim(CRASHED, TTL)
    assert lease is not None
    await queue.enqueue(wake(ALPHA, "e2"))
    queue.close()
    return lease.token


async def test_restart_requeues_the_crashed_wake_with_events_that_arrived_meanwhile(
    tmp_path: Path,
) -> None:
    """Before expiry, recovery returns the dead holder's wake, merged with later events."""
    clock = ManualClock()
    token = await _crash_mid_turn(tmp_path, clock)
    queue = SqliteLockQueue(tmp_path, clock=clock)
    assert await queue.claim(f"{HOST}:222", TTL) is None
    assert await release_stale_leases(queue, RESTARTED, alive) == [ALPHA]
    lease = await queue.claim(f"{HOST}:222", TTL)
    assert lease is not None
    assert {event.event_id for event in lease.wake.events} == {"e1", "e2"}
    assert int(lease.token) > int(token)
    assert await queue.claim(f"{HOST}:222", TTL) is None
    assert await release_stale_leases(queue, LocalHolder(HOST, 999), alive) == []
    queue.close()


async def test_recovery_leaves_live_and_foreign_leases_alone(tmp_path: Path) -> None:
    """A lease held by a running process or another host is not released."""
    clock = ManualClock()
    queue = SqliteLockQueue(tmp_path, clock=clock)
    await queue.enqueue(wake(ALPHA))
    await queue.enqueue(wake(BETA))
    assert await queue.claim(f"{HOST}:333", TTL) is not None
    assert await queue.claim("other-host:111", TTL) is not None
    assert await release_stale_leases(queue, RESTARTED, alive) == []
    assert await queue.claim(f"{HOST}:222", TTL) is None
    queue.close()


async def test_the_crashed_holder_cannot_complete_or_write_after_recovery(
    tmp_path: Path,
) -> None:
    """After the wake is reclaimed, the old lease is lost and its session writes are fenced."""
    clock = ManualClock(datetime.now(UTC))
    token = await _crash_mid_turn(tmp_path, clock)
    sessions = LocalSessionStore(tmp_path)
    await sessions.fence("work-alpha", int(token))
    queue = SqliteLockQueue(tmp_path, clock=clock)
    stale = await queue.snapshot()
    await recover_after_restart(tmp_path, RESTARTED, alive)
    clock.now = datetime.now(UTC)
    lease = await queue.claim(f"{HOST}:222", TTL)
    assert lease is not None
    await sessions.fence("work-alpha", int(lease.token))
    key: SessionKey = {"project_key": "work-alpha", "session_id": "s-1"}
    with pytest.raises(LeaseLostError):
        await sessions.append_fenced(key, [{"type": "user", "uuid": "u1"}], int(token))
    old = replace(lease, token=token, holder=CRASHED)
    with pytest.raises(LeaseLostError):
        await queue.complete(old)
    assert stale[0].holder == CRASHED
    queue.close()


async def test_restarted_supervisor_runs_the_interrupted_wake_exactly_once(
    tmp_path: Path,
) -> None:
    """A reboot mid-turn resumes: recovery requeues the wake and one turn runs it."""
    clock = ManualClock(datetime.now(UTC))
    await _crash_mid_turn(tmp_path, clock)
    await recover_after_restart(tmp_path, RESTARTED, alive)
    await recover_after_restart(tmp_path, RESTARTED, alive)
    clock.now = datetime.now(UTC)
    queue = SqliteLockQueue(tmp_path, clock=clock)
    sessions = LocalSessionStore(tmp_path)
    registry = InMemoryRegistryStore()
    registry.smes[ALPHA] = sme(ALPHA)
    runtime = GatedRuntime()
    config = replace(CONFIG, holder=f"{HOST}:222", idle_interval=timedelta(milliseconds=5))
    supervisor = Supervisor(
        queue=queue,
        registry=registry,
        sessions=sessions,
        runtime=runtime,
        project_key=lambda agent_id: f"work-{agent_id}",
        fenced=sessions,
        config=config,
        clock=clock,
    )
    running = asyncio.create_task(supervisor.run())
    await asyncio.wait_for(runtime.turn_started.wait(), timeout=5)
    for _ in range(20):
        await asyncio.sleep(0.01)
    supervisor.stop()
    await asyncio.wait_for(running, timeout=5)
    assert runtime.started == [ALPHA]
    assert await queue.claim(f"{HOST}:222", TTL) is None
    queue.close()
