"""A `Budget` kept in one SQLite database: the global daily budget shared by every SME.

The database lives at `<data_dir>/budget.sqlite3` in WAL mode. Each turn's reservation is
one row, keyed by its id and filed under the budget day it was made on, holding the amount
reserved and, once settled, the amount spent. A day's committed total counts settled rows
at their spend and open rows at their reservation, so a reservation is checked against the
cap in the same transaction that writes it, even across processes. The day resets at
midnight UTC, by `omnissiah.core.budget.budget_day`.

Alarms fire when the day's settled spend first reaches 50%, 80% and 100% of the cap. Each
is recorded under its day before it fires, so it fires once a day even across restarts.
Every alarm is logged, as a warning below 100% and an error at it, and passed to the
`on_alarm` hook when one is given.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from datetime import date
from typing import TYPE_CHECKING, cast

from omnissiah.core.budget import BudgetAlarm, budget_day, reached_alarm_percents
from omnissiah.core.models import Reservation
from omnissiah.local.sqlite_open import open_database

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Awaitable, Callable
    from datetime import datetime
    from pathlib import Path

    from omnissiah.core.models import AgentId

type AlarmHook = Callable[[BudgetAlarm], Awaitable[None]]

logger = logging.getLogger(__name__)

DATABASE_NAME = "budget.sqlite3"
EXHAUSTED_PERCENT = 100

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
"""
COMMITTED = "SELECT COALESCE(SUM(COALESCE(spent, reserved)), 0) FROM reservations WHERE day = ?"
SPENT = "SELECT COALESCE(SUM(spent), 0) FROM reservations WHERE day = ?"


def _total(connection: sqlite3.Connection, query: str, day: str) -> int:
    """Sum one day's amounts.

    Args:
        connection: The connection.
        query: `COMMITTED` or `SPENT`.
        day: The budget day, as an ISO date.

    Returns:
        The total, in millionths of a US dollar.
    """
    row = cast("tuple[int]", connection.execute(query, (day,)).fetchone())
    return row[0]


class SqliteBudget:
    """A `Budget` backed by a SQLite database in the local data directory."""

    def __init__(
        self,
        data_dir: Path,
        cap_micro_usd: int,
        *,
        clock: Callable[[], datetime],
        on_alarm: AlarmHook | None = None,
    ) -> None:
        """Open or create the budget's database under a data directory.

        Args:
            data_dir: The local-mode data directory. It is created if it does not exist.
            cap_micro_usd: The daily cap, in millionths of a US dollar.
            clock: Returns the current, timezone-aware time, which decides the budget day.
            on_alarm: Called with each alarm after it is logged, or None to only log.

        Raises:
            ValueError: If the cap is not positive.
        """
        if cap_micro_usd <= 0:
            msg = "the daily cap must be positive"
            raise ValueError(msg)
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / DATABASE_NAME
        self.cap_micro_usd = cap_micro_usd
        self._clock = clock
        self._on_alarm = on_alarm
        self._lock = threading.Lock()
        self._connection = open_database(self.path)
        self._connection.executescript(SCHEMA)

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

    async def reserve(self, agent_id: AgentId, micro_usd: int) -> Reservation | None:
        """Hold an amount against today's budget if it fits under the cap.

        Args:
            agent_id: The agent the turn is for.
            micro_usd: The amount to hold, in millionths of a US dollar.

        Returns:
            The reservation, or None if the amount would exceed what remains today.

        Raises:
            ValueError: If the amount is negative.
        """
        if micro_usd < 0:
            msg = "reservation must be non-negative"
            raise ValueError(msg)
        day = budget_day(self._clock()).isoformat()
        reservation = Reservation(
            reservation_id=uuid.uuid4().hex, agent_id=agent_id, micro_usd=micro_usd
        )

        def operation(connection: sqlite3.Connection) -> bool:
            """Write the reservation if it fits.

            Args:
                connection: The connection.

            Returns:
                Whether the reservation was written.
            """
            if _total(connection, COMMITTED, day) + micro_usd > self.cap_micro_usd:
                return False
            connection.execute(
                "INSERT INTO reservations (reservation_id, day, agent_id, reserved)"
                " VALUES (?, ?, ?, ?)",
                (reservation.reservation_id, day, agent_id, micro_usd),
            )
            return True

        fits = await asyncio.to_thread(self._transaction, operation)
        return reservation if fits else None

    async def settle(self, reservation: Reservation, spent_micro_usd: int) -> None:
        """Replace a reservation with the amount spent, and fire any alarms it crosses.

        The spend counts against the day the reservation was made on. Settling a
        reservation twice, or one this store never made, has no effect.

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
            spent = _total(connection, SPENT, day)
            fired: list[BudgetAlarm] = []
            for percent in reached_alarm_percents(spent, self.cap_micro_usd):
                inserted = connection.execute(
                    "INSERT OR IGNORE INTO alarms (day, percent) VALUES (?, ?)", (day, percent)
                ).rowcount
                if inserted:
                    fired.append(
                        BudgetAlarm(date.fromisoformat(day), percent, spent, self.cap_micro_usd)
                    )
            return fired

        for alarm in await asyncio.to_thread(self._transaction, operation):
            await self._fire(alarm)

    async def remaining_micro_usd(self) -> int:
        """Return what remains of today's budget.

        Returns:
            The cap less today's committed total, never below zero.
        """
        day = budget_day(self._clock()).isoformat()
        committed = await asyncio.to_thread(self._transaction, lambda c: _total(c, COMMITTED, day))
        return max(self.cap_micro_usd - committed, 0)

    async def spent_micro_usd(self) -> int:
        """Return today's settled spend.

        Returns:
            The total settled today, in millionths of a US dollar.
        """
        day = budget_day(self._clock()).isoformat()
        return await asyncio.to_thread(self._transaction, lambda c: _total(c, SPENT, day))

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
