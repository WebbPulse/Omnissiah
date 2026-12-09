"""Tests for the capped, backed-off retry policy for failing wakes."""

from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from omnissiah.core import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_RETRY_BASE_DELAY,
    DEFAULT_RETRY_MAX_DELAY,
    RetryPolicy,
)


def test_the_default_policy_doubles_then_gives_up() -> None:
    """The defaults wait 5, 10 and 20 minutes, then abandon the fourth failure."""
    policy = RetryPolicy()
    delays = [policy.retry_delay(n) for n in range(1, DEFAULT_MAX_ATTEMPTS + 1)]
    assert delays == [
        DEFAULT_RETRY_BASE_DELAY,
        DEFAULT_RETRY_BASE_DELAY * 2,
        DEFAULT_RETRY_BASE_DELAY * 4,
        None,
    ]


def test_a_single_attempt_policy_never_retries() -> None:
    """With one attempt, the first failure abandons the wake."""
    assert RetryPolicy(max_attempts=1).retry_delay(1) is None


@given(
    attempts=st.integers(min_value=2, max_value=10_000),
    failures=st.integers(min_value=1, max_value=10_000),
)
def test_delays_stay_between_base_and_ceiling(attempts: int, failures: int) -> None:
    """Every retry waits at least the base delay and at most the ceiling, without overflow."""
    policy = RetryPolicy(max_attempts=attempts)
    delay = policy.retry_delay(failures)
    if failures >= attempts:
        assert delay is None
    else:
        assert delay is not None
        assert DEFAULT_RETRY_BASE_DELAY <= delay <= DEFAULT_RETRY_MAX_DELAY


def test_a_huge_ceiling_does_not_overflow() -> None:
    """Doubling toward the largest timedelta stops at the ceiling instead of overflowing."""
    policy = RetryPolicy(max_attempts=10_000, max_delay=timedelta.max)
    assert policy.retry_delay(9_999) == timedelta.max


def test_rejects_a_failure_count_below_one() -> None:
    """A retry delay is only defined after at least one failure."""
    with pytest.raises(ValueError, match="failures"):
        RetryPolicy().retry_delay(0)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"max_attempts": 0}, "max_attempts"),
        ({"base_delay": timedelta(0)}, "base_delay"),
        ({"max_delay": timedelta(minutes=1)}, "max_delay"),
    ],
)
def test_rejects_an_invalid_policy(changes: dict[str, object], message: str) -> None:
    """Invalid attempt caps and delays are refused."""
    with pytest.raises(ValueError, match=message):
        RetryPolicy(**changes)  # pyright: ignore[reportArgumentType]
