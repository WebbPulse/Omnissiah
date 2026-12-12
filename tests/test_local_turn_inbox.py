"""Tests for delivering events into a running turn: `SqliteLockQueue.absorb` and `LeaseInbox`."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from omnissiah.core import AgentId, LeaseLostError
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.turn_inbox import LeaseInbox
from tests.fakes import ManualClock
from tests.lock_queue_contract import TTL, must_claim, wake

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from omnissiah.core import Lease, Wake

pytestmark = [pytest.mark.anyio, pytest.mark.component]

ALPHA = AgentId("a")


@pytest.fixture
def clock() -> ManualClock:
    """Make a fresh manual clock.

    Returns:
        A clock at the fakes' epoch.
    """
    return ManualClock()


@pytest.fixture
def queue(tmp_path: Path, clock: ManualClock) -> Iterator[SqliteLockQueue]:
    """Open a queue in a fresh data directory.

    Args:
        tmp_path: The data directory.
        clock: The clock the queue reads.

    Yields:
        The queue.
    """
    opened = SqliteLockQueue(tmp_path, clock=clock)
    yield opened
    opened.close()


def ids(wake_or_none: Wake | None) -> list[str]:
    """List a wake's event IDs.

    Args:
        wake_or_none: The wake, or None.

    Returns:
        The IDs in order, or none for no wake.
    """
    return [] if wake_or_none is None else [event.event_id for event in wake_or_none.events]


class BrokenQueue:
    """A queue whose every absorb fails."""

    async def absorb(self, lease: Lease) -> Wake | None:
        """Fail to read the queue.

        Args:
            lease: The live lease.

        Raises:
            RuntimeError: Always.
        """
        msg = f"queue unavailable for {lease.agent_id}"
        raise RuntimeError(msg)


async def test_absorbed_events_are_dropped_when_the_turn_completes(
    queue: SqliteLockQueue, clock: ManualClock
) -> None:
    """Events enqueued mid-turn move under the lease once, and completing drops them."""
    await queue.enqueue(wake(clock, "a", "1"))
    lease = await must_claim(queue)
    await queue.enqueue(wake(clock, "a", "2", "3"))
    assert ids(await queue.absorb(lease)) == ["2", "3"]
    assert await queue.absorb(lease) is None
    await queue.complete(lease)
    clock.advance(TTL * 2)
    assert await queue.claim("w2", TTL) is None


async def test_absorbed_events_return_with_a_released_lease(
    queue: SqliteLockQueue, clock: ManualClock
) -> None:
    """A released turn gives its absorbed events back with its wake, so nothing is lost."""
    await queue.enqueue(wake(clock, "a", "1"))
    lease = await must_claim(queue)
    await queue.enqueue(wake(clock, "a", "2"))
    assert ids(await queue.absorb(lease)) == ["2"]
    await queue.release(lease)
    again = await must_claim(queue, "w2")
    assert ids(again.wake) == ["1", "2"]


async def test_absorbed_events_return_when_the_lease_expires(
    queue: SqliteLockQueue, clock: ManualClock
) -> None:
    """A turn whose lease runs out leaves its absorbed events for the next claim."""
    await queue.enqueue(wake(clock, "a", "1"))
    lease = await must_claim(queue)
    await queue.enqueue(wake(clock, "a", "2"))
    assert ids(await queue.absorb(lease)) == ["2"]
    clock.advance(TTL)
    again = await must_claim(queue, "w2")
    assert ids(again.wake) == ["1", "2"]


async def test_a_deferred_wake_keeps_its_time(queue: SqliteLockQueue, clock: ManualClock) -> None:
    """Events that may not be claimed yet are not taken into the running turn."""
    await queue.enqueue(wake(clock, "a", "1"))
    lease = await must_claim(queue)
    await queue.enqueue(wake(clock, "a", "2"), not_before=clock() + TTL * 2)
    assert await queue.absorb(lease) is None
    await queue.complete(lease)
    assert await queue.claim("w2", TTL) is None
    clock.advance(TTL * 2)
    assert ids((await must_claim(queue, "w2")).wake) == ["2"]


async def test_an_event_the_turn_already_holds_is_not_handed_out_again(
    queue: SqliteLockQueue, clock: ManualClock
) -> None:
    """A duplicate of the wake's own event merges into the lease without being delivered."""
    await queue.enqueue(wake(clock, "a", "1"))
    lease = await must_claim(queue)
    await queue.enqueue(wake(clock, "a", "1"))
    assert await queue.absorb(lease) is None
    await queue.complete(lease)
    clock.advance(TTL * 2)
    assert await queue.claim("w2", TTL) is None


