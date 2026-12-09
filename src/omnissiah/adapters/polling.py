"""The poll loop, cursor file and pacing shared by every polling `EventSource`.

Each tracker and forge adapter that polls supplies an `EventSource` and a `Classify`
function that says which of its errors are pushback worth retrying. `PollLoop` does the
rest: it polls, hands the events to a sink, saves the cursor only after the sink accepts
them, and backs off exponentially on pushback, waiting at least as long as an upstream
`Retry-After` asks. Each poll's read runs in a POLL span, and the sink routes each wake
outside it in a ROUTE span, so every polled wake is one trace from routing to its turn
rather than all of a poll's wakes sharing the poll's. Events delivered during a turn
route inside the turn's trace. It satisfies the local supervisor's `Poller` Protocol, so the
supervisor drives it by calling `poll_once` and waiting `interval`.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from omnissiah.core.scheduling import coalesce
from omnissiah.observability import SpanName, traced, wake_fields

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from pathlib import Path

    from omnissiah.core.interfaces import EventSource, LockQueue
    from omnissiah.core.models import Event
    from omnissiah.core.traffic import TrafficShaper

type EventSink = Callable[[Sequence[Event]], Awaitable[None]]
type Clock = Callable[[], datetime]
type Sleep = Callable[[float], Awaitable[None]]
type Classify = Callable[[Exception], Pushback | None]

DEFAULT_POLL_INTERVAL = timedelta(seconds=60)
DEFAULT_MIN_BACKOFF = timedelta(seconds=5)
DEFAULT_MAX_BACKOFF = timedelta(minutes=5)
MAX_DOUBLINGS = 32

logger = logging.getLogger(__name__)


def exponential_backoff(failures: int, *, base: timedelta, cap: timedelta) -> timedelta:
    """Give the wait after a number of failures in a row.

    Args:
        failures: How many attempts in a row have failed, at least one.
        base: The wait after the first failure.
        cap: The longest wait.

    Returns:
        `base` doubled for each failure after the first, capped at `cap`.
    """
    doublings = min(max(failures - 1, 0), MAX_DOUBLINGS)
    return min(base * (2**doublings), cap)


@dataclass(frozen=True, slots=True)
class Pushback:
    """An upstream failure that retrying later can fix, such as a rate limit or a 5xx.

    Attributes:
        cause: What failed the poll, for the log, such as a status code. Never a secret.
        retry_after: How long upstream asked the client to wait, if it said.
        retry_at: When upstream said the client may retry, if it named a time.
    """

    cause: str
    retry_after: timedelta | None = None
    retry_at: datetime | None = None


def no_pushback(error: Exception) -> Pushback | None:  # noqa: ARG001
    """Treat every error as one that retrying cannot fix.

    Args:
        error: The error a poll raised.

    Returns:
        None, so the loop raises the error.
    """
    return None


@dataclass(frozen=True, slots=True)
class PollSchedule:
    """How often to poll, and how to back off when upstream pushes back.

    Attributes:
        interval: The wait between polls that found nothing more to read.
        min_backoff: The wait after the first failed poll in a row.
        max_backoff: The longest wait after failed polls, which double from
            `min_backoff`. A `Retry-After` from upstream is honored even past it.
    """

    interval: timedelta = DEFAULT_POLL_INTERVAL
    min_backoff: timedelta = DEFAULT_MIN_BACKOFF
    max_backoff: timedelta = DEFAULT_MAX_BACKOFF

    def __post_init__(self) -> None:
        """Validate the schedule.

        Raises:
            ValueError: If a wait is not positive, or `min_backoff` exceeds `max_backoff`.
        """
        if min(self.interval, self.min_backoff, self.max_backoff) <= timedelta(0):
            msg = "poll interval and backoffs must be positive"
            raise ValueError(msg)
        if self.min_backoff > self.max_backoff:
            msg = "min_backoff must not exceed max_backoff"
            raise ValueError(msg)

    def backoff(self, failures: int) -> timedelta:
        """Give the wait after a number of failed polls in a row.

        Args:
            failures: How many polls in a row have failed, at least one.

        Returns:
            `min_backoff` doubled for each failure after the first, capped at
            `max_backoff`.
        """
        return exponential_backoff(failures, base=self.min_backoff, cap=self.max_backoff)


def system_clock() -> datetime:
    """Read the system clock.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class PollTiming:
    """The clock and sleep a poll loop uses, replaceable in tests.

    Attributes:
        clock: Returns the current time, for a `Retry-After` given as a time.
        sleep: Waits a number of seconds.
    """

    clock: Clock = system_clock
    sleep: Sleep = asyncio.sleep


