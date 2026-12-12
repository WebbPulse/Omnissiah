"""Property and example tests for per-agent debounce and the hourly wake cap."""

from datetime import timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from omnissiah.core import (
    RATE_WINDOW,
    Actor,
    ActorKind,
    AgentId,
    Event,
    LockQueue,
    ShapedLockQueue,
    TrafficPolicy,
    TrafficShaper,
    TrafficState,
    TrafficStore,
    Wake,
    WakeReason,
    admit,
    combined_policy,
    hold_until,
    note_event,
    note_wake,
    rate_limited_until,
)
from omnissiah.core.rewake import wake_me_in
from tests.fakes import EPOCH, InMemoryLockQueue, InMemoryTrafficStore, ManualClock

pytestmark = pytest.mark.anyio

AGENT = AgentId("sme-omni")
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
HUMAN = Actor("u-1", "tyler", ActorKind.HUMAN)
OWN = frozenset({BOT.actor_id})
TTL = timedelta(minutes=5)


def _event(n: int, actor: Actor = HUMAN) -> Wake:
    """Build a one-comment wake for the agent at the current test epoch.

    Args:
        n: A number that makes the event's ID unique.
        actor: Who made the comment.

    Returns:
        The wake.
    """
    event = Event(f"c{n}", AGENT, WakeReason.COMMENT, EPOCH, actor=actor, source="s")
    return Wake(AGENT, (event,))


class Harness:
    """Drives `admit` against the in-memory queue and records when wakes start."""

    def __init__(self, policy: TrafficPolicy) -> None:
        """Create a harness with an empty queue.

        Args:
            policy: The agent's policy.
        """
        self.policy = policy
        self.clock = ManualClock()
        self.queue = InMemoryLockQueue(self.clock)
        self.state = TrafficState()
        self.started: list[tuple[timedelta, int]] = []

    async def run_until(self, offset: timedelta) -> None:
        """Start every wake that falls due up to a time, then move the clock there.

        Each wake is handled the moment it is claimed.

        Args:
            offset: How far past the epoch to run.
        """
        target = EPOCH + offset
        while (pending := self.queue.pending.get(AGENT)) and pending.not_before <= target:
            self.clock.now = max(self.clock.now, pending.not_before)
            lease = await self.queue.claim("worker", TTL)
            assert lease is not None
            self.state = note_wake(self.state, self.clock())
            self.started.append((self.clock() - EPOCH, len(lease.wake.events)))
            await self.queue.complete(lease)
        self.clock.now = max(self.clock.now, target)

    async def arrive(self, offset: timedelta, wake: Wake) -> None:
        """Deliver a wake of new events at a time.

        Args:
            offset: How far past the epoch the events arrive.
            wake: The events.
        """
        await self.run_until(offset)
        self.state = await admit(
            self.queue,
            wake,
            policy=self.policy,
            state=self.state,
            now=self.clock(),
        )


policies = st.builds(
    TrafficPolicy,
    debounce=st.integers(min_value=0, max_value=120).map(lambda s: timedelta(seconds=s)),
    max_delay=st.integers(min_value=120, max_value=900).map(lambda s: timedelta(seconds=s)),
    max_wakes_per_hour=st.one_of(st.none(), st.integers(min_value=1, max_value=6)),
)
arrivals = st.lists(st.integers(min_value=0, max_value=4 * 3600), max_size=40).map(sorted)


@settings(deadline=None)
@given(policy=policies, seconds=arrivals)
async def test_no_rolling_hour_exceeds_the_cap_and_nothing_is_dropped(
    policy: TrafficPolicy, seconds: list[int]
) -> None:
    """Wake starts never exceed the hourly cap, and every event is eventually delivered."""
    harness = Harness(policy)
    for n, second in enumerate(seconds):
        await harness.arrive(timedelta(seconds=second), _event(n))
    await harness.run_until(timedelta(days=2))
    assert sum(count for _, count in harness.started) == len(seconds)
    starts = [at for at, _ in harness.started]
    assert starts == sorted(starts)
    if policy.max_wakes_per_hour is not None:
        for at in starts:
            in_window = [s for s in starts if at <= s < at + RATE_WINDOW]
            assert len(in_window) <= policy.max_wakes_per_hour


