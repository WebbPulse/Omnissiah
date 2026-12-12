"""Traffic shaping: per-agent debounce and an hourly wake cap.

Upstream noise, such as a burst of comments or a flurry of check runs, should wake an
SME once, not once per event. Shaping decides when an agent's queued events may become a
wake by computing the `not_before` they are enqueued with:

- Debounce: each new event holds the agent's pending wake until `debounce` after it, so a
  burst collapses into one wake. `max_delay` after the burst's first event the hold stops
  growing, so a steady stream still wakes the agent.
- Rate limit: at most `max_wakes_per_hour` wakes start in any rolling hour. Events beyond
  that wait on the queue until a slot frees; none are dropped. The cap covers every wake,
  re-wakes included, so an agent that keeps asking to be woken in a minute is held to it
  too. Only a wake an operator asked for by hand, or one holding a review a person
  submitted, skips it.
- Human reviews: a wake holding a review a person submitted on a pull request is
  claimable at once, skipping both the debounce and the cap, and anything merged with it
  rides along. Reviews from bots and Apps are shaped like any other event.
- Re-wake floor: a re-wake is never claimable sooner than `min_rewake_delay` after it is
  enqueued.
- Events the agent's own actors caused are dropped before shaping, so an SME's own
  comments and pushes never wake it.

A wake counts against the cap once its turn completes, at the time it was claimed, so a
wake that is released and claimed again counts once. Claiming it ends the burst, so
events that arrive while the turn runs start a new one.

The functions are pure: callers pass the time and keep each agent's `TrafficState`
wherever their deployment mode keeps state. `TrafficShaper` binds them to a queue, a
`TrafficStore` and each agent's policy, and `ShapedLockQueue` asks it before handing out
each wake: a wake over the cap goes back on the queue until a slot frees.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Protocol

from omnissiah.core.models import Wake, WakeReason
from omnissiah.core.scheduling import carries_human_review, drop_own_events, is_rewake_only

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable
    from datetime import datetime

    from omnissiah.core.interfaces import LockQueue
    from omnissiah.core.models import AgentId, Lease

type PolicyResolver = Callable[[AgentId], Awaitable[TrafficPolicy]]
type Clock = Callable[[], datetime]

RATE_WINDOW = timedelta(hours=1)
DEFAULT_MIN_REWAKE_DELAY = timedelta(minutes=10)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TrafficPolicy:
    """How one agent's wakes are shaped.

    Attributes:
        debounce: How long after the latest event to wait for more before waking.
        max_delay: The longest a burst's first event waits because of debounce.
        max_wakes_per_hour: The most wakes that may start in any rolling hour, or None
            for no cap.
        own_actor_ids: The actor IDs the agent acts as on each tracker and forge, whose
            events never wake it.
        min_rewake_delay: The soonest after it is enqueued that a re-wake may be claimed.
    """

    debounce: timedelta = timedelta(seconds=30)
    max_delay: timedelta = timedelta(minutes=5)
    max_wakes_per_hour: int | None = None
    own_actor_ids: frozenset[str] = frozenset()
    min_rewake_delay: timedelta = DEFAULT_MIN_REWAKE_DELAY

    def __post_init__(self) -> None:
        """Validate the policy.

        Raises:
            ValueError: If debounce or the re-wake floor is negative, max_delay is
                shorter than debounce, or the hourly cap is below one.
        """
        if self.debounce < timedelta(0):
            msg = "debounce must be non-negative"
            raise ValueError(msg)
        if self.min_rewake_delay < timedelta(0):
            msg = "min_rewake_delay must be non-negative"
            raise ValueError(msg)
        if self.max_delay < self.debounce:
            msg = "max_delay must be at least debounce"
            raise ValueError(msg)
        if self.max_wakes_per_hour is not None and self.max_wakes_per_hour < 1:
            msg = "max_wakes_per_hour must be at least 1"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class TrafficState:
    """What shaping remembers about one agent.

    Attributes:
        burst_started_at: When the first event since the agent's last wake arrived, or
            None if none has.
        recent_wakes: When the agent's wakes within the last `RATE_WINDOW` started,
            oldest first.
        last_capped_at: When a turn of the agent last stopped at its per-turn spend or
            turn limit, or None if none has.
    """

    burst_started_at: datetime | None = None
    recent_wakes: tuple[datetime, ...] = ()
    last_capped_at: datetime | None = None


def rate_limited_until(policy: TrafficPolicy, state: TrafficState, now: datetime) -> datetime:
    """Find the earliest time the hourly cap allows another wake to start.

    Args:
        policy: The agent's policy.
        state: The agent's shaping state.
        now: The current time.

    Returns:
        `now` if the cap has room, otherwise when the oldest wake holding the cap full
        leaves the rolling hour.
    """
    cap = policy.max_wakes_per_hour
    if cap is None:
        return now
    window = sorted(t for t in state.recent_wakes if t > now - RATE_WINDOW)
    if len(window) < cap:
        return now
    return window[len(window) - cap] + RATE_WINDOW


def hold_until(policy: TrafficPolicy, state: TrafficState, now: datetime) -> datetime:
    """Compute when an agent's pending events may become a wake.

    Args:
        policy: The agent's policy.
        state: The agent's shaping state, already updated with `note_event`.
        now: The current time, when the latest event arrived.

    Returns:
        The later of the debounce deadline and the rate limit. The debounce deadline is
        `debounce` from now, but never past `max_delay` after the burst started, and
        never before now.
    """
    debounced = now + policy.debounce
    if state.burst_started_at is not None:
        debounced = min(debounced, max(state.burst_started_at + policy.max_delay, now))
    return max(debounced, rate_limited_until(policy, state, now))


def note_event(state: TrafficState, now: datetime) -> TrafficState:
    """Record that an event arrived for the agent.

    Args:
        state: The agent's shaping state.
        now: When the event arrived.

    Returns:
        The state, with a burst started at `now` unless one is already under way.
    """
    if state.burst_started_at is not None:
        return state
    return replace(state, burst_started_at=now)


def note_wake(state: TrafficState, started_at: datetime) -> TrafficState:
    """Record that a wake started for the agent, ending its burst.

    Args:
        state: The agent's shaping state.
        started_at: When the wake started, such as when its lease was claimed.

    Returns:
        The state with no burst, and with the wake added to the starts still inside the
        rolling hour.
    """
    return replace(count_wake(state, started_at), burst_started_at=None)


def count_wake(state: TrafficState, started_at: datetime) -> TrafficState:
    """Count a wake against the agent's hourly cap, leaving its burst alone.

    Args:
        state: The agent's shaping state.
        started_at: When the wake started, such as when its lease was claimed.

    Returns:
        The state with the wake added to the starts still inside the rolling hour.
    """
    recent = tuple(sorted(t for t in state.recent_wakes if t > started_at - RATE_WINDOW))
    return replace(state, recent_wakes=(*recent, started_at))


def end_burst(state: TrafficState) -> TrafficState:
    """End the agent's burst, so the next event starts a new one.

    Args:
        state: The agent's shaping state.

    Returns:
        The state with no burst.
    """
    return replace(state, burst_started_at=None)


def is_manual(wake: Wake) -> bool:
    """Report whether an operator asked for a wake by hand.

    Args:
        wake: The wake.

    Returns:
        True if any of its events is a manual wake.
    """
    return WakeReason.MANUAL in wake.reasons


def deferred_until(
    policy: TrafficPolicy, state: TrafficState, wake: Wake, now: datetime
) -> datetime | None:
    """Decide whether a claimed wake must wait for the hourly cap.

    Args:
        policy: The agent's policy.
        state: The agent's shaping state.
        wake: The claimed wake.
        now: The current time.

    Returns:
        When the cap next has room, or None if the wake may start now. A manual wake and
        a wake holding a human review never wait.
    """
    if is_manual(wake) or carries_human_review(wake):
        return None
    until = rate_limited_until(policy, state, now)
    return until if until > now else None


def rewake_not_before(
    policy: TrafficPolicy, wake: Wake, not_before: datetime | None, now: datetime
) -> datetime | None:
    """Hold a re-wake to the agent's re-wake floor.

    Args:
        policy: The agent's policy.
        wake: The wake being enqueued.
        not_before: When the caller asked for it to become claimable, or None for now.
        now: The current time.

    Returns:
        For a wake of re-wakes alone, the later of `not_before` and `min_rewake_delay`
        from now. Any other wake's `not_before`, unchanged.
    """
    if not is_rewake_only(wake):
        return not_before
    floor = now + policy.min_rewake_delay
    return floor if not_before is None else max(not_before, floor)


async def admit(
    queue: LockQueue,
    wake: Wake,
    *,
    policy: TrafficPolicy,
    state: TrafficState,
    now: datetime,
) -> TrafficState:
    """Shape a wake of new events and put it on the queue.

    Args:
        queue: The lock queue.
        wake: The new events for one agent, such as one batch from `coalesce`.
        policy: The agent's policy.
        state: The agent's shaping state.
        now: The current time.

    Returns:
        The agent's updated shaping state. It is unchanged if every event was the
        agent's own. A wake holding a human review is enqueued claimable now.
    """
    events = drop_own_events(wake.events, policy.own_actor_ids)
    if not events:
        return state
    state = note_event(state, now)
    shaped = Wake(agent_id=wake.agent_id, events=tuple(events))
    held = now if carries_human_review(shaped) else hold_until(policy, state, now)
    await queue.enqueue(shaped, not_before=held)
    return state


def combined_policy(policies: Iterable[TrafficPolicy]) -> TrafficPolicy:
    """Combine the policies of every scope an agent serves into the strictest one.

    Args:
        policies: The policies to combine.

    Returns:
        The longest debounce, max delay and re-wake floor, the lowest hourly cap, and
        every own actor ID. The default policy if there are none.
    """
    chosen = list(policies)
    if not chosen:
        return TrafficPolicy()
    caps = [policy.max_wakes_per_hour for policy in chosen if policy.max_wakes_per_hour]
    return TrafficPolicy(
        debounce=max(policy.debounce for policy in chosen),
        max_delay=max(policy.max_delay for policy in chosen),
        max_wakes_per_hour=min(caps) if caps else None,
        own_actor_ids=frozenset(actor for policy in chosen for actor in policy.own_actor_ids),
        min_rewake_delay=max(policy.min_rewake_delay for policy in chosen),
    )


class TrafficStore(Protocol):
    """Keeps each agent's `TrafficState` between polls and across restarts."""

    async def load(self, agent_id: AgentId) -> TrafficState:
        """Read an agent's state.

        Args:
            agent_id: The agent.

        Returns:
            The stored state, or a fresh `TrafficState` if none was saved.
        """
        ...

    async def save(self, agent_id: AgentId, state: TrafficState) -> None:
        """Store an agent's state, replacing the old one.

        Args:
            agent_id: The agent.
            state: The state.
        """
        ...