class CursorFile:
    """Keeps a poll cursor in one file, as local mode's only poll state.

    The file is written to a temporary sibling and renamed over the old one, so a crash
    leaves either the old cursor or the new one, never half of either. It is readable
    by its owner alone.
    """

    def __init__(self, path: Path) -> None:
        """Bind to a cursor file, which need not exist yet.

        Args:
            path: The file, such as `<data_dir>/standupless-<workspace>.cursor`.
        """
        self._path = path

    def load(self) -> str | None:
        """Read the stored cursor.

        Returns:
            The cursor, or None if none was ever saved or the file is blank.
        """
        try:
            return self._path.read_text(encoding="utf-8").strip() or None
        except FileNotFoundError:
            return None

    def save(self, cursor: str | None) -> None:
        """Store a cursor, replacing the old one.

        Args:
            cursor: The cursor, or None to forget it and start afresh next time.
        """
        if cursor is None:
            self._path.unlink(missing_ok=True)
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        staging = self._path.with_name(f"{self._path.name}.tmp")
        descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(cursor)
            handle.flush()
            os.fsync(handle.fileno())
        staging.replace(self._path)


class PollLoop:
    """Drives an event source: polls it, hands its events off, then saves the cursor.

    The cursor is saved only after the sink accepts the events, so delivery is at least
    once across restarts. Errors `classify` calls pushback back off and retry; any other
    failure propagates. The loop is a local supervisor `Poller`: `interval` is the wait
    the last poll chose.
    """

    def __init__(  # noqa: PLR0913
        self,
        source: EventSource,
        cursors: CursorFile,
        sink: EventSink,
        *,
        classify: Classify = no_pushback,
        schedule: PollSchedule | None = None,
        timing: PollTiming | None = None,
    ) -> None:
        """Create a loop.

        Args:
            source: The event source to poll.
            cursors: Where the cursor is kept between polls and restarts.
            sink: Receives each poll's events, such as `lock_queue_sink`.
            classify: Says which errors from the source are pushback to retry.
            schedule: The poll interval and backoff, or None for the defaults.
            timing: The clock and sleep to use, or None for the system's.
        """
        self._source = source
        self._cursors = cursors
        self._sink = sink
        self._classify = classify
        self._schedule = schedule or PollSchedule()
        self._timing = timing or PollTiming()
        self._failures = 0
        self._next_wait = self._schedule.interval

    @property
    def interval(self) -> timedelta:
        """How long to wait before the next poll, as the last poll chose.

        Zero when the source has more to read, the backoff after a failure, otherwise
        the schedule's interval.
        """
        return self._next_wait

    async def poll_once(self) -> None:
        """Poll once, hand off what it found, save the cursor and choose the next wait.

        Raises:
            Exception: Whatever the source raised that `classify` did not call pushback,
                and whatever the sink raised.
        """
        try:
            with traced(SpanName.POLL):
                page = await self._source.poll(self._cursors.load())
        except Exception as error:
            pushback = self._classify(error)
            if pushback is None:
                raise
            self._next_wait = self._back_off(pushback)
            return
        if page.events:
            await self._sink(page.events)
        self._cursors.save(page.cursor)
        self._failures = 0
        self._next_wait = timedelta(0) if page.has_more else self._schedule.interval

    async def run(self) -> None:
        """Poll until cancelled, sleeping `interval` between polls."""
        while True:
            await self.poll_once()
            await self._timing.sleep(self._next_wait.total_seconds())

    def _back_off(self, pushback: Pushback) -> timedelta:
        """Count a failed poll and give the wait before the next.

        Args:
            pushback: What failed the poll.

        Returns:
            The exponential backoff, or upstream's wait if that is longer.
        """
        self._failures += 1
        delay = self._schedule.backoff(self._failures)
        hint = self._hint(pushback)
        if hint is not None:
            delay = max(delay, hint)
        logger.warning(
            "%s poll failed (%s); retrying in %.0f s (failure %d in a row)",
            type(self._source).__name__,
            pushback.cause,
            delay.total_seconds(),
            self._failures,
        )
        return delay

    def _hint(self, pushback: Pushback) -> timedelta | None:
        """Read how long upstream asked the client to wait.

        Args:
            pushback: What failed the poll.

        Returns:
            The wait, or None if upstream gave none.
        """
        if pushback.retry_after is not None:
            return pushback.retry_after
        if pushback.retry_at is not None:
            return max(pushback.retry_at - self._timing.clock(), timedelta(0))
        return None


def lock_queue_sink(queue: LockQueue) -> EventSink:
    """Build a sink that batches events into wakes and enqueues them.

    Args:
        queue: The queue to enqueue into.

    Returns:
        The sink.
    """

    async def enqueue(events: Sequence[Event]) -> None:
        """Enqueue one wake for each agent the events are for.

        Args:
            events: The events.
        """
        for wake in coalesce(events):
            with traced(SpanName.ROUTE, **wake_fields(wake)):
                await queue.enqueue(wake)

    return enqueue


def shaped_sink(shaper: TrafficShaper) -> EventSink:
    """Build a sink that batches events into wakes and shapes each onto the queue.

    Args:
        shaper: Debounces and rate-limits each agent's wakes before they are enqueued.

    Returns:
        The sink.
    """

    async def enqueue(events: Sequence[Event]) -> None:
        """Shape one wake for each agent the events are for.

        Args:
            events: The events.
        """
        for wake in coalesce(events):
            with traced(SpanName.ROUTE, **wake_fields(wake)):
                await shaper.admit(wake)

    return enqueue