@settings(deadline=None)
@given(policy=policies, gaps=st.lists(st.integers(min_value=0, max_value=30), max_size=20))
def test_debounce_never_holds_a_burst_past_max_delay(
    policy: TrafficPolicy, gaps: list[int]
) -> None:
    """Without a cap, a burst's first event waits at most max_delay."""
    uncapped = TrafficPolicy(policy.debounce, policy.max_delay, None, OWN)
    state = TrafficState()
    now = EPOCH
    for gap in gaps:
        now += timedelta(seconds=gap)
        state = note_event(state, now)
        assert state.burst_started_at is not None
        held = hold_until(uncapped, state, now)
        assert now <= held <= max(state.burst_started_at + uncapped.max_delay, now)
        assert held <= now + uncapped.debounce


async def test_a_burst_within_the_debounce_window_is_one_wake() -> None:
    """Events closer together than the debounce window become a single wake."""
    harness = Harness(TrafficPolicy(debounce=timedelta(seconds=30)))
    for n in range(5):
        await harness.arrive(timedelta(seconds=10 * n), _event(n))
    await harness.run_until(timedelta(hours=1))
    assert harness.started == [(timedelta(seconds=70), 5)]


async def test_a_steady_stream_still_wakes_at_max_delay() -> None:
    """A stream that never pauses for the debounce window wakes once max_delay passes."""
    policy = TrafficPolicy(debounce=timedelta(seconds=30), max_delay=timedelta(minutes=2))
    harness = Harness(policy)
    for n in range(20):
        await harness.arrive(timedelta(seconds=20 * n), _event(n))
    await harness.run_until(timedelta(hours=1))
    assert harness.started[0] == (timedelta(minutes=2), 6)


async def test_excess_wakes_wait_for_the_next_slot() -> None:
    """Past the hourly cap, events wait on the queue until the oldest wake ages out."""
    policy = TrafficPolicy(debounce=timedelta(0), max_wakes_per_hour=2)
    harness = Harness(policy)
    await harness.arrive(timedelta(0), _event(0))
    await harness.arrive(timedelta(minutes=10), _event(1))
    await harness.arrive(timedelta(minutes=20), _event(2))
    await harness.arrive(timedelta(minutes=30), _event(3))
    await harness.run_until(timedelta(hours=3))
    assert harness.started == [
        (timedelta(0), 1),
        (timedelta(minutes=10), 1),
        (timedelta(hours=1), 2),
    ]


async def test_own_events_never_wake_the_agent() -> None:
    """Events caused by the agent's own actors are dropped before they reach the queue."""
    harness = Harness(TrafficPolicy(own_actor_ids=OWN))
    await harness.arrive(timedelta(0), _event(0, actor=BOT))
    assert harness.state == TrafficState()
    assert harness.queue.pending == {}
    mixed = Wake(AGENT, (*_event(1, actor=BOT).events, *_event(2).events))
    await harness.arrive(timedelta(seconds=1), mixed)
    await harness.run_until(timedelta(hours=1))
    assert harness.started == [(timedelta(seconds=31), 1)]


def test_rate_limited_until_ignores_wakes_outside_the_window() -> None:
    """Wakes older than the rolling hour do not count against the cap."""
    policy = TrafficPolicy(max_wakes_per_hour=1)
    old = TrafficState(recent_wakes=(EPOCH - RATE_WINDOW,))
    assert rate_limited_until(policy, old, EPOCH) == EPOCH
    fresh = TrafficState(recent_wakes=(EPOCH - timedelta(minutes=1),))
    assert rate_limited_until(policy, fresh, EPOCH) == EPOCH + timedelta(minutes=59)


def test_note_wake_ends_the_burst_and_prunes_old_starts() -> None:
    """Recording a wake clears the burst and forgets starts outside the rolling hour."""
    state = TrafficState(burst_started_at=EPOCH, recent_wakes=(EPOCH - timedelta(hours=2),))
    later = EPOCH + timedelta(minutes=1)
    assert note_wake(state, later) == TrafficState(recent_wakes=(later,))


