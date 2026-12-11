"""Tests for `SqliteLockQueue`: the shared contract, crash survival and fencing tokens.

The contract also runs against the in-memory fake, so the fake and the SQLite queue are
held to the same semantics.
"""

from __future__ import annotations

import itertools
import sqlite3
import threading
from dataclasses import fields
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import anyio
import pytest

from omnissiah.core import (
    Actor,
    ActorKind,
    AgentId,
    Event,
    IssueKey,
    LeaseLostError,
    Wake,
    WakeReason,
    coalesce,
)
from omnissiah.local.lock_queue import DATABASE_NAME, SqliteLockQueue
from tests.fakes import InMemoryLockQueue, ManualClock
from tests.lock_queue_contract import TTL, LockQueueContract, must_claim, wake

UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from omnissiah.core import LockQueue

pytestmark = [pytest.mark.anyio, pytest.mark.component]


class TestInMemoryLockQueueContract(LockQueueContract):
    """The shared `LockQueue` contract, run against the in-memory fake."""

    @pytest.fixture
    def queue_factory(self) -> Callable[[ManualClock], LockQueue]:
        """Make in-memory queues.

        Returns:
            A callable that makes an empty queue on the given clock.
        """
        return InMemoryLockQueue


class TestSqliteLockQueueContract(LockQueueContract):
    """The shared `LockQueue` contract, run against `SqliteLockQueue`."""

    @pytest.fixture
    def queue_factory(self, tmp_path: Path) -> Iterator[Callable[[ManualClock], LockQueue]]:
        """Make SQLite queues, each in its own fresh data directory.

        Args:
            tmp_path: The test's temporary directory.

        Yields:
            A callable that makes an empty queue on the given clock.
        """
        counter = itertools.count()
        opened: list[SqliteLockQueue] = []

        def make(clock: ManualClock) -> LockQueue:
            """Open a queue in a new directory.

            Args:
                clock: The clock the queue reads.

            Returns:
                The queue.
            """
            queue = SqliteLockQueue(tmp_path / str(next(counter)), clock=clock)
            opened.append(queue)
            return queue

        yield make
        for queue in opened:
            queue.close()


@pytest.fixture
def clock() -> ManualClock:
    """Make a fresh manual clock.

    Returns:
        A clock at the fakes' epoch.
    """
    return ManualClock()


@pytest.fixture
def open_queue(tmp_path: Path, clock: ManualClock) -> Iterator[Callable[[], SqliteLockQueue]]:
    """Open queues that all share one data directory, as separate processes would.

    Args:
        tmp_path: The shared data directory.
        clock: The clock every queue reads.

    Yields:
        A callable that opens another queue on the same database.
    """
    opened: list[SqliteLockQueue] = []

    def make() -> SqliteLockQueue:
        """Open a queue on the shared database.

        Returns:
            The queue.
        """
        queue = SqliteLockQueue(tmp_path, clock=clock)
        opened.append(queue)
        return queue

    yield make
    for queue in opened:
        queue.close()


async def test_database_runs_in_wal_mode(open_queue: Callable[[], SqliteLockQueue]) -> None:
    """The database file is in WAL mode so readers never block the writer."""
    queue = open_queue()
    connection = sqlite3.connect(queue.path)
    try:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    finally:
        connection.close()
    assert queue.path.name == DATABASE_NAME


async def test_queued_events_survive_a_crashed_process(
    open_queue: Callable[[], SqliteLockQueue], clock: ManualClock
) -> None:
    """A new process sees the dead holder's lease until it expires, then its wake."""
    crashed = open_queue()
    await crashed.enqueue(wake(clock, "a", "1"))
    await crashed.enqueue(wake(clock, "b", "1"), not_before=clock() + TTL * 2)
    stale = await must_claim(crashed, "dead")
    await crashed.enqueue(wake(clock, "a", "2"))
    crashed.close()

    restarted = open_queue()
    assert await restarted.claim("w2", TTL) is None
    clock.advance(TTL)
    fresh = await must_claim(restarted, "w2")
    assert fresh.agent_id == AgentId("a")
    assert [event.event_id for event in fresh.wake.events] == ["1", "2"]
    with pytest.raises(LeaseLostError):
        await restarted.complete(stale)
    await restarted.complete(fresh)
    clock.advance(TTL)
    assert (await must_claim(restarted, "w3")).agent_id == AgentId("b")


