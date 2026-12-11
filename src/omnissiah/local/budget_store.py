"""A `Budget` kept in one SQLite database: the global daily ceiling and every scope budget.

The database lives at `<data_dir>/budget.sqlite3` in WAL mode. Each turn's reservation is
one row, keyed by its id and filed under the budget day it was made on, holding the amount
reserved and, once settled, the amount spent. That row is the turn's charge against the
global ceiling. A turn whose SME serves manifest scopes also gets one row per scope,
budgeted or not, holding what it reserved against that scope: the turn's amount, or the
scope's whole budget when that is smaller, so a scope budget below one turn's reservation
still admits a turn while the scope has spent nothing that day. A settled turn counts
against each of its scopes at its spend. Recording every scope means a scope with no
budget still reports what it spent, and a budget set partway through a day counts that
day's earlier spend; only scopes with a budget can refuse a reservation. A day's committed
total counts settled rows at their spend and open rows at what they hold, so a reservation
is checked against the ceiling and against each of its scopes' budgets in the same
transaction that writes it, even across processes, and is refused, naming the first cap it
would exceed, unless it fits every one. The ad-hoc SME serves no scope and is checked
against the ceiling only. Without a ceiling only scope budgets are enforced. The day resets
at midnight UTC, by `omnissiah.core.budget.budget_day`.

Only the current day decides anything, so every row is kept for `RETENTION_DAYS` budget
days, today included, then deleted when the store opens and again when the first
reservation of a new budget day is made. The ledger grows with the turns and scopes of
that window, never without bound.

Alarms fire when a day's settled spend first reaches 50%, 80% and 100% of the ceiling, and
likewise of each scope's budget. Each is recorded under its day before it fires, so it
fires once a day even across restarts. Every alarm is logged, as a warning below 100% and
an error at it, and passed to the `on_alarm` hook when one is given.

`claim_notice` records the issues that have been told a cap paused work on them, once per
issue per budget day, so the pause comment is posted exactly once even across restarts.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from datetime import date, timedelta
from typing import TYPE_CHECKING, cast

from omnissiah.core.budget import BudgetAlarm, budget_day, next_budget_reset, reached_alarm_percents
from omnissiah.core.models import BudgetRefusal, Reservation
from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from datetime import datetime
    from pathlib import Path

    from omnissiah.core.models import AgentId

type AlarmHook = Callable[[BudgetAlarm], Awaitable[None]]

logger = logging.getLogger(__name__)

DATABASE_NAME = "budget.sqlite3"
EXHAUSTED_PERCENT = 100
UNCAPPED_MICRO_USD = 2**63 - 1
RETENTION_DAYS = 30
PRUNE = (
    "DELETE FROM reservations WHERE day < ?",
    "DELETE FROM scope_reservations WHERE day < ?",
    "DELETE FROM alarms WHERE day < ?",
    "DELETE FROM scope_alarms WHERE day < ?",
    "DELETE FROM notices WHERE day < ?",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS reservations (
    reservation_id TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    reserved INTEGER NOT NULL,
    spent INTEGER
) STRICT;
CREATE INDEX IF NOT EXISTS reservations_by_day ON reservations (day);
CREATE TABLE IF NOT EXISTS alarms (
    day TEXT NOT NULL,
    percent INTEGER NOT NULL,
    PRIMARY KEY (day, percent)
) STRICT;
CREATE TABLE IF NOT EXISTS scope_reservations (
    reservation_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    day TEXT NOT NULL,
    held INTEGER NOT NULL,
    PRIMARY KEY (reservation_id, scope_id)
) STRICT;
CREATE INDEX IF NOT EXISTS scope_reservations_by_day ON scope_reservations (day, scope_id);
CREATE TABLE IF NOT EXISTS scope_alarms (
    day TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    percent INTEGER NOT NULL,
    PRIMARY KEY (day, scope_id, percent)
) STRICT;
CREATE TABLE IF NOT EXISTS notices (
    day TEXT NOT NULL,
    issue TEXT NOT NULL,
    PRIMARY KEY (day, issue)
) STRICT;
"""
COMMITTED = "SELECT COALESCE(SUM(COALESCE(spent, reserved)), 0) FROM reservations WHERE day = ?"
SPENT = "SELECT COALESCE(SUM(spent), 0) FROM reservations WHERE day = ?"
SCOPE_COMMITTED = (
    "SELECT COALESCE(SUM(COALESCE(r.spent, s.held)), 0) FROM scope_reservations AS s"
    " JOIN reservations AS r USING (reservation_id) WHERE s.day = ? AND s.scope_id = ?"
)
SCOPE_SPENT = (
    "SELECT COALESCE(SUM(r.spent), 0) FROM scope_reservations AS s"
    " JOIN reservations AS r USING (reservation_id) WHERE s.day = ? AND s.scope_id = ?"
)