async def test_other_agents_events_stay_queued(queue: SqliteLockQueue, clock: ManualClock) -> None:
    """Only the leased agent's events are taken."""
    await queue.enqueue(wake(clock, "a", "1"))
    lease = await must_claim(queue)
    await queue.enqueue(wake(clock, "b", "1"))
    assert await queue.absorb(lease) is None
    other = await must_claim(queue, "w2")
    assert other.agent_id == AgentId("b")


async def test_a_lost_lease_takes_nothing(queue: SqliteLockQueue, clock: ManualClock) -> None:
    """Absorbing on an expired lease fails and leaves the events queued."""
    await queue.enqueue(wake(clock, "a", "1"))
    lease = await must_claim(queue)
    await queue.enqueue(wake(clock, "a", "2"))
    clock.advance(TTL)
    with pytest.raises(LeaseLostError):
        await queue.absorb(lease)
    assert ids((await must_claim(queue, "w2")).wake) == ["1", "2"]


async def test_inbox_delivers_only_while_the_turn_holds_its_lease(
    queue: SqliteLockQueue, clock: ManualClock
) -> None:
    """Events reach the turn only inside its hold; outside it they wait for a claim."""
    inbox = LeaseInbox(queue)
    await queue.enqueue(wake(clock, "a", "1"))
    lease = await must_claim(queue)
    await queue.enqueue(wake(clock, "a", "2"))
    assert await inbox.take(ALPHA) is None
    with inbox.hold(ALPHA, lambda: lease):
        assert ids(await inbox.take(ALPHA)) == ["2"]
        assert await inbox.take(ALPHA) is None
        await queue.enqueue(wake(clock, "a", "3"))
    assert await inbox.take(ALPHA) is None
    await queue.complete(lease)
    assert ids((await must_claim(queue, "w2")).wake) == ["3"]


async def test_inbox_lets_go_of_a_lost_lease(queue: SqliteLockQueue, clock: ManualClock) -> None:
    """After the lease is lost the inbox hands out nothing and the events stay queued."""
    inbox = LeaseInbox(queue)
    await queue.enqueue(wake(clock, "a", "1"))
    lease = await must_claim(queue)
    with inbox.hold(ALPHA, lambda: lease):
        await queue.enqueue(wake(clock, "a", "2"))
        clock.advance(TTL)
        assert await inbox.take(ALPHA) is None
        fresh = await must_claim(queue, "w2")
        assert await inbox.take(ALPHA) is None
    assert ids(fresh.wake) == ["1", "2"]


async def test_inbox_reads_the_renewed_lease(queue: SqliteLockQueue, clock: ManualClock) -> None:
    """The hold reads the turn's current lease, so a renewal keeps delivery going."""
    inbox = LeaseInbox(queue)
    await queue.enqueue(wake(clock, "a", "1"))
    current = [await must_claim(queue)]
    with inbox.hold(ALPHA, lambda: current[-1]):
        clock.advance(TTL / 2)
        current.append(await queue.renew(current[-1], TTL))
        clock.advance(TTL * 3 / 4)
        await queue.enqueue(wake(clock, "a", "2"))
        assert ids(await inbox.take(ALPHA)) == ["2"]


async def test_inbox_stops_after_its_take_limit(
    queue: SqliteLockQueue, clock: ManualClock
) -> None:
    """Past the limit, later events wait for the next wake."""
    inbox = LeaseInbox(queue, max_takes=1)
    await queue.enqueue(wake(clock, "a", "1"))
    lease = await must_claim(queue)
    with inbox.hold(ALPHA, lambda: lease):
        await queue.enqueue(wake(clock, "a", "2"))
        assert ids(await inbox.take(ALPHA)) == ["2"]
        await queue.enqueue(wake(clock, "a", "3"))
        assert await inbox.take(ALPHA) is None
    await queue.complete(lease)
    assert ids((await must_claim(queue, "w2")).wake) == ["3"]


async def test_inbox_survives_a_failing_queue(queue: SqliteLockQueue, clock: ManualClock) -> None:
    """A queue error hands out nothing rather than failing the turn."""
    inbox = LeaseInbox(BrokenQueue())
    await queue.enqueue(wake(clock, "a", "1"))
    lease = await must_claim(queue)
    with inbox.hold(ALPHA, lambda: lease):
        assert await inbox.take(ALPHA) is None
