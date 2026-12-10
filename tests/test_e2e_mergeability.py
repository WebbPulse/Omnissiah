"""Tests for waiting on a live forge to compute a pull request's mergeability."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Final

import pytest

from omnissiah.core import Actor, ActorKind, MergeState, PullRequest
from tests.e2e.mergeability import await_mergeability

pytestmark = pytest.mark.anyio

NUMBER: Final = 21
OPENED: Final = PullRequest(
    number=NUMBER,
    title="Contract merge",
    url=f"https://github.com/example/sandbox/pull/{NUMBER}",
    head_ref="contract-merge",
    base_ref="contract-base",
    head_sha="a" * 40,
    head_repo_id=1,
    base_repo_id=1,
    author=Actor("omnissiah[bot]", "Omnissiah", ActorKind.APP),
)


@dataclass
class ScriptedForge:
    """Reports a scripted sequence of merge states, repeating the last one."""

    states: list[MergeState | None]
    reads: int = 0

    async def get_pull_request(self, number: int) -> PullRequest:
        """Return the pull request with the next scripted merge state.

        Args:
            number: The pull request number.

        Returns:
            The pull request.
        """
        state = self.states[min(self.reads, len(self.states) - 1)]
        self.reads += 1
        return replace(OPENED, number=number, merge_state=state)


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


async def test_a_computed_state_returns_without_sleeping() -> None:
    """A pull request whose mergeability is already known is returned at once."""
    forge, time = ScriptedForge([MergeState.CLEAN]), FakeTime()
    read = await await_mergeability(forge, NUMBER, sleep=time.sleep, clock=time.clock)
    assert read.merge_state is MergeState.CLEAN
    assert time.slept == []


async def test_unknown_is_polled_with_backoff_until_computed() -> None:
    """Unknown reads are retried with doubling delays until the state settles."""
    unknown = MergeState.UNKNOWN
    forge = ScriptedForge([unknown, unknown, unknown, MergeState.BLOCKED])
    time = FakeTime()
    read = await await_mergeability(forge, NUMBER, sleep=time.sleep, clock=time.clock)
    assert read.merge_state is MergeState.BLOCKED
    assert time.slept == [0.5, 1.0, 2.0]
    assert forge.reads == 4


async def test_a_missing_state_counts_as_computed() -> None:
    """A forge that does not report mergeability at all is not waited on."""
    forge, time = ScriptedForge([None]), FakeTime()
    read = await await_mergeability(forge, NUMBER, sleep=time.sleep, clock=time.clock)
    assert read.merge_state is None
    assert time.slept == []


async def test_backoff_is_capped_and_never_sleeps_past_the_deadline() -> None:
    """Delays stop doubling at the cap, and the last sleep ends at the deadline."""
    forge, time = ScriptedForge([MergeState.UNKNOWN]), FakeTime()
    with pytest.raises(TimeoutError):
        await await_mergeability(forge, NUMBER, within=20.0, sleep=time.sleep, clock=time.clock)
    assert time.slept == [0.5, 1.0, 2.0, 4.0, 8.0, 4.5]
    assert time.now == pytest.approx(20.0)


async def test_timeout_names_the_pull_request_and_the_wait() -> None:
    """A pull request that stays unknown fails with a message naming it and the timeout."""
    forge, time = ScriptedForge([MergeState.UNKNOWN]), FakeTime()
    with pytest.raises(TimeoutError, match=r"pull request 21 mergeability as unknown after 60s"):
        await await_mergeability(forge, NUMBER, sleep=time.sleep, clock=time.clock)