def _total(connection: sqlite3.Connection, query: str, *parameters: str) -> int:
    """Sum one day's amounts.

    Args:
        connection: The connection.
        query: `COMMITTED` or `SPENT`, taking the day, or `SCOPE_COMMITTED` or
            `SCOPE_SPENT`, taking the day and the scope id.
        *parameters: The budget day, as an ISO date, then the scope id if the query
            takes one.

    Returns:
        The total, in millionths of a US dollar.
    """
    row = cast("tuple[int]", connection.execute(query, parameters).fetchone())
    return row[0]


def _prune(connection: sqlite3.Connection, oldest_kept: str) -> None:
    """Delete every row filed under a budget day before the oldest one kept.

    Args:
        connection: The connection.
        oldest_kept: The earliest budget day to keep, as an ISO date.
    """
    for statement in PRUNE:
        connection.execute(statement, (oldest_kept,))


class SqliteBudget:
    """A `Budget` backed by a SQLite database in the local data directory."""

    def __init__(
        self,
        data_dir: Path,
        cap_micro_usd: int | None,
        *,
        clock: Callable[[], datetime],
        scope_caps: Mapping[str, int] | None = None,
        on_alarm: AlarmHook | None = None,
    ) -> None:
        """Open or create the budget's database under a data directory.

        Args:
            data_dir: The local-mode data directory. It is created if it does not exist.
            cap_micro_usd: The global daily ceiling, in millionths of a US dollar, or None
                for no ceiling.
            clock: Returns the current, timezone-aware time, which decides the budget day.
            scope_caps: Each budgeted manifest scope's daily budget, in millionths of a US
                dollar, by scope id. Scopes left out have no budget of their own.
            on_alarm: Called with each alarm after it is logged, or None to only log.

        Raises:
            ValueError: If the ceiling or a scope budget is not positive.
        """
        caps = dict(scope_caps or {})
        if cap_micro_usd is not None and cap_micro_usd <= 0:
            msg = "the daily cap must be positive"
            raise ValueError(msg)
        if any(cap <= 0 for cap in caps.values()):
            msg = "every scope's daily budget must be positive"
            raise ValueError(msg)
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / DATABASE_NAME
        self.cap_micro_usd = cap_micro_usd
        self.scope_caps: Mapping[str, int] = caps
        self._clock = clock
        self._on_alarm = on_alarm
        self._retention = timedelta(days=RETENTION_DAYS - 1)
        self._lock = threading.Lock()
        self._connection = open_database(self.path)
        self._connection.executescript(SCHEMA)
        self._pruned_day = budget_day(clock())
        self._transaction(lambda c: _prune(c, (self._pruned_day - self._retention).isoformat()))

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._connection.close()

    def _transaction[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Run an operation in one immediate transaction, holding this store's thread lock.

        Args:
            operation: Called with the connection inside the transaction.

        Returns:
            What the operation returned.
        """
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                value = operation(self._connection)
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise
            self._connection.execute("COMMIT")
            return value

    async def reserve(
        self, agent_id: AgentId, micro_usd: int, scope_ids: Sequence[str] = ()
    ) -> Reservation | BudgetRefusal:
        """Hold an amount against today's ceiling and each budgeted scope if it fits all.

        Args:
            agent_id: The agent the turn is for.
            micro_usd: The amount to hold, in millionths of a US dollar.
            scope_ids: The manifest scopes the agent serves. Each records the turn's
                charge, but only those with a budget of their own can refuse it; empty
                charges the ceiling only.

        Returns:
            The reservation, or a refusal naming the ceiling, or else the first scope,
            whose cap the amount would exceed today.

        Raises:
            ValueError: If the amount is negative.
        """
        if micro_usd < 0:
            msg = "reservation must be non-negative"
            raise ValueError(msg)
        now = self._clock()
        today = budget_day(now)
        day = today.isoformat()
        reservation = Reservation(
            reservation_id=uuid.uuid4().hex, agent_id=agent_id, micro_usd=micro_usd
        )
        holds = {
            scope_id: min(micro_usd, self.scope_caps.get(scope_id, micro_usd))
            for scope_id in dict.fromkeys(scope_ids)
        }

        def operation(connection: sqlite3.Connection) -> BudgetRefusal | None:
            """Write the reservation if it fits every cap.

            Args:
                connection: The connection.

            Returns:
                None if the reservation was written, or the refusal naming the cap it
                would exceed.
            """
            if today != self._pruned_day:
                _prune(connection, (today - self._retention).isoformat())
                self._pruned_day = today
            cap = self.cap_micro_usd
            if cap is not None and _total(connection, COMMITTED, day) + micro_usd > cap:
                return BudgetRefusal(scope_id=None, resets_at=next_budget_reset(now))
            for scope_id, held in holds.items():
                scope_cap = self.scope_caps.get(scope_id)
                if scope_cap is None:
                    continue
                committed = _total(connection, SCOPE_COMMITTED, day, scope_id)
                if committed + held > scope_cap:
                    return BudgetRefusal(scope_id=scope_id, resets_at=next_budget_reset(now))
            connection.execute(
                "INSERT INTO reservations (reservation_id, day, agent_id, reserved)"
                " VALUES (?, ?, ?, ?)",
                (reservation.reservation_id, day, agent_id, micro_usd),
            )
            connection.executemany(
                "INSERT INTO scope_reservations (reservation_id, scope_id, day, held)"
                " VALUES (?, ?, ?, ?)",
                [
                    (reservation.reservation_id, scope_id, day, held)
                    for scope_id, held in holds.items()
                ],
            )
            return None

        refusal = await asyncio.to_thread(self._transaction, operation)
        return reservation if refusal is None else refusal

    async def settle(self, reservation: Reservation, spent_micro_usd: int) -> None:
        """Replace a reservation with the amount spent, and fire any alarms it crosses.

        The spend counts against the day the reservation was made on, on the ceiling and
        on each scope it was charged to. Settling a reservation twice, or one this store
        never made, has no effect.

        Args:
            reservation: The reservation to settle.
            spent_micro_usd: The amount actually spent, in millionths of a US dollar.

        Raises:
            ValueError: If the spent amount is negative.
        """
        if spent_micro_usd < 0:
            msg = "spend must be non-negative"
            raise ValueError(msg)

        def operation(connection: sqlite3.Connection) -> list[BudgetAlarm]:
            """Record the spend and the alarms it newly reaches.

            Args:
                connection: The connection.

            Returns:
                The alarms reached for the first time.
            """
            row = cast(
                "tuple[str] | None",
                connection.execute(
                    "UPDATE reservations SET spent = ? WHERE reservation_id = ? AND spent IS NULL"
                    " RETURNING day",
                    (spent_micro_usd, reservation.reservation_id),
                ).fetchone(),
            )
            if row is None:
                return []
            day = row[0]
            fired: list[BudgetAlarm] = []
            if self.cap_micro_usd is not None:
                spent = _total(connection, SPENT, day)
                for percent in reached_alarm_percents(spent, self.cap_micro_usd):
                    inserted = connection.execute(
                        "INSERT OR IGNORE INTO alarms (day, percent) VALUES (?, ?)",
                        (day, percent),
                    ).rowcount
                    if inserted:
                        fired.append(
                            BudgetAlarm(date.fromisoformat(day), percent, spent, self.cap_micro_usd)
                        )
            scopes = cast(
                "list[tuple[str]]",
                connection.execute(
                    "SELECT scope_id FROM scope_reservations WHERE reservation_id = ?"
                    " ORDER BY scope_id",
                    (reservation.reservation_id,),
                ).fetchall(),
            )
            for (scope_id,) in scopes:
                cap = self.scope_caps.get(scope_id)
                if cap is None:
                    continue
                spent = _total(connection, SCOPE_SPENT, day, scope_id)
                for percent in reached_alarm_percents(spent, cap):
                    inserted = connection.execute(
                        "INSERT OR IGNORE INTO scope_alarms (day, scope_id, percent)"
                        " VALUES (?, ?, ?)",
                        (day, scope_id, percent),
                    ).rowcount
                    if inserted:
                        fired.append(
                            BudgetAlarm(date.fromisoformat(day), percent, spent, cap, scope_id)
                        )
            return fired

        for alarm in await asyncio.to_thread(self._transaction, operation):
            await self._fire(alarm)

    async def remaining_micro_usd(self) -> int:
        """Return what remains of today's global ceiling.

        Returns:
            The ceiling less today's committed total, never below zero, or
            `UNCAPPED_MICRO_USD` when there is no ceiling.
        """
        if self.cap_micro_usd is None:
            return UNCAPPED_MICRO_USD
        return max(self.cap_micro_usd - await self.committed_micro_usd(), 0)

    async def committed_micro_usd(self, scope_id: str | None = None) -> int:
        """Return what today's turns have spent or still hold, overall or for one scope.

        Args:
            scope_id: The manifest scope, or None for the total against the ceiling.

        Returns:
            Settled spend plus open reservations today, in millionths of a US dollar.
        """
        day = budget_day(self._clock()).isoformat()
        if scope_id is None:
            return await asyncio.to_thread(self._transaction, lambda c: _total(c, COMMITTED, day))
        return await asyncio.to_thread(
            self._transaction, lambda c: _total(c, SCOPE_COMMITTED, day, scope_id)
        )

    async def spent_micro_usd(self, scope_id: str | None = None) -> int:
        """Return today's settled spend, overall or for one scope.

        Args:
            scope_id: The manifest scope, or None for the total against the ceiling.

        Returns:
            The total settled today, in millionths of a US dollar.
        """
        day = budget_day(self._clock()).isoformat()
        if scope_id is None:
            return await asyncio.to_thread(self._transaction, lambda c: _total(c, SPENT, day))
        return await asyncio.to_thread(
            self._transaction, lambda c: _total(c, SCOPE_SPENT, day, scope_id)
        )

    async def claim_notice(self, issue: str) -> bool:
        """Record that an issue is being told a cap paused it, once per budget day.

        Args:
            issue: The issue's key.

        Returns:
            True the first time today for that issue, so the caller posts the notice;
            False if it was already claimed today.
        """
        day = budget_day(self._clock()).isoformat()

        def operation(connection: sqlite3.Connection) -> bool:
            """Insert the day's notice for the issue unless it is there.

            Args:
                connection: The connection.

            Returns:
                Whether the notice was new.
            """
            return (
                connection.execute(
                    "INSERT OR IGNORE INTO notices (day, issue) VALUES (?, ?)", (day, issue)
                ).rowcount
                > 0
            )

        return await asyncio.to_thread(self._transaction, operation)

    async def _fire(self, alarm: BudgetAlarm) -> None:
        """Log an alarm and pass it to the hook, logging rather than raising if it fails.

        Args:
            alarm: The alarm.
        """
        level = logging.ERROR if alarm.percent >= EXHAUSTED_PERCENT else logging.WARNING
        logger.log(
            level,
            "daily budget alarm",
            extra={
                "scope_id": alarm.scope_id,
                "percent": alarm.percent,
                "day": alarm.day.isoformat(),
                "spent_micro_usd": alarm.spent_micro_usd,
                "cap_micro_usd": alarm.cap_micro_usd,
            },
        )
        if self._on_alarm is None:
            return
        try:
            await self._on_alarm(alarm)
        except Exception:
            logger.exception("the budget alarm hook failed")
