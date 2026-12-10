"""Pure logic for the daily budgets: the budget day, its reset, its alarms and notices.

There is one global daily ceiling shared by every SME, and each manifest scope may have
its own daily budget beneath it (Decision, Tyler, 2026-12-09). A turn reserves against the
ceiling and against the budget of every scope its SME serves; the ad-hoc SME serves no
scope and charges the ceiling only. Every budget resets at midnight UTC, so a budget day
is a UTC calendar date. Alarms fire once a day each, when a budget's settled spend first
reaches 50%, 80% and 100% of its cap. Stores such as `SqliteBudget` keep the ledger; this
module decides what a day is, which alarms an amount of spend has crossed, and what an
SME paused at a cap tells the issue it was working on.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from omnissiah.core.models import BudgetRefusal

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
        scope_id: The manifest scope whose budget it is, or None for the global ceiling.
    """

    day: date
    percent: int
    spent_micro_usd: int
    cap_micro_usd: int
    scope_id: str | None = None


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


def micro_to_usd(micro_usd: int) -> float:
    """Convert whole millionths of a US dollar to US dollars.

    Args:
        micro_usd: The amount in millionths of a US dollar.

    Returns:
        The amount in US dollars.
    """
    return micro_usd / MICRO_USD_PER_USD


def micro_to_usd_text(micro_usd: int) -> str:
    """Format an amount for people, in US dollars and cents.

    Args:
        micro_usd: The amount in millionths of a US dollar.

    Returns:
        The amount such as `$12.50`.
    """
    return f"${micro_usd / MICRO_USD_PER_USD:,.2f}"


def budget_pause_comment(refusal: BudgetRefusal) -> str:
    """Write the comment an SME posts on an issue when a daily cap pauses it.

    Args:
        refusal: The refused reservation, naming the cap and when it resets.

    Returns:
        The comment body, naming the cap that was hit and when it resets.
    """
    cap = (
        "the global daily budget ceiling"
        if refusal.scope_id is None
        else f"the daily budget of scope `{refusal.scope_id}`"
    )
    resets = refusal.resets_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return (
        f"Pausing work here: {cap} has been reached. It resets at {resets}, and I will "
        "pick this up again then, or sooner if the budget is raised."
    )
