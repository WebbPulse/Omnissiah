"""Tests for the pure stall guard that stands in for a subagent turn cap."""

from __future__ import annotations

import pytest

from omnissiah.core.stall import (
    CALL_TEXT_LIMIT,
    DEFAULT_IDLE_LIMIT,
    DEFAULT_REPEAT_LIMIT,
    Stall,
    StallGuard,
    StallLimits,
    ToolCall,
)

READ = ToolCall.of("Read", {"file_path": "a.py"})


def test_the_defaults_are_named_and_sensible() -> None:
    """The guard defaults to five repeats and forty calls without progress."""
    limits = StallGuard().limits

    assert (limits.repeats, limits.idle_calls) == (DEFAULT_REPEAT_LIMIT, DEFAULT_IDLE_LIMIT)
    assert (DEFAULT_REPEAT_LIMIT, DEFAULT_IDLE_LIMIT) == (5, 40)


def test_equal_inputs_make_equal_calls() -> None:
    """Key order does not matter when comparing calls."""
    assert ToolCall.of("Edit", {"a": 1, "b": 2}) == ToolCall.of("Edit", {"b": 2, "a": 1})
    assert ToolCall.of("Edit", {"a": 1}) != ToolCall.of("Write", {"a": 1})


def test_a_long_call_is_clipped_when_described() -> None:
    """A call's description is cut to the limit."""
    long = ToolCall.of("Write", {"content": "x" * 500})

    assert READ.describe() == 'Read {"file_path": "a.py"}'
    assert long.describe().endswith("...")
    assert len(long.describe()) == CALL_TEXT_LIMIT + 3


def test_the_guard_fires_on_repeated_identical_calls() -> None:
    """The same call N times in a row stalls, even while the worktree changes."""
    guard = StallGuard(StallLimits(repeats=3, idle_calls=100, recent=2))

    verdicts = [guard.observe(READ, f"fp-{index}") for index in range(3)]

    assert verdicts[:2] == [None, None]
    stall = verdicts[2]
    assert isinstance(stall, Stall)
    assert stall.reason == "repeated Read 3\N{MULTIPLICATION SIGN}"
    assert stall.recent == (READ, READ)
    assert stall.errors == (stall.reason, f"last calls: {READ.describe()} | {READ.describe()}")


def test_a_different_call_resets_the_repeat_count() -> None:
    """Interleaved calls never count as repeats."""
    guard = StallGuard(StallLimits(repeats=2, idle_calls=100))
    other = ToolCall.of("Read", {"file_path": "b.py"})

    verdicts = [guard.observe(call, str(index)) for index, call in enumerate([READ, other] * 3)]

    assert verdicts == [None] * 6


def test_the_guard_fires_when_the_worktree_stops_changing() -> None:
    """M calls with the same fingerprint stall, and a change resets the count."""
    guard = StallGuard(StallLimits(repeats=100, idle_calls=3))
    calls = [ToolCall.of("Grep", {"pattern": str(index)}) for index in range(6)]

    early = [guard.observe(calls[0], "a"), guard.observe(calls[1], "a")]
    progressed = guard.observe(calls[2], "b")
    rest = [guard.observe(call, "b") for call in calls[3:5]]

    assert early == [None, None]
    assert progressed is None
    assert rest[0] is None
    stall = rest[1]
    assert stall is not None
    assert stall.reason == "no worktree change in 3 tool calls"
    assert stall.recent[-1] == calls[4]


@pytest.mark.parametrize("limits", [{"repeats": 0}, {"idle_calls": 0}, {"recent": 0}])
def test_limits_below_one_are_refused(limits: dict[str, int]) -> None:
    """Every limit must be at least one."""
    with pytest.raises(ValueError, match="at least 1"):
        StallLimits(**limits)
