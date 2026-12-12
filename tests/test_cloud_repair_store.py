"""Tests for the DynamoDB repair ledger in the locks table."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.lock_queue import IDLE_RETENTION
from omnissiah.cloud.repair_store import DynamoRepairLedger, repair_key
from omnissiah.core.models import AgentId
from omnissiah.core.repair import CAPPED_KINDS, Repair, RepairKind
from tests.dynamodb_fakes import FakeDynamoDB
from tests.fakes import ManualClock
from tests.turn_task.support import NOW, ORG

if TYPE_CHECKING:
    from omnissiah.core.repair import RepairLedger

pytestmark = [pytest.mark.anyio, pytest.mark.unit]

TABLE = "locks"
PARTITION = f"queue#{ORG}"
SME = AgentId("sme-builder")
OTHER = AgentId("sme-other")
FIX = Repair(RepairKind.FIX_CI, "WebbPulse/Omnissiah", 7)
REBASE = Repair(RepairKind.REBASE, "WebbPulse/Omnissiah", 7)


def ledger(table: FakeDynamoDB) -> DynamoRepairLedger:
    """Build the ledger over a fake table.

    Args:
        table: The table.

    Returns:
        The ledger.
    """
    return DynamoRepairLedger(table, TABLE, ORG, ManualClock(NOW))


async def test_attempts_count_up_per_kind_and_survive_a_new_task() -> None:
    """Each record raises one kind's count, and a later task reads the same counts."""
    table = FakeDynamoDB()
    first: RepairLedger = ledger(table)

    assert [await first.record(SME, FIX) for _ in range(3)] == [1, 2, 3]
    assert await first.record(SME, REBASE) == 1
    assert await ledger(table).attempts(SME) == {("webbpulse/omnissiah", 7): 3}


async def test_repositories_are_counted_case_folded() -> None:
    """The same pull request named in another case is the same count."""
    table = FakeDynamoDB()
    store = ledger(table)
    await store.record(SME, FIX)

    assert await store.record(SME, Repair(RepairKind.FIX_CI, "webbpulse/OMNISSIAH", 7)) == 2


async def test_each_sme_reads_only_its_own_attempts() -> None:
    """An SME's attempts never show up in another SME's read, across query pages."""
    table = FakeDynamoDB(page_size=1)
    store = ledger(table)
    await store.record(SME, FIX)
    await store.record(SME, Repair(RepairKind.FIX_CI, "WebbPulse/Other", 8))
    await store.record(OTHER, FIX)

    assert await store.attempts(SME) == {("webbpulse/omnissiah", 7): 1, ("webbpulse/other", 8): 1}
    assert await store.attempts(OTHER) == {("webbpulse/omnissiah", 7): 1}


async def test_clearing_forgets_the_kinds_and_lets_the_items_expire() -> None:
    """A cleared pull request reads as never attempted and its items carry a TTL."""
    table = FakeDynamoDB()
    store = ledger(table)
    await store.record(SME, FIX)
    await store.record(SME, REBASE)

    await store.clear(SME, "webbpulse/omnissiah", 7, CAPPED_KINDS)

    assert await store.attempts(SME) == {}
    item = table.tables[TABLE][(PARTITION, repair_key(SME, FIX.repo, 7, RepairKind.FIX_CI))]
    assert item["attempts"] == {"N": "0"}
    assert item["expires_at"] == {"N": str(int((NOW + IDLE_RETENTION).timestamp()))}


async def test_an_attempt_after_a_clear_starts_over_and_stops_expiring() -> None:
    """Counting a cleared item again starts at one and removes its TTL."""
    table = FakeDynamoDB()
    store = ledger(table)
    await store.record(SME, FIX)
    await store.clear(SME, FIX.repo, 7, [RepairKind.FIX_CI])

    assert await store.record(SME, FIX) == 1
    item = table.tables[TABLE][(PARTITION, repair_key(SME, FIX.repo, 7, RepairKind.FIX_CI))]
    assert "expires_at" not in item


async def test_clearing_a_pull_request_never_attempted_writes_nothing() -> None:
    """A green check on a pull request with no attempts adds no item."""
    table = FakeDynamoDB()

    await ledger(table).clear(SME, FIX.repo, 7, CAPPED_KINDS)

    assert table.tables.get(TABLE, {}) == {}


async def test_a_failing_table_is_a_store_error() -> None:
    """A write the table refuses surfaces as a store error, not a silent zero."""
    table = FakeDynamoDB()
    store = ledger(table)
    await store.record(SME, FIX)
    table.put_error = "ProvisionedThroughputExceededException"

    with pytest.raises(StoreError, match="clearing"):
        await store.clear(SME, FIX.repo, 7, [RepairKind.FIX_CI])