async def test_queues_sharing_a_database_lease_each_agent_once(
    open_queue: Callable[[], SqliteLockQueue], clock: ManualClock
) -> None:
    """Racing claims from several queues on one file never lease an agent twice."""
    queues = [open_queue() for _ in range(4)]
    for agent in ("a", "b"):
        await queues[0].enqueue(wake(clock, agent, "1"))
    won: list[AgentId] = []

    async def claim(queue: SqliteLockQueue, holder: str) -> None:
        """Claim once and record the agent won, if any.

        Args:
            queue: The queue to claim from.
            holder: Who is claiming.
        """
        lease = await queue.claim(holder, TTL)
        if lease is not None:
            won.append(lease.agent_id)

    async with anyio.create_task_group() as group:
        for index, queue in enumerate(queues * 3):
            group.start_soon(claim, queue, f"w{index}")
    assert sorted(won) == [AgentId("a"), AgentId("b")]


async def test_fencing_tokens_increase_across_restarts(
    open_queue: Callable[[], SqliteLockQueue], clock: ManualClock
) -> None:
    """Every lease's token is larger than any issued before, even after reopening."""
    tokens: list[int] = []
    for _ in range(3):
        queue = open_queue()
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        tokens.append(int(lease.token))
        await queue.complete(lease)
        queue.close()
    assert tokens == sorted(set(tokens))


async def test_events_round_trip_through_storage(
    open_queue: Callable[[], SqliteLockQueue],
) -> None:
    """Every event field, set away from its default, comes back from the database unchanged."""
    queue = open_queue()
    event = Event(
        event_id="e-1",
        agent_id=AgentId("a"),
        reason=WakeReason.PR_REVIEW,
        occurred_at=datetime(2026, 12, 8, 9, 30, 15, 123456, tzinfo=UTC),
        subject="Please rebase",
        actor=Actor("u-1", "tyler", ActorKind.HUMAN),
        issue=IssueKey("OMNI-40"),
        pull_request=42,
        agent_session_id="session-9",
        source="github:WebbPulse/omnissiah",
    )
    defaults = Event("e-0", AgentId("z"), WakeReason.COMMENT, UNIX_EPOCH)
    assert all(
        getattr(event, field.name) != getattr(defaults, field.name) for field in fields(Event)
    )
    bare = Event("e-2", AgentId("a"), WakeReason.TIMED_REWAKE, event.occurred_at)
    await queue.enqueue(Wake(AgentId("a"), (event, bare)))
    lease = await must_claim(queue)
    assert lease.wake == coalesce([event, bare])[0]
    assert set(lease.wake.events) == {event, bare}


def test_creates_the_data_directory(tmp_path: Path) -> None:
    """Opening a queue creates a missing data directory."""
    queue = SqliteLockQueue(tmp_path / "nested" / "data")
    try:
        assert (tmp_path / "nested" / "data" / DATABASE_NAME).exists()
    finally:
        queue.close()


async def test_queue_opens_while_another_connection_creates_the_database(tmp_path: Path) -> None:
    """A first open that races another writer on a fresh database waits instead of failing."""
    other = sqlite3.connect(tmp_path / DATABASE_NAME, isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.2, lambda: other.execute("COMMIT"))
    release.start()
    try:
        queue = SqliteLockQueue(tmp_path)
    finally:
        release.join()
        other.close()
    assert await queue.snapshot() == []
    queue.close()


async def test_release_stale_requeues_only_the_holders_it_is_told_are_stale(
    tmp_path: Path,
) -> None:
    """Leases whose holder is stale go back to pending at once; the rest stay leased."""
    clock = ManualClock()
    queue = SqliteLockQueue(tmp_path, clock=clock)
    await queue.enqueue(wake(clock, "a", "e1"))
    await queue.enqueue(wake(clock, "b", "e2"))
    first = await must_claim(queue, "dead")
    await must_claim(queue, "live")
    assert await queue.release_stale(lambda holder: holder == "dead") == [first.wake.agent_id]
    again = await must_claim(queue, "w1")
    assert again.wake.agent_id == first.wake.agent_id
    assert int(again.token) > int(first.token)
    assert await queue.claim("w1", TTL) is None
    assert await queue.release_stale(lambda _holder: False) == []
    queue.close()