class TrafficShaper:
    """Shapes each agent's upstream wakes onto a queue, keeping its state in a store.

    One shaper serves every poller and the supervisor of a process, so it serializes
    reads and writes of the stored state. It remembers when each agent's live lease was
    claimed, so the wake counts at that time once its turn completes.
    """

    def __init__(
        self,
        queue: LockQueue,
        store: TrafficStore,
        policies: PolicyResolver,
        clock: Clock,
    ) -> None:
        """Create a shaper.

        Args:
            queue: The queue shaped wakes are enqueued on.
            store: Where each agent's state is kept.
            policies: Resolves an agent's policy at each wake.
            clock: Returns the current time.
        """
        self._queue = queue
        self._store = store
        self._policies = policies
        self._clock = clock
        self._lock = asyncio.Lock()
        self._claimed: dict[AgentId, tuple[str, datetime]] = {}

    async def admit(self, wake: Wake) -> None:
        """Shape a wake of upstream events and enqueue what is left of it.

        Args:
            wake: The new events for one agent.
        """
        policy = await self._policies(wake.agent_id)
        async with self._lock:
            state = await self._store.load(wake.agent_id)
            shaped = await admit(self._queue, wake, policy=policy, state=state, now=self._clock())
            if shaped != state:
                await self._store.save(wake.agent_id, shaped)

    async def rewake_not_before(self, wake: Wake, not_before: datetime | None) -> datetime | None:
        """Hold a re-wake to its agent's re-wake floor.

        Args:
            wake: The wake being enqueued.
            not_before: When the caller asked for it to become claimable, or None for now.

        Returns:
            When the wake may become claimable, as `rewake_not_before` decides.
        """
        if not is_rewake_only(wake):
            return not_before
        policy = await self._policies(wake.agent_id)
        return rewake_not_before(policy, wake, not_before, self._clock())

    async def start(self, lease: Lease) -> datetime | None:
        """Decide whether a claimed wake may start, and note it if so.

        A wake that may start ends its agent's burst, unless it is re-wakes alone, and
        its claim time is kept until `finish` counts it or `forget` drops it.

        Args:
            lease: The lease just claimed.

        Returns:
            None if the wake may start now, otherwise when the hourly cap next has room.
        """
        policy = await self._policies(lease.agent_id)
        async with self._lock:
            now = self._clock()
            state = await self._store.load(lease.agent_id)
            until = deferred_until(policy, state, lease.wake, now)
            if until is not None:
                logger.warning(
                    "wake deferred by the hourly wake cap",
                    extra={
                        "agent_id": lease.agent_id,
                        "until": until.isoformat(),
                        "rewake_only": is_rewake_only(lease.wake),
                    },
                )
                return until
            self._claimed[lease.agent_id] = (lease.token, now)
            if not is_rewake_only(lease.wake) and state.burst_started_at is not None:
                await self._store.save(lease.agent_id, end_burst(state))
            return None

    async def finish(self, lease: Lease) -> None:
        """Count a wake whose turn completed against its agent's hourly cap.

        The wake counts at the time it was claimed. A lease this shaper did not start,
        such as one claimed before a restart, counts at the current time.

        Args:
            lease: The lease being completed.
        """
        async with self._lock:
            claimed = self._claimed.pop(lease.agent_id, None)
            started_at = self._clock()
            if claimed is not None and claimed[0] == lease.token:
                started_at = claimed[1]
            state = await self._store.load(lease.agent_id)
            await self._store.save(lease.agent_id, count_wake(state, started_at))

    def forget(self, lease: Lease) -> None:
        """Drop a released lease's claim time, so its wake counts only when it completes.

        Args:
            lease: The lease being released.
        """
        claimed = self._claimed.get(lease.agent_id)
        if claimed is not None and claimed[0] == lease.token:
            del self._claimed[lease.agent_id]

    async def note_capped(self, agent_id: AgentId) -> None:
        """Record that an agent's turn stopped at its per-turn spend or turn limit.

        Args:
            agent_id: The agent.
        """
        async with self._lock:
            state = await self._store.load(agent_id)
            await self._store.save(agent_id, replace(state, last_capped_at=self._clock()))


