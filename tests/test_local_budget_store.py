"""Tests for `SqliteBudget`, the local-mode global daily budget."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import timedelta
from typing import TYPE_CHECKING, cast

import pytest

from omnissiah.core import AgentId, Budget, BudgetRefusal, Reservation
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
    assert isinstance(await budget.reserve(ALPHA, 600), Reservation)
    assert isinstance(await budget.reserve(BETA, 500), BudgetRefusal)
    assert await budget.remaining_micro_usd() == 400
    assert isinstance(await budget.reserve(BETA, 400), Reservation)
    assert await budget.remaining_micro_usd() == 0
    assert isinstance(await budget.reserve(BETA, 1), BudgetRefusal)


async def test_concurrent_reservations_from_two_processes_share_the_cap(tmp_path: Path) -> None:
    """Two stores on one database never commit more than the cap between them."""
    clock = ManualClock()
    first, second = store(tmp_path, clock), store(tmp_path, clock)
    granted = await asyncio.gather(
        *(budget.reserve(ALPHA, 300) for budget in (first, second) for _ in range(4))
    )
    assert sum(isinstance(r, Reservation) for r in granted) == 3
    assert await first.remaining_micro_usd() == 100


async def test_settling_replaces_the_reservation_with_the_spend(tmp_path: Path) -> None:
    """Unspent reservation is returned, and the spend counts against the day."""
    budget = store(tmp_path, ManualClock())
    reservation = await budget.reserve(ALPHA, 600)
    assert isinstance(reservation, Reservation)
    await budget.settle(reservation, 150)
    assert await budget.remaining_micro_usd() == 850
    assert await budget.spent_micro_usd() == 150


async def test_settling_twice_has_no_further_effect(tmp_path: Path) -> None:
    """A second settlement of the same reservation is ignored."""
    budget = store(tmp_path, ManualClock())
    reservation = await budget.reserve(ALPHA, 600)
    assert isinstance(reservation, Reservation)
    await budget.settle(reservation, 150)
    await budget.settle(reservation, 900)
    assert await budget.spent_micro_usd() == 150


async def test_overspend_is_recorded_and_blocks_further_reservations(tmp_path: Path) -> None:
    """A turn that spends past its reservation still counts in full."""
    budget = store(tmp_path, ManualClock())
    reservation = await budget.reserve(ALPHA, 100)
    assert isinstance(reservation, Reservation)
    await budget.settle(reservation, 1_200)
    assert await budget.remaining_micro_usd() == 0
    assert isinstance(await budget.reserve(BETA, 1), BudgetRefusal)


async def test_the_budget_resets_at_midnight_utc(tmp_path: Path) -> None:
    """A new UTC day starts with the whole cap, and survives reopening the database."""
    clock = ManualClock(EPOCH + timedelta(hours=23))
    budget = store(tmp_path, clock)
    reservation = await budget.reserve(ALPHA, CAP)
    assert isinstance(reservation, Reservation)
    assert isinstance(await budget.reserve(BETA, 1), BudgetRefusal)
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
        assert isinstance(reservation, Reservation)
        await budget.settle(reservation, spent)
    fired = [(alarm.percent, alarm.spent_micro_usd) for alarm in alarms]
    assert fired == [(50, 550), (80, 850), (100, 1_000)]
    assert all(alarm.cap_micro_usd == CAP and alarm.day == EPOCH.date() for alarm in alarms)


async def test_one_settlement_can_fire_several_alarms(tmp_path: Path) -> None:
    """A single large turn crosses every threshold it passes."""
    alarms: list[BudgetAlarm] = []
    budget = store(tmp_path, ManualClock(), alarms)
    reservation = await budget.reserve(ALPHA, 900)
    assert isinstance(reservation, Reservation)
    await budget.settle(reservation, 900)
    assert [alarm.percent for alarm in alarms] == [50, 80]


async def test_alarms_do_not_repeat_after_a_restart_but_do_the_next_day(tmp_path: Path) -> None:
    """Fired alarms are durable for their day, and a new day can fire them again."""
    clock = ManualClock()
    alarms: list[BudgetAlarm] = []
    first = store(tmp_path, clock, alarms)
    reservation = await first.reserve(ALPHA, 600)
    assert isinstance(reservation, Reservation)
    await first.settle(reservation, 600)
    second = store(tmp_path, clock, alarms)
    reservation = await second.reserve(ALPHA, 10)
    assert isinstance(reservation, Reservation)
    await second.settle(reservation, 10)
    assert [alarm.percent for alarm in alarms] == [50]
    clock.advance(timedelta(days=1))
    reservation = await second.reserve(ALPHA, 500)
    assert isinstance(reservation, Reservation)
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
    assert isinstance(reservation, Reservation)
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
    assert isinstance(reservation, Reservation)
    with pytest.raises(ValueError, match="non-negative"):
        await budget.settle(reservation, -1)


def scoped_store(
    tmp_path: Path,
    clock: ManualClock,
    cap: int | None = CAP,
    alarms: list[BudgetAlarm] | None = None,
) -> SqliteBudget:
    """Open a budget with scope `a` capped at 300 and scope `b` at 500.

    Args:
        tmp_path: The data directory.
        clock: The clock that decides the budget day.
        cap: The global ceiling, or None for none.
        alarms: Collects each alarm, or None to drop them.

    Returns:
        The budget.
    """

    async def on_alarm(alarm: BudgetAlarm) -> None:
        """Record an alarm.

        Args:
            alarm: The alarm.
        """
        if alarms is not None:
            alarms.append(alarm)

    return SqliteBudget(
        tmp_path, cap, clock=clock, scope_caps={"a": 300, "b": 500}, on_alarm=on_alarm
    )


async def test_a_reservation_must_fit_its_scope_and_the_ceiling(tmp_path: Path) -> None:
    """A scope at its budget refuses its SME while another scope still reserves."""
    clock = ManualClock()
    budget = scoped_store(tmp_path, clock)
    assert isinstance(await budget.reserve(ALPHA, 300, ("a",)), Reservation)
    refusal = await budget.reserve(ALPHA, 1, ("a",))
    assert refusal == BudgetRefusal(scope_id="a", resets_at=EPOCH + timedelta(days=1))
    assert isinstance(await budget.reserve(BETA, 400, ("b",)), Reservation)
    assert await budget.committed_micro_usd("a") == 300
    assert await budget.committed_micro_usd("b") == 400
    assert await budget.committed_micro_usd() == 700


async def test_the_ceiling_refuses_before_any_scope_and_names_itself(tmp_path: Path) -> None:
    """Past the ceiling the refusal names the global cap, even with scope room left."""
    budget = scoped_store(tmp_path, ManualClock())
    assert isinstance(await budget.reserve(ALPHA, CAP), Reservation)
    refusal = await budget.reserve(BETA, 1, ("b",))
    assert refusal == BudgetRefusal(scope_id=None, resets_at=EPOCH + timedelta(days=1))
    assert await budget.committed_micro_usd("b") == 0


async def test_an_sme_with_no_scopes_charges_only_the_ceiling(tmp_path: Path) -> None:
    """The ad-hoc SME's reservation leaves every scope untouched."""
    budget = scoped_store(tmp_path, ManualClock())
    reservation = await budget.reserve(ALPHA, 600)
    assert isinstance(reservation, Reservation)
    await budget.settle(reservation, 250)
    assert await budget.spent_micro_usd() == 250
    assert await budget.spent_micro_usd("a") == 0
    assert await budget.committed_micro_usd("b") == 0


