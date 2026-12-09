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
    TrafficPolicy,
    TrafficState,
    Wake,
    WakeReason,
    admit,
    hold_until,
    note_event,
    note_wake,
    rate_limited_until,
)
from tests.fakes import EPOCH, InMemoryLockQueue, ManualClock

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
