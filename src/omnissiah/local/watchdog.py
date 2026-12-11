"""A heartbeat watchdog that ends a hung local-mode process so its service manager restarts it.

The service manager (launchd's `KeepAlive`, systemd's `Restart=always`) restarts the
process whenever it exits, but cannot see a process that is alive and stuck. So the
event loop beats a `HangDetector` on an interval, and a daemon thread checks the beat
on the same interval. When no beat has arrived within the timeout, because the loop is
blocked on a synchronous call or deadlocked, the thread logs the hang and ends the
process with `EXIT_HUNG`. The restarted process releases the leases the hung one held
(`omnissiah.local.recovery`) and resumes its SMEs' wakes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

EXIT_HUNG = 75
DEFAULT_HANG_TIMEOUT = timedelta(minutes=2)
DEFAULT_BEAT_INTERVAL = timedelta(seconds=10)

type MonotonicClock = Callable[[], float]
type HangHandler = Callable[[float], None]
type Sleep = Callable[[float], Awaitable[None]]


def exit_hung(age: float) -> None:
    """Log the hang and end the process at once, so the service manager restarts it.

    Args:
        age: How long the event loop has been silent, in seconds.
    """
    logger.critical(
        "event loop silent past the watchdog timeout; exiting for a restart",
        extra={"silent_seconds": round(age, 1)},
    )
    sys.stderr.write(f"omnissiah: hung for {age:.0f}s; exiting so the service restarts it\n")
    sys.stderr.flush()
    os._exit(EXIT_HUNG)


@dataclass(frozen=True, slots=True)
class WatchdogConfig:
    """How the watchdog decides the process is hung.

    Attributes:
        timeout: How long the event loop may go without a beat.
        interval: How often the loop beats and the thread checks. Must be shorter than
            `timeout`.
    """

    timeout: timedelta = DEFAULT_HANG_TIMEOUT
    interval: timedelta = DEFAULT_BEAT_INTERVAL

    def __post_init__(self) -> None:
        """Validate the configuration.

        Raises:
            ValueError: If a duration is not positive or the interval is not shorter than
                the timeout.
        """
        if self.timeout <= timedelta(0) or self.interval <= timedelta(0):
            msg = "watchdog timeout and interval must be positive"
            raise ValueError(msg)
        if self.interval >= self.timeout:
            msg = "watchdog interval must be shorter than its timeout"
            raise ValueError(msg)


class HangDetector:
    """Tracks the last heartbeat and fires once when it is older than the timeout.

    Safe to beat from the event loop and check from another thread.
    """

    def __init__(
        self, timeout: timedelta, on_hang: HangHandler, clock: MonotonicClock = time.monotonic
    ) -> None:
        """Create the detector, counting a first beat now.

        Args:
            timeout: How long may pass without a beat.
            on_hang: Called once, with the silence in seconds, when the timeout passes.
            clock: A monotonic clock in seconds.
        """
        self._timeout = timeout.total_seconds()
        self._on_hang = on_hang
        self._clock = clock
        self._lock = threading.Lock()
        self._last = clock()
        self._fired = False

    @property
    def fired(self) -> bool:
        """Whether the hang handler has been called."""
        return self._fired

    def beat(self) -> None:
        """Record that the event loop is alive."""
        with self._lock:
            self._last = self._clock()

    def age(self) -> float:
        """Measure the time since the last beat.

        Returns:
            The seconds since the last beat.
        """
        with self._lock:
            return self._clock() - self._last

    def check(self) -> bool:
        """Fire the hang handler if the last beat is older than the timeout.

        Returns:
            True if the process is, or was already found, hung.
        """
        with self._lock:
            if self._fired:
                return True
            age = self._clock() - self._last
            if age <= self._timeout:
                return False
            self._fired = True
        self._on_hang(age)
        return True


async def _asyncio_sleep(seconds: float) -> None:
    """Sleep on the event loop.

    Args:
        seconds: How long to sleep.
    """
    await asyncio.sleep(seconds)


@dataclass(slots=True)
class Watchdog:
    """Beats a `HangDetector` from the event loop and checks it from a daemon thread.

    Attributes:
        config: The timeout and interval.
        on_hang: Called once when the process is found hung. Defaults to `exit_hung`.
        clock: A monotonic clock in seconds.
        sleep: Waits between beats on the event loop.
    """

    config: WatchdogConfig = field(default_factory=WatchdogConfig)
    on_hang: HangHandler = exit_hung
    clock: MonotonicClock = time.monotonic
    sleep: Sleep = _asyncio_sleep
    detector: HangDetector = field(init=False)
    _stopped: threading.Event = field(init=False, default_factory=threading.Event)
    _thread: threading.Thread | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        """Create the detector."""
        self.detector = HangDetector(self.config.timeout, self.on_hang, self.clock)

    def start(self) -> None:
        """Start the checking thread, counting a beat now."""
        self.detector.beat()
        self._thread = threading.Thread(target=self._check_forever, name="watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop the checking thread and wait for it to end."""
        self._stopped.set()
        if self._thread is not None:
            self._thread.join()

    def _check_forever(self) -> None:
        """Check the detector on the interval until stopped or a hang is found."""
        interval = self.config.interval.total_seconds()
        while not self._stopped.wait(interval):
            if self.detector.check():
                return

    async def beat_forever(self) -> None:
        """Beat the detector on the interval until cancelled."""
        interval = self.config.interval.total_seconds()
        while True:
            self.detector.beat()
            await self.sleep(interval)


async def watched[T](work: Awaitable[T], watchdog: Watchdog) -> T:
    """Await work while the watchdog watches the event loop it runs on.

    Args:
        work: The work, such as `run_up(...)`.
        watchdog: The watchdog.

    Returns:
        What the work returned.
    """
    watchdog.start()
    beating = asyncio.create_task(watchdog.beat_forever(), name="watchdog-heartbeat")
    try:
        return await work
    finally:
        beating.cancel()
        await asyncio.gather(beating, return_exceptions=True)
        watchdog.stop()