@pytest.mark.parametrize(
    ("debounce", "max_delay", "cap", "message"),
    [
        (timedelta(seconds=-1), timedelta(minutes=1), 1, "non-negative"),
        (timedelta(minutes=2), timedelta(minutes=1), 1, "at least debounce"),
        (timedelta(0), timedelta(minutes=1), 0, "at least 1"),
    ],
)
def test_policy_rejects_inconsistent_settings(
    debounce: timedelta, max_delay: timedelta, cap: int, message: str
) -> None:
    """A policy with a negative debounce, short max_delay or zero cap is refused."""
    with pytest.raises(ValueError, match=message):
        TrafficPolicy(debounce=debounce, max_delay=max_delay, max_wakes_per_hour=cap)


class Shaped:
    """A shaper over the in-memory queue and store, with the queue the supervisor sees."""

    def __init__(self, policy: TrafficPolicy) -> None:
        """Create the shaper, its store and the shaped queue.

        Args:
            policy: Every agent's policy.
        """
        self.clock = ManualClock()
        self.inner = InMemoryLockQueue(self.clock)
        self.store = InMemoryTrafficStore()
        checked: TrafficStore = self.store

        async def resolve(_agent_id: AgentId) -> TrafficPolicy:
            """Give every agent the same policy.

            Returns:
                The policy.
            """
            return policy

        self.shaper = TrafficShaper(self.inner, checked, resolve, self.clock)
        self.queue: LockQueue = ShapedLockQueue(self.inner, self.shaper)

    async def claim_all(self) -> list[int]:
        """Claim and complete every wake claimable now.

        Returns:
            How many events each claimed wake carried, in claim order.
        """
        counts: list[int] = []
        while (lease := await self.queue.claim("worker", TTL)) is not None:
            counts.append(len(lease.wake.events))
            await self.queue.complete(lease)
        return counts


async def test_a_burst_wakes_the_agent_once_after_the_debounce() -> None:
    """Events seconds apart become one wake, claimable a debounce after the last."""
    shaped = Shaped(TrafficPolicy())
    for n in range(5):
        await shaped.shaper.admit(_event(n))
        shaped.clock.advance(timedelta(seconds=5))
    shaped.clock.advance(timedelta(seconds=24))
    assert await shaped.claim_all() == []
    shaped.clock.advance(timedelta(seconds=1))
    assert await shaped.claim_all() == [5]
    assert shaped.store.states[AGENT] == TrafficState(recent_wakes=(shaped.clock(),))


async def test_wakes_past_the_hourly_cap_wait_on_the_queue() -> None:
    """Once the cap is spent, the next wake waits for the hour to roll; nothing drops."""
    shaped = Shaped(TrafficPolicy(debounce=timedelta(0), max_wakes_per_hour=2))
    for n in range(3):
        await shaped.shaper.admit(_event(n))
        assert await shaped.claim_all() == ([1] if n < 2 else [])
    shaped.clock.advance(RATE_WINDOW - timedelta(seconds=1))
    assert await shaped.claim_all() == []
    shaped.clock.advance(timedelta(seconds=1))
    assert await shaped.claim_all() == [1]


async def test_the_agents_own_events_never_reach_the_queue() -> None:
    """A wake of the agent's own comments enqueues nothing and stores no state."""
    shaped = Shaped(TrafficPolicy(own_actor_ids=OWN))
    await shaped.shaper.admit(_event(0, actor=BOT))
    assert shaped.inner.pending == {}
    assert shaped.store.states == {}


def _manual(n: int) -> Wake:
    """Build an operator's manual wake for the agent.

    Args:
        n: A number that makes the event's ID unique.

    Returns:
        The wake.
    """
    event = Event(f"m{n}", AGENT, WakeReason.MANUAL, EPOCH, actor=HUMAN, source="cli")
    return Wake(AGENT, (event,))


