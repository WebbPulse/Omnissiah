"""Tests for the shared poll loop, cursor file and backoff."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.adapters.polling import (
    CursorFile,
    PollLoop,
    PollSchedule,
    PollTiming,
    Pushback,
    exponential_backoff,
    shaped_sink,
)
from omnissiah.core.models import AgentId, Event, EventPage, WakeReason
from omnissiah.core.traffic import TrafficPolicy, TrafficShaper
from tests.fakes import (
    EPOCH,
    InMemoryEventSource,
    InMemoryLockQueue,
    InMemoryTrafficStore,
    ManualClock,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from omnissiah.local.supervisor import Poller

pytestmark = [pytest.mark.anyio, pytest.mark.component]

SCHEDULE = PollSchedule(
    interval=timedelta(seconds=30),
    min_backoff=timedelta(seconds=10),
    max_backoff=timedelta(minutes=2),
)


@dataclass
class Sink:
    """Records the batches a poll loop hands off.

    Attributes:
        batches: The batches received.
    """

    batches: list[list[Event]] = field(default_factory=list[list[Event]])

    async def __call__(self, events: Sequence[Event]) -> None:
        """Record a batch.

        Args:
            events: The batch.
        """
        self.batches.append(list(events))


class FlakyError(Exception):
    """An upstream failure the tests classify as pushback."""


class FlakySource:
    """An event source that fails a set number of times before answering."""

    def __init__(self, failures: int) -> None:
        """Create a source.

        Args:
            failures: How many polls fail before one succeeds.
        """
        self.failures = failures
        self.inner = InMemoryEventSource()

    async def poll(self, cursor: str | None) -> EventPage:
        """Fail while failures remain, then read the inner source.

        Args:
            cursor: The cursor.

        Returns:
            The inner source's page.

        Raises:
            FlakyError: While failures remain.
        """
        if self.failures > 0:
            self.failures -= 1
            raise FlakyError
        return await self.inner.poll(cursor)


def flaky_pushback(error: Exception) -> Pushback | None:
    """Call `FlakyError` pushback that asks for a 45 second wait.

    Args:
        error: The error.

    Returns:
        The pushback, or None for any other error.
    """
    if isinstance(error, FlakyError):
        return Pushback(cause="flaky", retry_after=timedelta(seconds=45))
    return None


def event(event_id: str) -> Event:
    """Build an event.

    Args:
        event_id: Its ID.

    Returns:
        The event.
    """
    return Event(event_id, AgentId("a"), WakeReason.COMMENT, EPOCH)


async def test_the_loop_is_a_supervisor_poller(tmp_path: Path) -> None:
    """A loop drives through the supervisor's interface and waits zero while pages remain."""
    source = InMemoryEventSource(page_size=1)
    source.publish(event("1"), event("2"))
    sink = Sink()
    poller: Poller = PollLoop(source, CursorFile(tmp_path / "c"), sink, schedule=SCHEDULE)

    assert poller.interval == timedelta(seconds=30)
    await poller.poll_once()
    assert poller.interval == timedelta(0)
    await poller.poll_once()
    assert poller.interval == timedelta(seconds=30)
    assert [[e.event_id for e in batch] for batch in sink.batches] == [["1"], ["2"]]


async def test_the_loop_raises_what_is_not_pushback(tmp_path: Path) -> None:
    """Without a classifier every error propagates and the cursor is untouched."""
    cursors = CursorFile(tmp_path / "c")
    loop = PollLoop(FlakySource(1), cursors, Sink(), schedule=SCHEDULE)

    with pytest.raises(FlakyError):
        await loop.poll_once()

    assert cursors.load() is None


async def test_the_loop_backs_off_past_a_short_retry_after(tmp_path: Path) -> None:
    """Pushback waits the longer of Retry-After and the backoff, and success resets it."""
    loop = PollLoop(
        FlakySource(5),
        CursorFile(tmp_path / "c"),
        Sink(),
        classify=flaky_pushback,
        schedule=SCHEDULE,
        timing=PollTiming(clock=ManualClock()),
    )

    waits: list[timedelta] = []
    for _ in range(6):
        await loop.poll_once()
        waits.append(loop.interval)

    assert waits == [
        timedelta(seconds=45),
        timedelta(seconds=45),
        timedelta(seconds=45),
        timedelta(seconds=80),
        timedelta(minutes=2),
        timedelta(seconds=30),
    ]


async def test_a_retry_at_is_measured_on_the_injected_clock(tmp_path: Path) -> None:
    """A Retry-After given as a time waits until that time on the loop's clock."""
    clock = ManualClock()

    def until_later(error: Exception) -> Pushback | None:
        """Ask to retry 90 seconds after the clock's start.

        Args:
            error: The error.

        Returns:
            The pushback.
        """
        return Pushback(cause=type(error).__name__, retry_at=EPOCH + timedelta(seconds=90))

    loop = PollLoop(
        FlakySource(2),
        CursorFile(tmp_path / "c"),
        Sink(),
        classify=until_later,
        schedule=SCHEDULE,
        timing=PollTiming(clock=clock),
    )

    await loop.poll_once()
    first = loop.interval
    clock.advance(timedelta(seconds=80))
    await loop.poll_once()

    assert first == timedelta(seconds=90)
    assert loop.interval == timedelta(seconds=20)


def test_the_cursor_file_reads_a_blank_file_as_no_cursor(tmp_path: Path) -> None:
    """A file holding only whitespace is no cursor."""
    path = tmp_path / "c"
    path.write_text("\n", encoding="utf-8")

    assert CursorFile(path).load() is None


def test_exponential_backoff_doubles_to_its_cap_without_overflowing() -> None:
    """The wait doubles per failure, stops at the cap, and survives absurd failure counts."""
    waits = [
        exponential_backoff(n, base=timedelta(minutes=1), cap=timedelta(minutes=15)).total_seconds()
        for n in (1, 2, 3, 4, 5, 10_000)
    ]

    assert waits == [60, 120, 240, 480, 900, 900]


async def test_the_shaped_sink_holds_a_poll_page_for_the_debounce(tmp_path: Path) -> None:
    """A page of events reaches the queue as one wake, claimable after the debounce."""
    clock = ManualClock()
    queue = InMemoryLockQueue(clock)

    async def policy(_agent_id: AgentId) -> TrafficPolicy:
        """Give the default policy.

        Returns:
            The policy.
        """
        return TrafficPolicy()

    shaper = TrafficShaper(queue, InMemoryTrafficStore(), policy, clock)
    source = InMemoryEventSource()
    source.publish(event("1"), event("2"))
    loop = PollLoop(source, CursorFile(tmp_path / "c"), shaped_sink(shaper))
    await loop.poll_once()
    assert await queue.claim("w", timedelta(minutes=1)) is None
    clock.advance(TrafficPolicy().debounce)
    lease = await queue.claim("w", timedelta(minutes=1))
    assert lease is not None
    assert [e.event_id for e in lease.wake.events] == ["1", "2"]