async def test_an_sme_with_several_scopes_is_held_by_the_strictest(tmp_path: Path) -> None:
    """A turn for two scopes holds against both, and the one with less room refuses."""
    budget = scoped_store(tmp_path, ManualClock())
    reservation = await budget.reserve(ALPHA, 200, ("a", "b", "a"))
    assert isinstance(reservation, Reservation)
    assert await budget.committed_micro_usd("a") == 200
    assert await budget.committed_micro_usd("b") == 200
    refusal = await budget.reserve(ALPHA, 200, ("b", "a"))
    assert isinstance(refusal, BudgetRefusal)
    assert refusal.scope_id == "a"


async def test_a_scope_budget_below_one_turn_still_admits_one_turn(tmp_path: Path) -> None:
    """A scope holds at most its whole budget, so a fresh scope runs one oversized turn."""
    budget = scoped_store(tmp_path, ManualClock())
    reservation = await budget.reserve(ALPHA, 800, ("a",))
    assert isinstance(reservation, Reservation)
    assert await budget.committed_micro_usd("a") == 300
    await budget.settle(reservation, 450)
    assert await budget.spent_micro_usd("a") == 450
    assert await budget.spent_micro_usd() == 450
    assert isinstance(await budget.reserve(ALPHA, 1, ("a",)), BudgetRefusal)


async def test_scope_budgets_work_without_a_ceiling(tmp_path: Path) -> None:
    """With no global ceiling only the scope budgets refuse."""
    budget = scoped_store(tmp_path, ManualClock(), cap=None)
    assert isinstance(await budget.reserve(ALPHA, 10**9), Reservation)
    assert isinstance(await budget.reserve(ALPHA, 300, ("a",)), Reservation)
    assert isinstance(await budget.reserve(ALPHA, 1, ("a",)), BudgetRefusal)
    assert await budget.remaining_micro_usd() == budget_store.UNCAPPED_MICRO_USD


async def test_scope_budgets_reset_at_midnight_utc(tmp_path: Path) -> None:
    """A scope at its budget has its whole budget again the next UTC day."""
    clock = ManualClock(EPOCH + timedelta(hours=23))
    budget = scoped_store(tmp_path, clock)
    assert isinstance(await budget.reserve(ALPHA, 300, ("a",)), Reservation)
    assert isinstance(await budget.reserve(ALPHA, 1, ("a",)), BudgetRefusal)
    clock.advance(timedelta(hours=1))
    assert isinstance(await budget.reserve(ALPHA, 300, ("a",)), Reservation)


