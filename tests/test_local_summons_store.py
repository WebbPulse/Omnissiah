"""Tests for the SQLite ledger local mode remembers summoned issues in."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from omnissiah.core.models import AgentId, IssueKey
from omnissiah.local.summons_store import DATABASE_NAME, SqliteSummonsLedger
from tests.fakes import InMemorySummonsLedger

if TYPE_CHECKING:
    from omnissiah.core.summons import SummonsLedger

pytestmark = [pytest.mark.anyio, pytest.mark.component]

ADHOC = AgentId("adhoc-summons")
WEB = AgentId("project-WEB")
NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)


async def test_summoned_issues_survive_reopening_the_ledger(tmp_path: Path) -> None:
    """A recorded summons is read back by a later ledger on the same directory."""
    first = SqliteSummonsLedger(tmp_path)
    await first.record(ADHOC, IssueKey("CAR-1"), NOW)
    await first.record(ADHOC, IssueKey("PORT-2"), NOW)
    first.close()
    second: SummonsLedger = SqliteSummonsLedger(tmp_path)
    assert await second.summoned(ADHOC) == {"CAR-1", "PORT-2"}


async def test_summons_are_kept_per_sme(tmp_path: Path) -> None:
    """One SME's summoned issues are not another's, and an unknown SME has none."""
    ledger = SqliteSummonsLedger(tmp_path)
    await ledger.record(ADHOC, IssueKey("CAR-1"), NOW)
    await ledger.record(WEB, IssueKey("WEB-3"), NOW)
    assert await ledger.summoned(ADHOC) == {"CAR-1"}
    assert await ledger.summoned(WEB) == {"WEB-3"}
    assert await ledger.summoned(AgentId("project-OTHER")) == frozenset()
    ledger.close()


async def test_recording_again_keeps_one_row_with_the_earliest_time(tmp_path: Path) -> None:
    """A repeated summons on the same issue is one entry, first summoned time kept."""
    ledger = SqliteSummonsLedger(tmp_path)
    await ledger.record(ADHOC, IssueKey("CAR-1"), NOW)
    await ledger.record(ADHOC, IssueKey("CAR-1"), NOW - timedelta(hours=1))
    await ledger.record(ADHOC, IssueKey("CAR-1"), NOW + timedelta(hours=1))
    ledger.close()
    with sqlite3.connect(tmp_path / DATABASE_NAME) as connection:
        rows = connection.execute("SELECT summoned_at FROM summons").fetchall()
    earliest = NOW - timedelta(hours=1) - datetime(1970, 1, 1, tzinfo=UTC)
    assert rows == [(earliest // timedelta(microseconds=1),)]


async def test_a_naive_time_is_rejected(tmp_path: Path) -> None:
    """A summons time without a timezone is refused rather than stored ambiguously."""
    ledger = SqliteSummonsLedger(tmp_path)
    with pytest.raises(ValueError, match="timezone-aware"):
        await ledger.record(ADHOC, IssueKey("CAR-1"), datetime(2026, 12, 9))  # noqa: DTZ001
    ledger.close()


async def test_in_memory_ledger_keeps_the_same_contract() -> None:
    """The test fake remembers summons per SME and keeps the earliest time."""
    ledger = InMemorySummonsLedger()
    await ledger.record(ADHOC, IssueKey("CAR-1"), NOW)
    await ledger.record(ADHOC, IssueKey("CAR-1"), NOW - timedelta(hours=1))
    assert await ledger.summoned(ADHOC) == {"CAR-1"}
    assert await ledger.summoned(WEB) == frozenset()
    assert ledger.entries == {(ADHOC, IssueKey("CAR-1")): NOW - timedelta(hours=1)}
