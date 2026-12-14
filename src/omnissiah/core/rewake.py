"""Timed re-wakes: an agent asking to be woken again later.

An SME that ends a turn with work still open would otherwise sleep until something
upstream changes. A re-wake is a `timed_rewake` event whose `occurred_at` is its due time,
enqueued on the `LockQueue` with `not_before` set to that time, so it is delivered,
deduplicated and merged like any other event. Merged into a wake that is claimed sooner,
it is still never delivered before its due time: the claim leaves it pending, as
`omnissiah.core.scheduling.split_due` decides.

The SME asks for one with `wake_me_in`. After a turn that left open work and asked for
none, `default_rewake` schedules one anyway. Due times round up to the whole minute, so
asking twice for about the same time yields one idempotency key and one wake.

A default re-wake carries its own source, `DEFAULT_REWAKE_SOURCE`, so that the queue's
merge rule never lets it pull an SME's own, later request earlier.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from omnissiah.core.events import event_key
from omnissiah.core.models import AgentId, Event, Wake, WakeReason

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from omnissiah.core.interfaces import LockQueue

REWAKE_SOURCE = "omnissiah:rewake"
DEFAULT_REWAKE_SOURCE = "omnissiah:rewake:default"
REWAKE_GRANULARITY = timedelta(minutes=1)
MIN_REWAKE_DELAY = timedelta(minutes=1)
MAX_REWAKE_DELAY = timedelta(days=7)
DEFAULT_REWAKE_DELAY = timedelta(hours=1)
DEFAULT_REWAKE_NOTE = "default re-wake: the last turn left open work"

type OpenWork = Callable[[AgentId], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class Rewake:
    """A request to wake an agent again at a set time.

    Attributes:
        agent_id: The agent to wake.
        due_at: When to wake it, in UTC, on a whole minute.
        note: Why, in the agent's words; it becomes the event's subject.
        default: Whether the runtime scheduled it after a turn with open work, rather
            than the agent asking for it.
    """

    agent_id: AgentId
    due_at: datetime
    note: str
    default: bool = False

    @property
    def source(self) -> str:
        """The event source: `DEFAULT_REWAKE_SOURCE` for a default re-wake, else `REWAKE_SOURCE`."""
        return DEFAULT_REWAKE_SOURCE if self.default else REWAKE_SOURCE

    @property
    def event(self) -> Event:
        """The `timed_rewake` event this re-wake delivers, keyed by source, agent and due time."""
        return Event(
            event_id=event_key(
                WakeReason.TIMED_REWAKE,
                self.source,
                self.agent_id,
                self.due_at.isoformat(),
            ),
            agent_id=self.agent_id,
            reason=WakeReason.TIMED_REWAKE,
            occurred_at=self.due_at,
            subject=self.note,
            source=self.source,
        )

    @property
    def wake(self) -> Wake:
        """A wake holding only this re-wake's event."""
        return Wake(agent_id=self.agent_id, events=(self.event,))


def due_time(now: datetime, delay: timedelta) -> datetime:
    """Compute when a re-wake falls due, rounded up to the whole minute.

    Args:
        now: The current time. Must be timezone-aware.
        delay: How long from now.

    Returns:
        The earliest whole minute, in UTC, at or after `now + delay`.

    Raises:
        ValueError: If `now` is not timezone-aware.
    """
    if now.tzinfo is None:
        msg = "now must be timezone-aware"
        raise ValueError(msg)
    due = (now + delay).astimezone(UTC)
    floor = due.replace(second=0, microsecond=0)
    return floor if floor == due else floor + REWAKE_GRANULARITY


def wake_me_in(agent_id: AgentId, delay: timedelta, note: str, *, now: datetime) -> Rewake:
    """Build the re-wake an agent asks for.

    Args:
        agent_id: The agent asking.
        delay: How long from now to wake it.
        note: Why, in the agent's words.
        now: The current time. Must be timezone-aware.

    Returns:
        The re-wake, due at `due_time(now, delay)`.

    Raises:
        ValueError: If the delay is outside `MIN_REWAKE_DELAY` to `MAX_REWAKE_DELAY`, or
            `now` is not timezone-aware.
    """
    if not MIN_REWAKE_DELAY <= delay <= MAX_REWAKE_DELAY:
        msg = f"a re-wake delay must be between {MIN_REWAKE_DELAY} and {MAX_REWAKE_DELAY}"
        raise ValueError(msg)
    return Rewake(agent_id=agent_id, due_at=due_time(now, delay), note=note)


def default_rewake(
    agent_id: AgentId,
    *,
    now: datetime,
    open_work: bool,
    requested: Iterable[Rewake] = (),
) -> Rewake | None:
    """Decide whether a finished turn gets the default re-wake.

    Args:
        agent_id: The agent whose turn finished.
        now: The current time. Must be timezone-aware.
        open_work: Whether the turn left work open, such as an unfinished issue or a PR
            awaiting checks.
        requested: The re-wakes the agent asked for during the turn.

    Returns:
        A default re-wake `DEFAULT_REWAKE_DELAY` from now if work is open and the agent
        asked for no re-wake of its own that is still in the future, otherwise None.

    Raises:
        ValueError: If `now` is not timezone-aware.
    """
    if not open_work:
        return None
    if any(r.agent_id == agent_id and r.due_at > now for r in requested):
        return None
    rewake = wake_me_in(agent_id, DEFAULT_REWAKE_DELAY, DEFAULT_REWAKE_NOTE, now=now)
    return replace(rewake, default=True)


def any_open_work(*checks: OpenWork) -> OpenWork:
    """Combine open-work checks: an SME has open work if any of them finds some.

    Every check is asked until one finds open work. A check that fails does not stop the
    others, so one unreachable source cannot hide open work another one sees.

    Args:
        checks: The checks, asked in order.

    Returns:
        The combined check. It raises the first failure only when no check found open work.
    """

    async def open_work(agent_id: AgentId) -> bool:
        """Ask each check in turn.

        Args:
            agent_id: The SME whose turn completed.

        Returns:
            True as soon as one check finds open work, False if none does.

        Raises:
            Exception: The first check's failure, when no check found open work.
        """
        failure: Exception | None = None
        for check in checks:
            try:
                if await check(agent_id):
                    return True
            except Exception as error:  # noqa: BLE001
                failure = failure or error
        if failure is not None:
            raise failure
        return False

    return open_work


async def schedule_rewake(queue: LockQueue, rewake: Rewake) -> None:
    """Put a re-wake on the queue, claimable from its due time.

    Args:
        queue: The lock queue.
        rewake: The re-wake to schedule.
    """
    await queue.enqueue(rewake.wake, not_before=rewake.due_at)
