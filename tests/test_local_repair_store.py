"""Tests for the SQLite ledger local mode counts repair attempts in."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from omnissiah.core.models import AgentId
from omnissiah.core.repair import Repair, RepairKind
from omnissiah.local.repair_store import SqliteRepairLedger

if TYPE_CHECKING:
    from omnissiah.core.repair import RepairLedger

pytestmark = [pytest.mark.anyio, pytest.mark.component]

AGENT = AgentId("project-OMNI")
FIX = Repair(RepairKind.FIX_CI, "WebbPulse/Omnissiah", 7)
REBASE = Repair(RepairKind.REBASE, "WebbPulse/Omnissiah", 7)


async def test_counts_survive_reopening_the_ledger(tmp_path: Path) -> None:
    """Attempts recorded before a restart keep counting after it."""
    first = SqliteRepairLedger(tmp_path)
    assert await first.record(AGENT, FIX) == 1
    assert await first.record(AGENT, FIX) == 2
    first.close()
    second: RepairLedger = SqliteRepairLedger(tmp_path)

    assert await second.record(AGENT, FIX) == 3
    assert await second.record(AGENT, REBASE) == 1


async def test_counts_are_per_agent_and_case_blind_on_repo(tmp_path: Path) -> None:
    """Another SME's attempts are its own; a repo's spelling does not split a count."""
    ledger = SqliteRepairLedger(tmp_path)
    await ledger.record(AGENT, FIX)

    assert await ledger.record(AgentId("project-WEB"), FIX) == 1
    assert await ledger.record(AGENT, Repair(RepairKind.FIX_CI, "webbpulse/omnissiah", 7)) == 2


async def test_clear_forgets_only_the_named_kinds(tmp_path: Path) -> None:
    """Clearing CI attempts leaves rebase attempts counting."""
    ledger = SqliteRepairLedger(tmp_path)
    await ledger.record(AGENT, FIX)
    await ledger.record(AGENT, REBASE)

    await ledger.clear(AGENT, "WebbPulse/Omnissiah", 7, [RepairKind.FIX_CI])

    assert await ledger.record(AGENT, FIX) == 1
    assert await ledger.record(AGENT, REBASE) == 2


async def test_attempts_reads_the_highest_kind_per_pull_request(tmp_path: Path) -> None:
    """Each pull request's attempts are its busiest repair kind's, for that SME only."""
    ledger = SqliteRepairLedger(tmp_path)
    await ledger.record(AGENT, FIX)
    await ledger.record(AGENT, REBASE)
    await ledger.record(AGENT, REBASE)
    await ledger.record(AgentId("project-WEB"), FIX)

    assert await ledger.attempts(AGENT) == {("webbpulse/omnissiah", 7): 2}