async def test_scope_alarms_fire_once_each_naming_the_scope(tmp_path: Path) -> None:
    """Settling past 80% of a scope's budget fires its alarms once, apart from the ceiling's."""
    alarms: list[BudgetAlarm] = []
    budget = scoped_store(tmp_path, ManualClock(), alarms=alarms)
    for amount, scope_ids in ((150, ("a",)), (100, ("a",)), (300, ())):
        reservation = await budget.reserve(ALPHA, amount, scope_ids)
        assert isinstance(reservation, Reservation)
        await budget.settle(reservation, amount)
    scoped = [(alarm.scope_id, alarm.percent) for alarm in alarms]
    assert scoped == [("a", 50), ("a", 80), (None, 50)]
    assert all(alarm.cap_micro_usd == 300 for alarm in alarms if alarm.scope_id == "a")


def test_rejects_a_scope_cap_that_is_not_positive(tmp_path: Path) -> None:
    """A scope budget must be positive."""
    with pytest.raises(ValueError, match="positive"):
        SqliteBudget(tmp_path, CAP, clock=ManualClock(), scope_caps={"a": 0})


async def test_each_issue_is_claimed_for_a_notice_once_a_day(tmp_path: Path) -> None:
    """The first claim of an issue wins, across reopening, until the next UTC day."""
    clock = ManualClock()
    budget = scoped_store(tmp_path, clock)
    assert await budget.claim_notice("OMNI-1")
    assert not await budget.claim_notice("OMNI-1")
    assert await budget.claim_notice("OMNI-2")
    reopened = scoped_store(tmp_path, clock)
    assert not await reopened.claim_notice("OMNI-1")
    clock.advance(timedelta(days=1))
    assert await reopened.claim_notice("OMNI-1")


async def test_a_scope_without_a_budget_records_its_spend_and_is_never_refused(
    tmp_path: Path,
) -> None:
    """An unbudgeted scope reports what it spent and held, and only the ceiling limits it."""
    budget = scoped_store(tmp_path, ManualClock())
    settled = await budget.reserve(ALPHA, 400, ("c",))
    assert isinstance(settled, Reservation)
    await budget.settle(settled, 350)
    assert isinstance(await budget.reserve(ALPHA, 600, ("c",)), Reservation)
    assert await budget.spent_micro_usd("c") == 350
    assert await budget.committed_micro_usd("c") == 950
    refusal = await budget.reserve(ALPHA, 100, ("c",))
    assert refusal == BudgetRefusal(scope_id=None, resets_at=EPOCH + timedelta(days=1))


async def test_a_budget_set_partway_through_a_day_counts_that_days_spend(
    tmp_path: Path,
) -> None:
    """Spend before a scope had a budget counts against the budget set later that day."""
    clock = ManualClock()
    unbudgeted = SqliteBudget(tmp_path, None, clock=clock)
    reservation = await unbudgeted.reserve(ALPHA, 250, ("a",))
    assert isinstance(reservation, Reservation)
    await unbudgeted.settle(reservation, 250)
    unbudgeted.close()
    clock.advance(timedelta(hours=1))
    budgeted = scoped_store(tmp_path, clock, cap=None)
    assert await budgeted.spent_micro_usd("a") == 250
    assert isinstance(await budgeted.reserve(ALPHA, 100, ("a",)), BudgetRefusal)
    assert isinstance(await budgeted.reserve(ALPHA, 50, ("a",)), Reservation)


def _rows_by_day(path: Path) -> list[tuple[str, int]]:
    """Count the ledger's reservation rows on each budget day.

    Args:
        path: The budget database.

    Returns:
        Each day that has rows and how many, oldest first.
    """
    with closing(sqlite3.connect(path)) as connection:
        return cast(
            "list[tuple[str, int]]",
            connection.execute(
                "SELECT day, COUNT(*) FROM scope_reservations GROUP BY day ORDER BY day"
            ).fetchall(),
        )


async def test_rows_older_than_the_retention_window_are_deleted(tmp_path: Path) -> None:
    """A new day's first reservation drops days past the window and keeps the rest."""
    clock = ManualClock()
    budget = scoped_store(tmp_path, clock, cap=None)
    for _ in range(2):
        assert isinstance(await budget.reserve(ALPHA, 1, ("a", "c")), Reservation)
        clock.advance(timedelta(days=1))
    clock.advance(timedelta(days=budget_store.RETENTION_DAYS - 2))
    assert isinstance(await budget.reserve(ALPHA, 1, ("c",)), Reservation)
    assert _rows_by_day(budget.path) == [
        ((EPOCH + timedelta(days=1)).date().isoformat(), 2),
        ((EPOCH + timedelta(days=budget_store.RETENTION_DAYS)).date().isoformat(), 1),
    ]
    budget.close()
    clock.advance(timedelta(days=budget_store.RETENTION_DAYS))
    reopened = scoped_store(tmp_path, clock, cap=None)
    try:
        assert _rows_by_day(reopened.path) == []
    finally:
        reopened.close()