async def test_a_one_minute_rewake_every_turn_is_held_to_the_hourly_cap() -> None:
    """An agent asking for a 1-minute re-wake after every turn starts at most the cap an hour."""
    cap = 3
    shaped = Shaped(TrafficPolicy(max_wakes_per_hour=cap, min_rewake_delay=timedelta(0)))
    starts: list[timedelta] = []
    end = EPOCH + 4 * RATE_WINDOW
    rewake = wake_me_in(AGENT, timedelta(minutes=1), "again", now=shaped.clock())
    await shaped.queue.enqueue(rewake.wake, not_before=rewake.due_at)
    while shaped.clock() < end:
        shaped.clock.advance(timedelta(minutes=1))
        lease = await shaped.queue.claim("worker", TTL)
        if lease is None:
            continue
        starts.append(shaped.clock() - EPOCH)
        await shaped.queue.complete(lease)
        rewake = wake_me_in(AGENT, timedelta(minutes=1), "again", now=shaped.clock())
        await shaped.queue.enqueue(rewake.wake, not_before=rewake.due_at)
    assert len(starts) >= cap
    for start in starts:
        window = [s for s in starts if start <= s < start + RATE_WINDOW]
        assert len(window) <= cap
    assert len(shaped.inner.pending[AGENT].wake.events) == 1


async def test_an_over_cap_rewake_is_deferred_not_dropped() -> None:
    """A re-wake claimed with the cap spent goes back on the queue until the hour rolls."""
    shaped = Shaped(TrafficPolicy(debounce=timedelta(0), max_wakes_per_hour=1))
    await shaped.shaper.admit(_event(0))
    assert await shaped.claim_all() == [1]
    rewake = wake_me_in(AGENT, timedelta(minutes=10), "check CI", now=shaped.clock())
    await shaped.queue.enqueue(rewake.wake, not_before=rewake.due_at)
    shaped.clock.advance(timedelta(minutes=10))
    assert await shaped.claim_all() == []
    assert shaped.inner.pending[AGENT].not_before == EPOCH + RATE_WINDOW
    shaped.clock.now = EPOCH + RATE_WINDOW
    assert await shaped.claim_all() == [1]


async def test_a_manual_wake_skips_the_cap() -> None:
    """An operator's wake starts even with the hourly cap spent."""
    shaped = Shaped(TrafficPolicy(debounce=timedelta(0), max_wakes_per_hour=1))
    await shaped.shaper.admit(_event(0))
    assert await shaped.claim_all() == [1]
    await shaped.queue.enqueue(_manual(0))
    assert await shaped.claim_all() == [1]


REVIEW_BOT = Actor("app-2", "copilot-pull-request-reviewer", ActorKind.APP)


def _review(n: int, actor: Actor = HUMAN) -> Wake:
    """Build a one-review wake for the agent.

    Args:
        n: A number that makes the event's ID unique.
        actor: Who submitted the review.

    Returns:
        The wake.
    """
    event = Event(
        f"r{n}",
        AGENT,
        WakeReason.PR_REVIEW,
        EPOCH,
        actor=actor,
        pull_request=7,
        source="github:WebbPulse/Omnissiah",
    )
    return Wake(AGENT, (event,))


async def test_a_human_review_skips_the_debounce_and_the_cap() -> None:
    """A person's review is claimable at once even with the hourly cap spent."""
    shaped = Shaped(TrafficPolicy(max_wakes_per_hour=1))
    await shaped.shaper.admit(_event(0))
    shaped.clock.advance(TrafficPolicy().debounce)
    assert await shaped.claim_all() == [1]
    await shaped.shaper.admit(_review(0))
    assert shaped.inner.pending[AGENT].not_before == shaped.clock()
    assert await shaped.claim_all() == [1]


async def test_a_human_review_pulls_a_held_burst_forward() -> None:
    """Events held by the debounce ride along with a person's review, claimable at once."""
    shaped = Shaped(TrafficPolicy())
    await shaped.shaper.admit(_event(0))
    await shaped.shaper.admit(_review(0, actor=REVIEW_BOT))
    assert await shaped.claim_all() == []
    await shaped.shaper.admit(_review(1))
    assert await shaped.claim_all() == [3]


