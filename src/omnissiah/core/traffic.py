"""Traffic shaping: per-agent debounce and an hourly wake cap.

Upstream noise, such as a burst of comments or a flurry of check runs, should wake an
SME once, not once per event. Shaping decides when an agent's queued events may become a
wake by computing the `not_before` they are enqueued with:

- Debounce: each new event holds the agent's pending wake until `debounce` after it, so a
  burst collapses into one wake. `max_delay` after the burst's first event the hold stops
  growing, so a steady stream still wakes the agent.
- Rate limit: at most `max_wakes_per_hour` wakes start in any rolling hour. Events beyond
  that wait on the queue until a slot frees; none are dropped.
- Events the agent's own actors caused are dropped before shaping, so an SME's own
  comments and pushes never wake it.

The functions are pure: callers pass the time and keep each agent's `TrafficState`
wherever their deployment mode keeps state. `TrafficShaper` binds them to a queue, a
`TrafficStore` and each agent's policy, and `ShapedLockQueue` notes each wake as it is
claimed. Re-wakes are the agent's own deliberate requests and are scheduled directly, not
shaped.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Protocol

from omnissiah.core.models import Wake
from omnissiah.core.scheduling import drop_own_events, is_rewake_only

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable
    from datetime import datetime

    from omnissiah.core.interfaces import LockQueue
    from omnissiah.core.models import AgentId, Lease

type PolicyResolver = Callable[[AgentId], Awaitable[TrafficPolicy]]
type Clock = Callable[[], datetime]

RATE_WINDOW = timedelta(hours=1)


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
    """

    debounce: timedelta = timedelta(seconds=30)
    max_delay: timedelta = timedelta(minutes=5)
    max_wakes_per_hour: int | None = 12
    own_actor_ids: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        """Validate the policy.

        Raises:
            ValueError: If debounce is negative, max_delay is shorter than debounce, or
                the hourly cap is below one.
        """
        if self.debounce < timedelta(0):
            msg = "debounce must be non-negative"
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
    """

    burst_started_at: datetime | None = None
    recent_wakes: tuple[datetime, ...] = ()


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
    recent = tuple(sorted(t for t in state.recent_wakes if t > started_at - RATE_WINDOW))
    return TrafficState(burst_started_at=None, recent_wakes=(*recent, started_at))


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
        agent's own.
    """
    events = drop_own_events(wake.events, policy.own_actor_ids)
    if not events:
        return state
    state = note_event(state, now)
    shaped = Wake(agent_id=wake.agent_id, events=tuple(events))
    await queue.enqueue(shaped, not_before=hold_until(policy, state, now))
    return state


def combined_policy(policies: Iterable[TrafficPolicy]) -> TrafficPolicy:
    """Combine the policies of every scope an agent serves into the strictest one.

    Args:
        policies: The policies to combine.

    Returns:
        The longest debounce and max delay, the lowest hourly cap, and every own actor
        ID. The default policy if there are none.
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

    One shaper serves every poller of a process, so it serializes reads and writes of
    the stored state.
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

    async def note_claim(self, lease: Lease) -> None:
        """Count a claimed wake against its agent's hourly cap and end its burst.

        A wake of re-wakes alone was never shaped, so it counts for nothing.

        Args:
            lease: The lease just claimed.
        """
        if is_rewake_only(lease.wake):
            return
        async with self._lock:
            state = await self._store.load(lease.agent_id)
            await self._store.save(lease.agent_id, note_wake(state, self._clock()))


class ShapedLockQueue:
    """A `LockQueue` that tells a `TrafficShaper` about every wake it hands out.

    Enqueueing passes straight through: upstream events are shaped before they reach
    it, and re-wakes and follow-ups are scheduled as asked.
    """

    def __init__(self, inner: LockQueue, shaper: TrafficShaper) -> None:
        """Wrap a queue.

        Args:
            inner: The queue that holds the wakes.
            shaper: Notes each claimed wake.
        """
        self._inner = inner
        self._shaper = shaper

    async def enqueue(self, wake: Wake, *, not_before: datetime | None = None) -> None:
        """Add a wake to the inner queue.

        Args:
            wake: The wake to add.
            not_before: The earliest time the wake may be claimed, or None for now.
        """
        await self._inner.enqueue(wake, not_before=not_before)

    async def claim(self, holder: str, ttl: timedelta) -> Lease | None:
        """Lease the next claimable wake and note it with the shaper.

        Args:
            holder: Who is claiming.
            ttl: How long the lease lasts unless it is renewed.

        Returns:
            The lease, or None if nothing is claimable.
        """
        lease = await self._inner.claim(holder, ttl)
        if lease is not None:
            await self._shaper.note_claim(lease)
        return lease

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
        """End a lease whose wake was handled.

        Args:
            lease: The lease to end.
        """
        await self._inner.complete(lease)

    async def release(self, lease: Lease, *, retry_at: datetime | None = None) -> None:
        """End a lease without handling its wake.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the wake may be claimed again, or None for now.
        """
        await self._inner.release(lease, retry_at=retry_at)
