"""Tests for the daily budget's day, reset and alarm thresholds."""

from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from hypothesis import given
from hypothesis import strategies as st

from omnissiah.core import BudgetRefusal
from omnissiah.core.budget import (
    BUDGET_ALARM_PERCENTS,
    budget_day,
    budget_pause_comment,
    micro_to_usd,
    micro_to_usd_text,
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


def test_micro_usd_converts_back_to_dollars() -> None:
    """Millionths of a dollar read back as dollars, and as text to the cent."""
    assert micro_to_usd(12_500_000) == 12.5
    assert micro_to_usd_text(12_500_000) == "$12.50"
    assert micro_to_usd_text(1_234_567_890) == "$1,234.57"


def test_the_pause_comment_names_the_scope_cap_and_its_reset() -> None:
    """A scope refusal names the scope and the UTC reset time."""
    refusal = BudgetRefusal(scope_id="web", resets_at=datetime(2026, 3, 2, tzinfo=UTC))
    assert budget_pause_comment(refusal) == (
        "Pausing work here: the daily budget of scope `web` has been reached. It resets at "
        "2026-03-02 00:00 UTC, and I will pick this up again then, or sooner if the budget "
        "is raised."
    )


def test_the_pause_comment_names_the_global_ceiling_in_utc() -> None:
    """A global refusal names the ceiling, with a reset given in another zone shown in UTC."""
    pacific = timezone(timedelta(hours=-8))
    refusal = BudgetRefusal(scope_id=None, resets_at=datetime(2026, 3, 1, 16, tzinfo=pacific))
    comment = budget_pause_comment(refusal)
    assert "the global daily budget ceiling has been reached" in comment
    assert "2026-03-02 00:00 UTC" in comment
