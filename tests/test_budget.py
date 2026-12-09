"""Tests for the daily budget's day, reset and alarm thresholds."""

from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from hypothesis import given
from hypothesis import strategies as st

from omnissiah.core.budget import (
    BUDGET_ALARM_PERCENTS,
    budget_day,
    next_budget_reset,
    reached_alarm_percents,
    usd_to_micro,
)


def test_the_budget_day_is_the_utc_date() -> None:
    """A moment late in the evening west of UTC falls on the next UTC day."""
    pacific = timezone(timedelta(hours=-8))
    assert budget_day(datetime(2026, 3, 1, 20, 0, tzinfo=pacific)) == date(2026, 3, 2)


def test_the_budget_resets_at_the_next_utc_midnight() -> None:
    """The reset is the midnight that ends the current UTC day."""
    assert next_budget_reset(datetime(2026, 3, 1, 23, 59, tzinfo=UTC)) == datetime(
        2026, 3, 2, tzinfo=UTC
    )
    assert next_budget_reset(datetime(2026, 3, 2, tzinfo=UTC)) == datetime(2026, 3, 3, tzinfo=UTC)


def test_dollars_convert_to_whole_millionths() -> None:
    """Five dollars is five million micro-dollars."""
    assert usd_to_micro(5.0) == 5_000_000
    assert usd_to_micro(0.1234567) == 123_457


@pytest.mark.parametrize(
    ("spent", "expected"),
    [
        (0, ()),
        (49, ()),
        (50, (50,)),
        (79, (50,)),
        (80, (50, 80)),
        (100, (50, 80, 100)),
        (250, (50, 80, 100)),
    ],
)
def test_alarm_thresholds_are_reached_at_50_80_and_100_percent(
    spent: int, expected: tuple[int, ...]
) -> None:
    """Each threshold is reached once spend is at or past its share of the cap."""
    assert reached_alarm_percents(spent, 100) == expected


@given(
    cap=st.integers(min_value=1, max_value=10**9),
    spent=st.integers(min_value=0, max_value=2 * 10**9),
)
def test_reached_alarms_are_a_prefix_of_the_thresholds(cap: int, spent: int) -> None:
    """More spend only ever adds alarms, in threshold order."""
    reached = reached_alarm_percents(spent, cap)
    assert reached == BUDGET_ALARM_PERCENTS[: len(reached)]
    assert (100 in reached) == (spent >= cap)


def test_alarm_thresholds_reject_a_non_positive_cap_or_negative_spend() -> None:
    """A cap of zero or a negative spend is an error."""
    with pytest.raises(ValueError, match="cap"):
        reached_alarm_percents(0, 0)
    with pytest.raises(ValueError, match="spend"):
        reached_alarm_percents(-1, 10)
