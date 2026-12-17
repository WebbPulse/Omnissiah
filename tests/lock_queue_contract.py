"""The behavioural contract every Omnissiah `LockQueue` must meet, as a reusable test base.

A queue's test module subclasses `LockQueueContract` and provides a `queue_factory` fixture
that returns a callable making a fresh, empty queue driven by the given `ManualClock`. The
contract pins down the semantics that both the local and the cloud backends share: one live
lease per agent, merged and deduplicated pending wakes, lease expiry and reclaim, renewal,
release with `retry_at`, and `not_before`.
"""

from __future__ import annotations

import asyncio
import itertools
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING

import anyio
import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    precondition,
    rule,
    run_state_machine_as_test,
)

from omnissiah.core import (
    AgentId,
    Event,
    Lease,
    LeaseLostError,
    Rewake,
    Wake,
    WakeReason,
    lease_fence,
)
from tests.fakes import ManualClock

if TYPE_CHECKING:
    from collections.abc import Callable

    from omnissiah.core import LockQueue

    QueueFactory = Callable[[ManualClock], LockQueue]

TTL = timedelta(minutes=5)
SECOND = timedelta(seconds=1)
AGENTS = ("a", "b", "c")
HOLDERS = ("w1", "w2")
STEPS = (timedelta(seconds=61), timedelta(minutes=7))


def wake(
    clock: ManualClock,
    agent: str,
    *event_ids: str,
    subject: str = "",
    reason: WakeReason = WakeReason.COMMENT,
) -> Wake:
    """Build a wake whose events are stamped with the clock's current time.

    Args:
        clock: The clock to stamp the events with.
        agent: The agent to wake.
        *event_ids: The IDs of the wake's events.
        subject: The subject every event carries.
        reason: The reason every event carries.

    Returns:
        The wake.
    """
    events = tuple(
        Event(event_id, AgentId(agent), reason, clock(), subject=subject) for event_id in event_ids
    )
    return Wake(AgentId(agent), events)


def rewake(clock: ManualClock, agent: str, *event_ids: str) -> Wake:
    """Build a wake of timed re-wakes stamped with the clock's current time.

    Args:
        clock: The clock to stamp the events with.
        agent: The agent to wake.
        *event_ids: The IDs of the wake's events.

    Returns:
        The wake.
    """
    return wake(clock, agent, *event_ids, reason=WakeReason.TIMED_REWAKE)


def ids(lease: Lease) -> list[str]:
    """List the event IDs of a lease's wake.

    Args:
        lease: The lease.

    Returns:
        The event IDs, in the wake's order.
    """
    return [event.event_id for event in lease.wake.events]


async def must_claim(queue: LockQueue, holder: str = "w1") -> Lease:
    """Claim a wake, failing the test if nothing is claimable.

    Args:
        queue: The queue.
        holder: Who is claiming.

    Returns:
        The lease.
    """
    lease = await queue.claim(holder, TTL)
    assert lease is not None
    return lease