async def test_a_bot_review_is_still_held_by_the_debounce_and_the_cap() -> None:
    """A review from a bot or App waits for the debounce and the hourly cap as before."""
    shaped = Shaped(TrafficPolicy(max_wakes_per_hour=1))
    await shaped.shaper.admit(_event(0))
    shaped.clock.advance(TrafficPolicy().debounce)
    assert await shaped.claim_all() == [1]
    claimed_at = shaped.clock()
    await shaped.shaper.admit(_review(0, actor=REVIEW_BOT))
    assert await shaped.claim_all() == []
    shaped.clock.advance(TrafficPolicy().debounce)
    assert await shaped.claim_all() == []
    assert shaped.inner.pending[AGENT].not_before == claimed_at + RATE_WINDOW
    shaped.clock.now = claimed_at + RATE_WINDOW
    assert await shaped.claim_all() == [1]


async def test_a_rewake_below_the_floor_is_clamped_to_it() -> None:
    """A re-wake asked for sooner than the floor is held until the floor has passed."""
    floor = timedelta(minutes=10)
    shaped = Shaped(TrafficPolicy(min_rewake_delay=floor))
    rewake = wake_me_in(AGENT, timedelta(minutes=1), "check", now=shaped.clock())
    await shaped.queue.enqueue(rewake.wake, not_before=rewake.due_at)
    assert shaped.inner.pending[AGENT].not_before == EPOCH + floor
    shaped.clock.advance(floor - timedelta(seconds=1))
    assert await shaped.claim_all() == []
    shaped.clock.advance(timedelta(seconds=1))
    assert await shaped.claim_all() == [1]


async def test_a_rewake_past_the_floor_keeps_its_time() -> None:
    """A re-wake already later than the floor is not moved, and event wakes are not floored."""
    shaped = Shaped(TrafficPolicy(debounce=timedelta(0)))
    rewake = wake_me_in(AGENT, timedelta(hours=2), "later", now=shaped.clock())
    await shaped.queue.enqueue(rewake.wake, not_before=rewake.due_at)
    assert shaped.inner.pending[AGENT].not_before == rewake.due_at
    other = Shaped(TrafficPolicy(debounce=timedelta(0)))
    await other.queue.enqueue(_event(0))
    assert await other.claim_all() == [1]


def test_the_default_floor_is_ten_minutes() -> None:
    """Without configuration, a re-wake may not run sooner than 10 minutes out."""
    assert TrafficPolicy().min_rewake_delay == timedelta(minutes=10)
    with pytest.raises(ValueError, match="min_rewake_delay"):
        TrafficPolicy(min_rewake_delay=timedelta(seconds=-1))


async def test_a_released_and_reclaimed_wake_uses_one_slot() -> None:
    """Releasing a claimed wake and claiming it again counts it once, at its first claim."""
    shaped = Shaped(TrafficPolicy(debounce=timedelta(0), max_wakes_per_hour=2))
    await shaped.shaper.admit(_event(0))
    first = shaped.clock()
    for _ in range(3):
        lease = await shaped.queue.claim("worker", TTL)
        assert lease is not None
        await shaped.queue.release(lease, retry_at=shaped.clock())
    assert shaped.store.states.get(AGENT, TrafficState()).recent_wakes == ()
    shaped.clock.advance(timedelta(minutes=1))
    lease = await shaped.queue.claim("worker", TTL)
    assert lease is not None
    await shaped.queue.complete(lease)
    assert shaped.store.states[AGENT].recent_wakes == (first + timedelta(minutes=1),)
    await shaped.shaper.admit(_event(1))
    assert await shaped.claim_all() == [1]