class ShapedLockQueue:
    """A `LockQueue` that holds every wake it hands out to its agent's hourly cap.

    Upstream events are shaped before they reach it. Re-wakes are held to the re-wake
    floor as they are enqueued, and other wakes pass straight through. A claimed wake over
    the cap goes back on the queue until the cap has room, and the next claimable wake is
    tried instead. A completed wake counts against the cap at the time it was claimed.
    """

    def __init__(self, inner: LockQueue, shaper: TrafficShaper) -> None:
        """Wrap a queue.

        Args:
            inner: The queue that holds the wakes.
            shaper: Decides when each claimed wake may start, and counts it.
        """
        self._inner = inner
        self._shaper = shaper

    async def enqueue(self, wake: Wake, *, not_before: datetime | None = None) -> None:
        """Add a wake to the inner queue, holding a re-wake to the re-wake floor.

        Args:
            wake: The wake to add.
            not_before: The earliest time the wake may be claimed, or None for now.
        """
        held = await self._shaper.rewake_not_before(wake, not_before)
        await self._inner.enqueue(wake, not_before=held)

    async def claim(self, holder: str, ttl: timedelta) -> Lease | None:
        """Lease the next claimable wake that its agent's hourly cap lets start.

        Args:
            holder: Who is claiming.
            ttl: How long the lease lasts unless it is renewed.

        Returns:
            The lease, or None if nothing is claimable.
        """
        while (lease := await self._inner.claim(holder, ttl)) is not None:
            try:
                until = await self._shaper.start(lease)
            except BaseException:
                await self._inner.release(lease)
                raise
            if until is None:
                return lease
            await self._inner.release(lease, retry_at=until)
        return None

    async def renew(self, lease: Lease, ttl: timedelta) -> Lease:
        """Extend a live lease.

        Args:
            lease: The lease to extend.
            ttl: How long the lease lasts from now.

        Returns:
            The extended lease.
        """
        return await self._inner.renew(lease, ttl)

    async def complete(self, lease: Lease) -> None:
        """End a lease whose wake was handled, counting it against the hourly cap.

        Args:
            lease: The lease to end.
        """
        await self._shaper.finish(lease)
        await self._inner.complete(lease)

    async def release(self, lease: Lease, *, retry_at: datetime | None = None) -> None:
        """End a lease without handling its wake, which does not count against the cap.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the wake may be claimed again, or None for now.
        """
        self._shaper.forget(lease)
        await self._inner.release(lease, retry_at=retry_at)

    async def defer(self, lease: Lease, *, retry_at: datetime) -> None:
        """End a failed lease, backing off its events, which does not count against the cap.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the lease's events may be claimed again.
        """
        self._shaper.forget(lease)
        await self._inner.defer(lease, retry_at=retry_at)