def lock_queue_machine(factory: QueueFactory) -> type[RuleBasedStateMachine]:
    """Build a state machine that drives a fresh queue against a model of its pending events.

    The model tracks, per agent, the events no lease holds and the live lease, if any. Clock
    steps never land exactly on a lease's expiry, so the model needs no boundary rule.

    Args:
        factory: Makes an empty queue on a given clock.

    Returns:
        The state machine class.
    """

    class LockQueueMachine(RuleBasedStateMachine):
        """Random enqueues, claims, renewals, completions, releases and clock steps."""

        def __init__(self) -> None:
            """Open a fresh queue with an empty model."""
            super().__init__()
            self.runner = asyncio.Runner()
            self.clock = ManualClock()
            self.queue = factory(self.clock)
            self.event_ids = itertools.count()
            self.pending: dict[str, set[str]] = {agent: set() for agent in AGENTS}
            self.live: dict[str, Lease] = {}
            self.ended: list[Lease] = []

        def teardown(self) -> None:
            """Close the event loop."""
            self.runner.close()

        @rule(agent=st.sampled_from(AGENTS))
        def enqueue(self, agent: str) -> None:
            """Enqueue a one-event wake with a never-seen event ID.

            Args:
                agent: The agent to wake.
            """
            event_id = f"e{next(self.event_ids)}"
            self.runner.run(self.queue.enqueue(wake(self.clock, agent, event_id)))
            self.pending[agent].add(event_id)

        @rule(holder=st.sampled_from(HOLDERS))
        def claim(self, holder: str) -> None:
            """Claim, and check the lease holds exactly the agent's unheld events.

            Args:
                holder: Who is claiming.
            """
            lease = self.runner.run(self.queue.claim(holder, TTL))
            claimable = {agent for agent, events in self.pending.items() if events} - set(self.live)
            if lease is None:
                assert not claimable
                return
            assert lease.agent_id in claimable
            assert set(ids(lease)) == self.pending[lease.agent_id]
            self.pending[lease.agent_id] = set()
            self.live[lease.agent_id] = lease

        @precondition(lambda self: bool(self.live))
        @rule(data=st.data())
        def renew(self, data: st.DataObject) -> None:
            """Renew a live lease, which stays the agent's only lease.

            Args:
                data: Draws which lease to renew.
            """
            agent = data.draw(st.sampled_from(sorted(self.live)))
            renewed = self.runner.run(self.queue.renew(self.live[agent], TTL))
            assert renewed.agent_id == agent
            assert renewed.expires_at == self.clock() + TTL
            self.live[agent] = renewed

        @precondition(lambda self: bool(self.live))
        @rule(data=st.data())
        def complete(self, data: st.DataObject) -> None:
            """Complete a live lease, which handles its events.

            Args:
                data: Draws which lease to complete.
            """
            lease = self.live.pop(data.draw(st.sampled_from(sorted(self.live))))
            self.runner.run(self.queue.complete(lease))
            self.ended.append(lease)

        @precondition(lambda self: bool(self.live))
        @rule(data=st.data())
        def release(self, data: st.DataObject) -> None:
            """Release a live lease, which returns its events to the queue.

            Args:
                data: Draws which lease to release.
            """
            lease = self.live.pop(data.draw(st.sampled_from(sorted(self.live))))
            self.runner.run(self.queue.release(lease))
            self.pending[lease.agent_id] |= set(ids(lease))
            self.ended.append(lease)

        @rule(step=st.sampled_from(STEPS))
        def advance(self, step: timedelta) -> None:
            """Move the clock, expiring leases past their time, whose events go back.

            Args:
                step: How far to move the clock.
            """
            self.clock.advance(step)
            for agent, lease in list(self.live.items()):
                if self.clock() >= lease.expires_at:
                    del self.live[agent]
                    self.pending[agent] |= set(ids(lease))
                    self.ended.append(lease)

        @precondition(lambda self: bool(self.ended))
        @rule(data=st.data())
        def stale_holder_is_fenced(self, data: st.DataObject) -> None:
            """An ended or expired lease can be neither renewed nor completed.

            Args:
                data: Draws which ended lease to try.
            """
            lease = data.draw(st.sampled_from(self.ended))
            with pytest.raises(LeaseLostError):
                self.runner.run(self.queue.renew(lease, TTL))
            with pytest.raises(LeaseLostError):
                self.runner.run(self.queue.complete(lease))

    return LockQueueMachine


