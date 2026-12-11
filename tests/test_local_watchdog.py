"""Tests for the heartbeat watchdog that ends a hung process for its service to restart."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import timedelta

import pytest

from omnissiah.local.watchdog import HangDetector, Watchdog, WatchdogConfig, watched

pytestmark = pytest.mark.anyio

TIMEOUT = timedelta(seconds=30)


class FakeClock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        """Start the clock at zero."""
        self.now = 0.0

    def __call__(self) -> float:
        """Read the clock.

        Returns:
            The current time in seconds.
        """
        return self.now


class Hangs:
    """Records each hang the detector reports."""

    def __init__(self) -> None:
        """Start with no hangs."""
        self.ages: list[float] = []
        self.fired = threading.Event()

    def __call__(self, age: float) -> None:
        """Record a hang.

        Args:
            age: The silence, in seconds.
        """
        self.ages.append(age)
        self.fired.set()


def test_beats_within_the_timeout_never_fire() -> None:
    """A loop that keeps beating is never found hung."""
    clock = FakeClock()
    hangs = Hangs()
    detector = HangDetector(TIMEOUT, hangs, clock)
    for _ in range(10):
        clock.now += 20
        detector.beat()
        assert not detector.check()
    assert hangs.ages == []


def test_silence_past_the_timeout_fires_once() -> None:
    """With no beat for longer than the timeout, the handler runs once with the silence."""
    clock = FakeClock()
    hangs = Hangs()
    detector = HangDetector(TIMEOUT, hangs, clock)
    clock.now = 30
    assert not detector.check()
    clock.now = 31
    assert detector.check()
    clock.now = 90
    assert detector.check()
    assert hangs.ages == [31]
    assert detector.fired


def test_config_requires_an_interval_shorter_than_the_timeout() -> None:
    """A watchdog that would check less often than its timeout is refused."""
    with pytest.raises(ValueError, match="shorter"):
        WatchdogConfig(timeout=timedelta(seconds=5), interval=timedelta(seconds=5))
    with pytest.raises(ValueError, match="positive"):
        WatchdogConfig(timeout=timedelta(0))


def test_thread_fires_when_the_loop_stops_beating() -> None:
    """The checking thread finds a hang from the clock alone, with nothing beating."""
    clock = FakeClock()
    hangs = Hangs()
    config = WatchdogConfig(timeout=timedelta(seconds=1), interval=timedelta(milliseconds=5))
    watchdog = Watchdog(config, on_hang=hangs, clock=clock)
    watchdog.start()
    clock.now = 2
    try:
        assert hangs.fired.wait(timeout=5)
    finally:
        watchdog.stop()
    assert hangs.ages == [2]


async def test_watched_work_beats_and_returns_its_result() -> None:
    """Healthy work finishes with its result and the watchdog never fires."""
    hangs = Hangs()
    config = WatchdogConfig(timeout=timedelta(seconds=5), interval=timedelta(milliseconds=5))

    async def work() -> str:
        """Yield to the loop a few times.

        Returns:
            A marker.
        """
        await asyncio.sleep(0.05)
        return "done"

    assert await watched(work(), Watchdog(config, on_hang=hangs)) == "done"
    assert hangs.ages == []


async def test_a_blocked_event_loop_is_found_hung() -> None:
    """Work that blocks the event loop synchronously stops the beat and trips the watchdog."""
    hangs = Hangs()
    config = WatchdogConfig(timeout=timedelta(milliseconds=50), interval=timedelta(milliseconds=5))

    async def stuck() -> None:
        """Block the loop until the watchdog fires, as a hung keychain read would."""
        await asyncio.sleep(0)
        hangs.fired.wait(timeout=5)

    started = time.monotonic()
    await watched(stuck(), Watchdog(config, on_hang=hangs))
    assert hangs.fired.is_set()
    assert len(hangs.ages) == 1
    assert time.monotonic() - started < 5