async def test_a_completed_wake_counts_at_its_claim_time() -> None:
    """A long turn's wake is counted in the rolling hour from when it started."""
    shaped = Shaped(TrafficPolicy(debounce=timedelta(0)))
    await shaped.shaper.admit(_event(0))
    claimed_at = shaped.clock()
    lease = await shaped.queue.claim("worker", TTL)
    assert lease is not None
    for _ in range(6):
        shaped.clock.advance(TTL - timedelta(seconds=1))
        lease = await shaped.queue.renew(lease, TTL)
    await shaped.queue.complete(lease)
    assert shaped.store.states[AGENT].recent_wakes == (claimed_at,)


async def test_a_burst_ends_at_claim_so_events_during_the_turn_start_a_new_one() -> None:
    """Events that arrive while a turn runs wait a fresh debounce, not the old burst's cap."""
    policy = TrafficPolicy(debounce=timedelta(seconds=30), max_delay=timedelta(minutes=2))
    shaped = Shaped(policy)
    await shaped.shaper.admit(_event(0))
    shaped.clock.advance(timedelta(seconds=30))
    lease = await shaped.queue.claim("worker", TTL)
    assert lease is not None
    assert shaped.store.states[AGENT].burst_started_at is None
    shaped.clock.advance(timedelta(seconds=100))
    await shaped.shaper.admit(_event(1))
    assert shaped.store.states[AGENT].burst_started_at == shaped.clock()
    await shaped.queue.complete(lease)
    assert shaped.inner.pending[AGENT].not_before == shaped.clock() + policy.debounce


async def test_a_wake_deferred_by_the_cap_lets_the_next_agent_run() -> None:
    """A capped agent's wake is skipped over, and another agent's wake is claimed instead."""
    shaped = Shaped(TrafficPolicy(debounce=timedelta(0), max_wakes_per_hour=1))
    await shaped.shaper.admit(_event(0))
    assert await shaped.claim_all() == [1]
    await shaped.shaper.admit(_event(1))
    other = AgentId("sme-car")
    event = Event("o1", other, WakeReason.COMMENT, EPOCH, actor=HUMAN, source="s")
    await shaped.shaper.admit(Wake(other, (event,)))
    lease = await shaped.queue.claim("worker", TTL)
    assert lease is not None
    assert lease.agent_id == other
    assert AGENT in shaped.inner.pending


async def test_a_capped_turn_is_recorded_on_the_agents_state() -> None:
    """Noting a capped turn stores when it happened for `omnissiah status`."""
    shaped = Shaped(TrafficPolicy())
    await shaped.shaper.note_capped(AGENT)
    assert shaped.store.states[AGENT].last_capped_at == shaped.clock()


async def test_the_shaped_queue_releases_and_renews_through_the_inner_queue() -> None:
    """Releasing a lease puts its wake back on the inner queue for a later claim."""
    shaped = Shaped(TrafficPolicy(debounce=timedelta(0)))
    await shaped.shaper.admit(_event(0))
    lease = await shaped.queue.claim("worker", TTL)
    assert lease is not None
    lease = await shaped.queue.renew(lease, TTL)
    await shaped.queue.release(lease, retry_at=shaped.clock() + TTL)
    assert AGENT in shaped.inner.pending


async def test_the_shaped_queue_defers_through_the_inner_queue() -> None:
    """Deferring a failed lease backs its events off on the inner queue."""
    shaped = Shaped(TrafficPolicy(debounce=timedelta(0)))
    await shaped.shaper.admit(_event(0))
    lease = await shaped.queue.claim("worker", TTL)
    assert lease is not None
    await shaped.queue.defer(lease, retry_at=shaped.clock() + TTL)
    assert shaped.inner.deferred[AGENT].not_before == shaped.clock() + TTL


def test_combined_policy_takes_the_strictest_settings() -> None:
    """Several scopes' policies combine to the longest waits and the lowest cap."""
    loose = TrafficPolicy(timedelta(seconds=10), timedelta(minutes=10), None, frozenset({"a"}))
    tight = TrafficPolicy(timedelta(seconds=60), timedelta(minutes=2), 4, frozenset({"b"}))
    assert combined_policy([loose, tight]) == TrafficPolicy(
        timedelta(seconds=60), timedelta(minutes=10), 4, frozenset({"a", "b"})
    )
    assert combined_policy([]) == TrafficPolicy()
