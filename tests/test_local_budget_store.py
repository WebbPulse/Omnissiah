"""Tests for `SqliteBudget`, the local-mode global daily budget."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.core import AgentId, Budget
from omnissiah.local import budget_store
from omnissiah.local.budget_store import SqliteBudget
from tests.fakes import EPOCH, ManualClock

if TYPE_CHECKING:
    from pathlib import Path

    from omnissiah.core.budget import BudgetAlarm

pytestmark = pytest.mark.anyio

ALPHA = AgentId("alpha")
BETA = AgentId("beta")
CAP = 1_000


def store(
    tmp_path: Path, clock: ManualClock, alarms: list[BudgetAlarm] | None = None
) -> SqliteBudget:
    """Open a budget with a cap of 1000 micro-dollars, recording alarms if asked.

    Args:
        tmp_path: The data directory.
        clock: The clock that decides the budget day.
        alarms: Collects each alarm, or None to only log them.

    Returns:
        The budget.
    """
    recorded = alarms

    async def on_alarm(alarm: BudgetAlarm) -> None:
        """Record an alarm.

        Args:
            alarm: The alarm.
        """
        if recorded is not None:
            recorded.append(alarm)

    return SqliteBudget(tmp_path, CAP, clock=clock, on_alarm=on_alarm)


def test_it_is_a_budget(tmp_path: Path) -> None:
    """The store satisfies the core `Budget` protocol."""
    budget: Budget = SqliteBudget(tmp_path, CAP, clock=ManualClock())
    assert budget is not None


def test_rejects_a_cap_that_is_not_positive(tmp_path: Path) -> None:
    """A zero cap is an error; the kill switch is how to stop everything."""
    with pytest.raises(ValueError, match="positive"):
        SqliteBudget(tmp_path, 0, clock=ManualClock())


async def test_reservations_never_commit_past_the_cap(tmp_path: Path) -> None:
    """A reservation that would pass the cap is refused, and nothing is held for it."""
    budget = store(tmp_path, ManualClock())
    assert await budget.reserve(ALPHA, 600) is not None
    assert await budget.reserve(BETA, 500) is None
    assert await budget.remaining_micro_usd() == 400
    assert await budget.reserve(BETA, 400) is not None
    assert await budget.remaining_micro_usd() == 0
    assert await budget.reserve(BETA, 1) is None


async def test_concurrent_reservations_from_two_processes_share_the_cap(tmp_path: Path) -> None:
    """Two stores on one database never commit more than the cap between them."""
    clock = ManualClock()
    first, second = store(tmp_path, clock), store(tmp_path, clock)
    granted = await asyncio.gather(
        *(budget.reserve(ALPHA, 300) for budget in (first, second) for _ in range(4))
    )
    assert sum(r is not None for r in granted) == 3
    assert await first.remaining_micro_usd() == 100


async def test_settling_replaces_the_reservation_with_the_spend(tmp_path: Path) -> None:
    """Unspent reservation is returned, and the spend counts against the day."""
    budget = store(tmp_path, ManualClock())
    reservation = await budget.reserve(ALPHA, 600)
    assert reservation is not None
    await budget.settle(reservation, 150)
    assert await budget.remaining_micro_usd() == 850
    assert await budget.spent_micro_usd() == 150


async def test_settling_twice_has_no_further_effect(tmp_path: Path) -> None:
    """A second settlement of the same reservation is ignored."""
    budget = store(tmp_path, ManualClock())
    reservation = await budget.reserve(ALPHA, 600)
    assert reservation is not None
    await budget.settle(reservation, 150)
    await budget.settle(reservation, 900)
    assert await budget.spent_micro_usd() == 150


async def test_overspend_is_recorded_and_blocks_further_reservations(tmp_path: Path) -> None:
    """A turn that spends past its reservation still counts in full."""
    budget = store(tmp_path, ManualClock())
    reservation = await budget.reserve(ALPHA, 100)
    assert reservation is not None
    await budget.settle(reservation, 1_200)
    assert await budget.remaining_micro_usd() == 0
    assert await budget.reserve(BETA, 1) is None


async def test_the_budget_resets_at_midnight_utc(tmp_path: Path) -> None:
    """A new UTC day starts with the whole cap, and survives reopening the database."""
    clock = ManualClock(EPOCH + timedelta(hours=23))
    budget = store(tmp_path, clock)
    reservation = await budget.reserve(ALPHA, CAP)
    assert reservation is not None
    assert await budget.reserve(BETA, 1) is None
    clock.advance(timedelta(hours=1))
    reopened = store(tmp_path, clock)
    assert await reopened.remaining_micro_usd() == CAP
    await reopened.settle(reservation, 700)
    assert await reopened.remaining_micro_usd() == CAP
    assert await reopened.spent_micro_usd() == 0


async def test_alarms_fire_once_each_at_50_80_and_100_percent(tmp_path: Path) -> None:
    """Each threshold fires the first time settled spend reaches it, and never again."""
    alarms: list[BudgetAlarm] = []
    budget = store(tmp_path, ManualClock(), alarms)
    for spent in (400, 150, 300, 50, 100):
        reservation = await budget.reserve(ALPHA, spent)
        assert reservation is not None
        await budget.settle(reservation, spent)
    fired = [(alarm.percent, alarm.spent_micro_usd) for alarm in alarms]
    assert fired == [(50, 550), (80, 850), (100, 1_000)]
    assert all(alarm.cap_micro_usd == CAP and alarm.day == EPOCH.date() for alarm in alarms)


async def test_one_settlement_can_fire_several_alarms(tmp_path: Path) -> None:
    """A single large turn crosses every threshold it passes."""
    alarms: list[BudgetAlarm] = []
    budget = store(tmp_path, ManualClock(), alarms)
    reservation = await budget.reserve(ALPHA, 900)
    assert reservation is not None
    await budget.settle(reservation, 900)
    assert [alarm.percent for alarm in alarms] == [50, 80]


async def test_alarms_do_not_repeat_after_a_restart_but_do_the_next_day(tmp_path: Path) -> None:
    """Fired alarms are durable for their day, and a new day can fire them again."""
    clock = ManualClock()
    alarms: list[BudgetAlarm] = []
    first = store(tmp_path, clock, alarms)
    reservation = await first.reserve(ALPHA, 600)
    assert reservation is not None
    await first.settle(reservation, 600)
    second = store(tmp_path, clock, alarms)
    reservation = await second.reserve(ALPHA, 10)
    assert reservation is not None
    await second.settle(reservation, 10)
    assert [alarm.percent for alarm in alarms] == [50]
    clock.advance(timedelta(days=1))
    reservation = await second.reserve(ALPHA, 500)
    assert reservation is not None
    await second.settle(reservation, 500)
    assert [(alarm.percent, alarm.day) for alarm in alarms] == [
        (50, EPOCH.date()),
        (50, (EPOCH + timedelta(days=1)).date()),
    ]


async def test_alarms_are_logged_and_a_failing_hook_does_not_raise(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The 100% alarm logs as an error, and a hook that raises is logged instead."""

    async def broken(alarm: BudgetAlarm) -> None:
        """Fail on every alarm.

        Args:
            alarm: The alarm.

        Raises:
            RuntimeError: Always.
        """
        msg = f"pager down at {alarm.percent}"
        raise RuntimeError(msg)

    budget = SqliteBudget(tmp_path, CAP, clock=ManualClock(), on_alarm=broken)
    caplog.set_level(logging.WARNING, logger=budget_store.__name__)
    reservation = await budget.reserve(ALPHA, CAP)
    assert reservation is not None
    await budget.settle(reservation, CAP)
    alarm_levels = [r.levelno for r in caplog.records if r.getMessage() == "daily budget alarm"]
    assert alarm_levels == [logging.WARNING, logging.WARNING, logging.ERROR]
    assert "the budget alarm hook failed" in caplog.text


async def test_rejects_negative_amounts(tmp_path: Path) -> None:
    """Negative reservations and spends are errors."""
    budget = store(tmp_path, ManualClock())
    with pytest.raises(ValueError, match="non-negative"):
        await budget.reserve(ALPHA, -1)
    reservation = await budget.reserve(ALPHA, 1)
    assert reservation is not None
    with pytest.raises(ValueError, match="non-negative"):
        await budget.settle(reservation, -1)
