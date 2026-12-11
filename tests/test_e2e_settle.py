"""Tests for polling a live service's read until it settles."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from tests.e2e.settle import await_settled

pytestmark = pytest.mark.anyio


@dataclass
class FakeTime:
    """A clock that advances only when slept on."""

    now: float = 0.0
    slept: list[float] = field(default_factory=list[float])

    def clock(self) -> float:
        """Return the current time.

        Returns:
            Seconds since the fake epoch.
        """
        return self.now

    async def sleep(self, seconds: float) -> None:
        """Advance the clock instead of sleeping.

        Args:
            seconds: How long to sleep.
        """
        self.slept.append(seconds)
        self.now += seconds


@dataclass
class Lagging:
    """Reads back a value only after a number of stale reads."""

    stale: int
    reads: int = 0

    async def read(self) -> list[str]:
        """Read the held values, empty until the stale reads run out.

        Returns:
            The values read.
        """
        self.reads += 1
        return [] if self.reads <= self.stale else ["written"]


async def test_a_lagging_read_is_retried_until_it_shows_the_write() -> None:
    """Stale reads are retried with doubling delays and the first settled read returned."""
    lagging, time = Lagging(stale=2), FakeTime()
    value = await await_settled(
        lagging.read,
        lambda held: "written" in held,
        within=10.0,
        pending="not yet",
        sleep=time.sleep,
        clock=time.clock,
    )
    assert value == ["written"]
    assert time.slept == [0.5, 1.0]
    assert lagging.reads == 3


async def test_a_read_that_never_settles_times_out_naming_what_is_pending() -> None:
    """The timeout ends at the deadline and names the unsettled state and the wait."""
    lagging, time = Lagging(stale=100), FakeTime()
    with pytest.raises(TimeoutError, match=r"ENG-1 still lacks the relation after 10s"):
        await await_settled(
            lagging.read,
            lambda held: "written" in held,
            within=10.0,
            pending="ENG-1 still lacks the relation",
            sleep=time.sleep,
            clock=time.clock,
        )
    assert time.now == pytest.approx(10.0)