@pytest.mark.anyio
class LockQueueContract:
    """Contract tests shared by every `LockQueue`; subclass it and add `queue_factory`."""

    @pytest.fixture
    def clock(self) -> ManualClock:
        """Make a fresh manual clock.

        Returns:
            A clock at the fakes' epoch.
        """
        return ManualClock()

    @pytest.fixture
    def queue(self, queue_factory: QueueFactory, clock: ManualClock) -> LockQueue:
        """Make an empty queue on the test's clock.

        Args:
            queue_factory: Makes queues.
            clock: The test's clock.

        Returns:
            The queue.
        """
        return queue_factory(clock)

    async def test_empty_queue_has_nothing_to_claim(self, queue: LockQueue) -> None:
        """Claiming from an empty queue returns None."""
        assert await queue.claim("w1", TTL) is None

    async def test_claim_returns_the_wake_holder_and_expiry(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """A claim leases the enqueued wake to the holder until now plus the TTL."""
        queued = wake(clock, "a", "1", subject="hello")
        await queue.enqueue(queued)
        lease = await must_claim(queue, "w1")
        assert lease.agent_id == AgentId("a")
        assert lease.wake == queued
        assert lease.holder == "w1"
        assert lease.expires_at == clock() + TTL

    async def test_one_holder_per_agent(self, queue: LockQueue, clock: ManualClock) -> None:
        """A leased agent is not claimed again, even with a new wake pending."""
        await queue.enqueue(wake(clock, "a", "1"))
        await must_claim(queue, "w1")
        await queue.enqueue(wake(clock, "a", "2"))
        assert await queue.claim("w2", TTL) is None

    async def test_different_agents_are_leased_in_parallel(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """Each agent can hold its own lease at the same time."""
        await queue.enqueue(wake(clock, "a", "1"))
        await queue.enqueue(wake(clock, "b", "1"))
        first = await must_claim(queue, "w1")
        second = await must_claim(queue, "w2")
        assert {first.agent_id, second.agent_id} == {AgentId("a"), AgentId("b")}
        assert first.token != second.token

    async def test_concurrent_claims_lease_each_agent_once(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """Claims racing for three agents yield exactly one lease per agent."""
        for agent in ("a", "b", "c"):
            await queue.enqueue(wake(clock, agent, "1"))
        leases: list[Lease | None] = []

        async def claim(holder: str) -> None:
            """Claim once and record the result.

            Args:
                holder: Who is claiming.
            """
            leases.append(await queue.claim(holder, TTL))

        async with anyio.create_task_group() as group:
            for index in range(10):
                group.start_soon(claim, f"w{index}")
        won = [lease.agent_id for lease in leases if lease is not None]
        assert sorted(won) == [AgentId("a"), AgentId("b"), AgentId("c")]

    async def test_claims_oldest_wake_first_then_by_agent(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """Wakes are claimed by earliest event, ties broken by agent ID."""
        await queue.enqueue(wake(clock, "c", "1"))
        clock.advance(SECOND)
        await queue.enqueue(wake(clock, "b", "1"))
        await queue.enqueue(wake(clock, "a", "1"))
        order = [(await must_claim(queue)).agent_id for _ in range(3)]
        assert order == [AgentId("c"), AgentId("a"), AgentId("b")]

    async def test_pending_wakes_merge_and_keep_the_first_duplicate(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """Wakes for a pending agent merge into one, keeping the first copy of each event."""
        await queue.enqueue(wake(clock, "a", "1", subject="first"))
        clock.advance(SECOND)
        await queue.enqueue(wake(clock, "a", "1", "2", subject="second"))
        lease = await must_claim(queue)
        assert ids(lease) == ["1", "2"]
        assert lease.wake.events[0].subject == "first"
        assert await queue.claim("w2", TTL) is None

    async def test_a_more_specific_duplicate_replaces_the_pending_event(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """A mention seen after a comment with the same key wins, but not the other way."""
        await queue.enqueue(wake(clock, "a", "1", subject="comment"))
        await queue.enqueue(wake(clock, "a", "1", subject="mention", reason=WakeReason.MENTION))
        await queue.enqueue(wake(clock, "a", "1", subject="again"))
        lease = await must_claim(queue)
        assert [(e.reason, e.subject) for e in lease.wake.events] == [
            (WakeReason.MENTION, "mention")
        ]

    async def test_a_returned_wake_keeps_the_more_specific_duplicate(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """A released mention outranks a comment with the same key that arrived meanwhile."""
        await queue.enqueue(wake(clock, "a", "1", reason=WakeReason.MENTION))
        lease = await must_claim(queue)
        await queue.enqueue(wake(clock, "a", "1", "2"))
        await queue.release(lease)
        again = await must_claim(queue)
        assert [(e.event_id, e.reason) for e in again.wake.events] == [
            ("1", WakeReason.MENTION),
            ("2", WakeReason.COMMENT),
        ]

    async def test_complete_keeps_wakes_enqueued_during_the_lease(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """Completing drops the handled wake but keeps what arrived meanwhile."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        await queue.enqueue(wake(clock, "a", "2"))
        await queue.enqueue(wake(clock, "a", "3"))
        await queue.complete(lease)
        assert ids(await must_claim(queue)) == ["2", "3"]

    async def test_complete_with_nothing_pending_empties_the_queue(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """A completed wake is gone for good."""
        await queue.enqueue(wake(clock, "a", "1"))
        await queue.complete(await must_claim(queue))
        clock.advance(TTL * 2)
        assert await queue.claim("w1", TTL) is None

    async def test_an_event_handled_under_a_lease_can_arrive_again(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """An event re-enqueued while its lease is live is pending after completion."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        await queue.enqueue(wake(clock, "a", "1"))
        await queue.complete(lease)
        assert ids(await must_claim(queue)) == ["1"]

    async def test_lease_is_live_until_just_before_expiry(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """Before the TTL runs out the lease holds and renews."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        clock.advance(TTL - SECOND)
        assert await queue.claim("w2", TTL) is None
        await queue.renew(lease, TTL)

    async def test_expired_lease_is_reclaimed_with_its_wake(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """At expiry the wake is claimable again, merged with what arrived meanwhile."""
        await queue.enqueue(wake(clock, "a", "1"))
        stale = await must_claim(queue, "w1")
        await queue.enqueue(wake(clock, "a", "2"))
        clock.advance(TTL)
        fresh = await must_claim(queue, "w2")
        assert ids(fresh) == ["1", "2"]
        assert fresh.holder == "w2"
        assert lease_fence(fresh) > lease_fence(stale)

    async def test_stale_holder_is_fenced_out(self, queue: LockQueue, clock: ManualClock) -> None:
        """After reclaim the old lease can neither renew, complete nor release."""
        await queue.enqueue(wake(clock, "a", "1"))
        stale = await must_claim(queue, "w1")
        clock.advance(TTL)
        fresh = await must_claim(queue, "w2")
        with pytest.raises(LeaseLostError):
            await queue.renew(stale, TTL)
        with pytest.raises(LeaseLostError):
            await queue.complete(stale)
        with pytest.raises(LeaseLostError):
            await queue.release(stale)
        await queue.complete(fresh)

    async def test_expired_lease_is_lost_even_before_reclaim(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """An expired lease cannot be renewed, and its wake goes back on the queue."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        clock.advance(TTL)
        with pytest.raises(LeaseLostError):
            await queue.renew(lease, TTL)
        with pytest.raises(LeaseLostError):
            await queue.complete(lease)
        assert ids(await must_claim(queue)) == ["1"]

    async def test_forged_token_is_rejected(self, queue: LockQueue, clock: ManualClock) -> None:
        """A lease whose token was not issued for the agent's live lease is refused."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        with pytest.raises(LeaseLostError):
            await queue.complete(replace(lease, token=f"{lease.token}-forged"))
        await queue.complete(lease)

    async def test_ended_lease_cannot_be_ended_again(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """Completing or releasing twice raises, and the second call changes nothing."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        await queue.complete(lease)
        with pytest.raises(LeaseLostError):
            await queue.complete(lease)
        with pytest.raises(LeaseLostError):
            await queue.release(lease)
        assert await queue.claim("w1", TTL) is None

    async def test_renew_extends_from_now(self, queue: LockQueue, clock: ManualClock) -> None:
        """A renewed lease outlives its original expiry and keeps its token."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        clock.advance(TTL - SECOND)
        renewed = await queue.renew(lease, TTL)
        assert renewed.expires_at == clock() + TTL
        assert renewed.token == lease.token
        assert renewed.wake == lease.wake
        clock.advance(TTL - SECOND)
        assert await queue.claim("w2", TTL) is None
        await queue.complete(renewed)

    async def test_renew_with_a_shorter_ttl_shortens_the_lease(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """Renewal sets the expiry to now plus the given TTL, not the later of the two."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        await queue.renew(lease, SECOND)
        clock.advance(SECOND)
        assert ids(await must_claim(queue, "w2")) == ["1"]

    async def test_release_returns_the_wake_at_once(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """A release without `retry_at` makes the wake claimable straight away."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue, "w1")
        await queue.release(lease)
        again = await must_claim(queue, "w2")
        assert again.wake == lease.wake
        assert lease_fence(again) > lease_fence(lease)

    async def test_release_parks_the_wake_until_retry_at(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """A release with `retry_at` keeps the wake off the queue until that time."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        await queue.release(lease, retry_at=clock() + TTL)
        clock.advance(TTL - SECOND)
        assert await queue.claim("w2", TTL) is None
        clock.advance(SECOND)
        assert ids(await must_claim(queue, "w2")) == ["1"]

    async def test_defer_parks_the_failed_wake_until_retry_at(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """A deferred wake stays off the queue until `retry_at`, then is claimed again."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        await queue.defer(lease, retry_at=clock() + TTL)
        clock.advance(TTL - SECOND)
        assert await queue.claim("w2", TTL) is None
        clock.advance(SECOND)
        again = await must_claim(queue, "w2")
        assert ids(again) == ["1"]
        assert lease_fence(again) > lease_fence(lease)

    async def test_a_deferred_agent_does_not_block_others(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """Deferring one agent's wake leaves every other agent claimable."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        await queue.enqueue(wake(clock, "b", "2"))
        await queue.defer(lease, retry_at=clock() + TTL)
        assert ids(await must_claim(queue, "w2")) == ["2"]

    async def test_a_deferred_lease_cannot_be_ended_again(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """Once deferred, the lease is gone."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        await queue.defer(lease, retry_at=clock() + TTL)
        with pytest.raises(LeaseLostError):
            await queue.complete(lease)

    async def test_release_merges_with_wakes_enqueued_during_the_lease(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """The released wake and the pending one become a single wake."""
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        clock.advance(SECOND)
        await queue.enqueue(wake(clock, "a", "2"))
        await queue.release(lease)
        assert ids(await must_claim(queue)) == ["1", "2"]

    async def test_release_keeps_the_later_of_retry_at_and_pending_not_before(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """When a parked wake merges with a pending one, the later start time wins."""
        start = clock()
        await queue.enqueue(wake(clock, "a", "1"))
        lease = await must_claim(queue)
        await queue.enqueue(wake(clock, "a", "2"), not_before=start + TTL * 2)
        await queue.release(lease, retry_at=start + TTL)
        clock.advance(TTL)
        assert await queue.claim("w2", TTL) is None
        clock.advance(TTL)
        assert ids(await must_claim(queue, "w2")) == ["1", "2"]

    async def test_not_before_delays_the_claim(self, queue: LockQueue, clock: ManualClock) -> None:
        """A wake enqueued with `not_before` is claimable from that time on."""
        await queue.enqueue(wake(clock, "a", "1"), not_before=clock() + TTL)
        assert await queue.claim("w1", TTL) is None
        clock.advance(TTL)
        assert ids(await must_claim(queue)) == ["1"]

    async def test_not_before_merge_keeps_the_later_time(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """Merging into a pending wake keeps the later `not_before` in either order."""
        start = clock()
        await queue.enqueue(wake(clock, "a", "1"), not_before=start + TTL * 2)
        await queue.enqueue(wake(clock, "a", "2"))
        await queue.enqueue(wake(clock, "b", "1"))
        await queue.enqueue(wake(clock, "b", "2"), not_before=start + TTL * 2)
        clock.advance(TTL)
        assert await queue.claim("w1", TTL) is None
        clock.advance(TTL)
        assert {(await must_claim(queue)).agent_id for _ in range(2)} == {
            AgentId("a"),
            AgentId("b"),
        }

    async def test_a_pending_rewake_does_not_delay_an_upstream_event(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """A comment merged into a re-wake parked an hour out is claimable at once."""
        await queue.enqueue(rewake(clock, "a", "r"), not_before=clock() + timedelta(hours=1))
        await queue.enqueue(wake(clock, "a", "c"))
        assert ids(await must_claim(queue)) == ["c", "r"]

    async def test_an_incoming_rewake_does_not_delay_an_upstream_event(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """A re-wake merged into a pending comment keeps the comment's time."""
        start = clock()
        await queue.enqueue(wake(clock, "a", "c"), not_before=start + TTL)
        await queue.enqueue(rewake(clock, "a", "r"), not_before=start + timedelta(hours=1))
        assert await queue.claim("w1", TTL) is None
        clock.advance(TTL)
        assert ids(await must_claim(queue)) == ["c", "r"]

    async def test_two_rewakes_keep_the_earlier_time(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """Merging two re-wakes keeps the earlier `not_before` in either order."""
        start = clock()
        await queue.enqueue(rewake(clock, "a", "r1"), not_before=start + TTL * 2)
        await queue.enqueue(rewake(clock, "a", "r2"), not_before=start + TTL)
        await queue.enqueue(rewake(clock, "b", "r1"), not_before=start + TTL)
        await queue.enqueue(rewake(clock, "b", "r2"), not_before=start + TTL * 2)
        assert await queue.claim("w1", TTL) is None
        clock.advance(TTL)
        assert {(await must_claim(queue)).agent_id for _ in range(2)} == {
            AgentId("a"),
            AgentId("b"),
        }

    async def test_a_released_rewake_does_not_delay_a_pending_upstream_event(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """A re-wake released with a late `retry_at` rides along with a pending comment."""
        await queue.enqueue(rewake(clock, "a", "r"))
        lease = await must_claim(queue)
        await queue.enqueue(wake(clock, "a", "c"))
        await queue.release(lease, retry_at=clock() + timedelta(hours=1))
        assert ids(await must_claim(queue, "w2")) == ["c", "r"]

    async def test_a_rewake_merged_with_an_upstream_event_waits_for_its_due_time(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """A comment wakes the agent at once, but its re-wake an hour out stays pending."""
        scheduled = Rewake(AgentId("a"), clock() + timedelta(hours=1), "check CI")
        await queue.enqueue(scheduled.wake, not_before=scheduled.due_at)
        clock.advance(timedelta(minutes=1))
        await queue.enqueue(wake(clock, "a", "c"))
        first = await must_claim(queue)
        assert ids(first) == ["c"]
        await queue.complete(first)
        clock.advance(timedelta(minutes=58))
        assert await queue.claim("w1", TTL) is None
        clock.advance(timedelta(minutes=1))
        second = await must_claim(queue)
        assert ids(second) == [scheduled.event.event_id]
        assert all(event.occurred_at <= clock() for event in second.wake.events)

    async def test_a_rewake_scheduled_during_a_lease_waits_for_its_due_time(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """A re-wake asked for mid-turn is not delivered with the comment that follows it."""
        await queue.enqueue(wake(clock, "a", "c1"))
        running = await must_claim(queue)
        scheduled = Rewake(AgentId("a"), clock() + timedelta(hours=1), "check CI")
        await queue.enqueue(scheduled.wake, not_before=scheduled.due_at)
        await queue.enqueue(wake(clock, "a", "c2"))
        await queue.complete(running)
        next_up = await must_claim(queue)
        assert ids(next_up) == ["c2"]
        await queue.release(next_up)
        again = await must_claim(queue, "w2")
        assert ids(again) == ["c2"]
        await queue.complete(again)
        clock.advance(timedelta(minutes=59))
        assert await queue.claim("w1", TTL) is None
        clock.advance(timedelta(minutes=1))
        assert ids(await must_claim(queue)) == [scheduled.event.event_id]

    async def test_a_parked_agent_does_not_block_others(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """An older wake that is not yet due is skipped for a younger one that is."""
        await queue.enqueue(wake(clock, "a", "1"), not_before=clock() + TTL)
        clock.advance(SECOND)
        await queue.enqueue(wake(clock, "b", "1"))
        assert (await must_claim(queue)).agent_id == AgentId("b")

    async def test_not_before_after_a_completed_lease_starts_fresh(
        self, queue: LockQueue, clock: ManualClock
    ) -> None:
        """An old `not_before` does not delay a wake enqueued after the agent's queue emptied."""
        await queue.enqueue(wake(clock, "a", "1"), not_before=clock() + TTL)
        clock.advance(TTL)
        await queue.complete(await must_claim(queue))
        await queue.enqueue(wake(clock, "a", "2"))
        assert ids(await must_claim(queue)) == ["2"]

    def test_random_operations_keep_the_lease_invariants(self, queue_factory: QueueFactory) -> None:
        """Any run keeps one live lease per agent, hands over on expiry and drops no event."""
        run_state_machine_as_test(
            lock_queue_machine(queue_factory),
            settings=settings(max_examples=50, stateful_step_count=40, deadline=None),
        )
