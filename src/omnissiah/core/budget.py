"""Pure logic for the global daily budget: the budget day, its reset and its alarms.

The budget is one ledger shared by every SME. It resets at midnight UTC, so a budget day is
a UTC calendar date. Alarms fire once a day each, when the day's settled spend first
reaches 50%, 80% and 100% of the cap. Stores such as `SqliteBudget` keep the ledger; this
module decides what a day is and which alarms an amount of spend has crossed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

MICRO_USD_PER_USD = 1_000_000
BUDGET_ALARM_PERCENTS = (50, 80, 100)


@dataclass(frozen=True, slots=True)
class BudgetAlarm:
    """The day's settled spend reached a share of the daily cap.

    Attributes:
        day: The budget day, a UTC date.
        percent: The share of the cap that was reached, one of `BUDGET_ALARM_PERCENTS`.
        spent_micro_usd: The day's settled spend when the alarm fired, in millionths of a
            US dollar.
        cap_micro_usd: The daily cap, in millionths of a US dollar.
    """

    day: date
    percent: int
    spent_micro_usd: int
    cap_micro_usd: int


def usd_to_micro(usd: float) -> int:
    """Convert US dollars to whole millionths of a US dollar.

    Args:
        usd: The amount in US dollars.

    Returns:
        The amount in millionths of a US dollar, rounded to the nearest.
    """
    return round(usd * MICRO_USD_PER_USD)


def budget_day(now: datetime) -> date:
    """Name the budget day a moment falls in.

    Args:
        now: The moment, which must carry a time zone.

    Returns:
        The UTC calendar date.
    """
    return now.astimezone(UTC).date()


def next_budget_reset(now: datetime) -> datetime:
    """Give the moment the budget next resets.

    Args:
        now: The current moment, which must carry a time zone.

    Returns:
        The next midnight UTC after `now`.
    """
    return datetime.combine(budget_day(now) + timedelta(days=1), time(), tzinfo=UTC)


def reached_alarm_percents(spent_micro_usd: int, cap_micro_usd: int) -> tuple[int, ...]:
    """List the alarm thresholds an amount of spend has reached.

    Args:
        spent_micro_usd: The day's settled spend, in millionths of a US dollar.
        cap_micro_usd: The daily cap, in millionths of a US dollar.

    Returns:
        Every percent in `BUDGET_ALARM_PERCENTS` the spend is at or past, in order.

    Raises:
        ValueError: If the cap is not positive or the spend is negative.
    """
    if cap_micro_usd <= 0:
        msg = "cap must be positive"
        raise ValueError(msg)
    if spent_micro_usd < 0:
        msg = "spend must be non-negative"
        raise ValueError(msg)
    return tuple(
        percent
        for percent in BUDGET_ALARM_PERCENTS
        if spent_micro_usd * 100 >= cap_micro_usd * percent
    )
