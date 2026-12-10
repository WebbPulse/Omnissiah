"""Tests for `DynamoRegistry`: SMEs, the kill switch and autonomy overrides on DynamoDB."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.registry_store import (
    CorruptRegistryItemError,
    DynamoRegistry,
    RegistryContentionError,
)
from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import AgentId, SessionRef
from omnissiah.core.registry import ChangeKind, PauseOrigin, Sme, SmeChange, SmeStatus
from omnissiah.local.registry_store import encode_sme
from tests.dynamodb_fakes import FakeDynamoDB

if TYPE_CHECKING:
    from types_boto3_dynamodb.type_defs import AttributeValueTypeDef

    from omnissiah.core.interfaces import AutonomyOverrides, KillSwitch, RegistryStore

pytestmark = [pytest.mark.anyio, pytest.mark.component]

TABLE = "omnissiah-registry"
ORG = "org-1"
PARTITION = "registry#org-1"
CORE = AgentId("project-OMNI")
OTHER = AgentId("project-STUP")
NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)
SME = Sme(
    agent_id=CORE,
    tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
    name="Omnissiah",
    status=SmeStatus.DORMANT,
    autonomy=Autonomy.PROPOSE,
    model=Model.OPUS,
    scope_ids=("omnissiah",),
)


def registry_on(
    dynamodb: FakeDynamoDB, org_id: str = ORG, max_attempts: int = 64
) -> DynamoRegistry:
    """Open a registry on a fake table.

    Args:
        dynamodb: The fake DynamoDB.
        org_id: The org.
        max_attempts: How many tries a change gets.

    Returns:
        The registry.
    """
    return DynamoRegistry(dynamodb, TABLE, org_id=org_id, max_attempts=max_attempts)


def store_raw(
    dynamodb: FakeDynamoDB, sort_key: str, item: dict[str, AttributeValueTypeDef]
) -> None:
    """Store an item directly, bypassing the registry.

    Args:
        dynamodb: The fake DynamoDB.
        sort_key: The item's sort key.
        item: The item's other attributes.
    """
    dynamodb.tables.setdefault(TABLE, {})[(PARTITION, sort_key)] = {
        "pk": {"S": PARTITION},
        "sk": {"S": sort_key},
        **item,
    }


def created(sme: Sme) -> SmeChange:
    """Build the change that creates an SME.

    Args:
        sme: The SME.

    Returns:
        The change.
    """
    return SmeChange(kind=ChangeKind.CREATED, after=sme)


def test_registry_satisfies_the_core_protocols() -> None:
    """One registry serves as the registry store, kill switch and overrides."""
    registry = registry_on(FakeDynamoDB())
    store: RegistryStore = registry
    switch: KillSwitch = registry
    overrides: AutonomyOverrides = registry
    assert store is switch is overrides


@pytest.mark.parametrize(("org_id", "attempts"), [("", 1), (ORG, 0)])
def test_registry_rejects_bad_arguments(org_id: str, attempts: int) -> None:
    """An empty org or fewer than one attempt is refused."""
    with pytest.raises(ValueError, match="must"):
        registry_on(FakeDynamoDB(), org_id, attempts)


async def test_apply_then_list_and_get_round_trip() -> None:
    """Created SMEs list sorted across query pages and fetch one by one."""
    dynamodb = FakeDynamoDB(page_size=1)
    registry = registry_on(dynamodb)
    other = replace(SME, agent_id=OTHER, name="Standupless")
    await registry.apply([created(other), created(SME)])
    assert await registry.list_smes() == [SME, other]
    assert await registry.get(CORE) == SME
    stored = dynamodb.tables[TABLE][(PARTITION, f"sme#{CORE}")]
    assert stored["body"] == {"S": encode_sme(SME)}
    assert stored["version"] == {"N": "1"}


async def test_orgs_are_partitioned() -> None:
    """One org never sees another's SMEs."""
    dynamodb = FakeDynamoDB()
    await registry_on(dynamodb).apply([created(SME)])
    assert await registry_on(dynamodb, "org-2").list_smes() == []


async def test_get_of_a_missing_sme_raises_key_error() -> None:
    """An unknown agent is a `KeyError`."""
    with pytest.raises(KeyError):
        await registry_on(FakeDynamoDB()).get(CORE)


async def test_reapplying_a_change_writes_nothing() -> None:
    """A change already in the registry skips the write."""
    dynamodb = FakeDynamoDB()
    registry = registry_on(dynamodb)
    await registry.apply([created(SME)])
    await registry.apply([created(SME)])
    assert dynamodb.puts == 1


async def test_set_status_and_record_wake_update_the_entry() -> None:
    """Status moves and wakes are stored and returned."""
    dynamodb = FakeDynamoDB()
    registry = registry_on(dynamodb)
    await registry.apply([created(SME)])
    paused = await registry.set_status(CORE, SmeStatus.PAUSED)
    assert paused.status is SmeStatus.PAUSED
    assert paused.paused_by is PauseOrigin.OPERATOR
    session = SessionRef(CORE, "proj", "s-1")
    woke = await registry.record_wake(CORE, NOW, session)
    assert woke.last_wake == NOW
    assert woke.session == session
    assert await registry.get(CORE) == woke
    assert dynamodb.tables[TABLE][(PARTITION, f"sme#{CORE}")]["version"] == {"N": "3"}


async def test_moving_a_missing_sme_raises_key_error() -> None:
    """Status moves and wakes need a registered SME."""
    registry = registry_on(FakeDynamoDB())
    with pytest.raises(KeyError):
        await registry.set_status(CORE, SmeStatus.PAUSED)
    with pytest.raises(KeyError):
        await registry.record_wake(CORE, NOW, None)


async def test_a_lost_race_is_retried() -> None:
    """A conditional write another writer beat is read again and retried."""
    dynamodb = FakeDynamoDB()
    registry = registry_on(dynamodb)
    await registry.apply([created(SME)])
    dynamodb.conflicts = 2
    paused = await registry.set_status(CORE, SmeStatus.PAUSED)
    assert (await registry.get(CORE)) == paused


async def test_losing_every_race_raises_contention() -> None:
    """A change that loses every try gives up with a contention error."""
    dynamodb = FakeDynamoDB(conflicts=3)
    with pytest.raises(RegistryContentionError, match="3 tries"):
        await registry_on(dynamodb, max_attempts=3).apply([created(SME)])


async def test_a_failed_write_is_a_store_error() -> None:
    """A write failure other than a lost race names only its type."""
    dynamodb = FakeDynamoDB(put_error="ProvisionedThroughputExceededException")
    with pytest.raises(StoreError, match="writing the registry failed with FakeClientError"):
        await registry_on(dynamodb).apply([created(SME)])


class BrokenReads(FakeDynamoDB):
    """A fake whose reads and queries fail."""

    def get_item(self, **kwargs: object) -> object:  # type: ignore[override]
        """Fail.

        Args:
            **kwargs: Ignored.

        Raises:
            RuntimeError: Always.
        """
        del kwargs
        msg = "secret-ish detail"
        raise RuntimeError(msg)

    def query(self, **kwargs: object) -> object:  # type: ignore[override]
        """Fail.

        Args:
            **kwargs: Ignored.

        Raises:
            RuntimeError: Always.
        """
        del kwargs
        msg = "secret-ish detail"
        raise RuntimeError(msg)


async def test_failed_reads_are_store_errors_without_detail() -> None:
    """A failed read or query names the call and the error type only."""
    registry = registry_on(BrokenReads())
    with pytest.raises(StoreError, match=r"reading the registry failed with RuntimeError$"):
        await registry.kill_switch()
    with pytest.raises(StoreError, match=r"listing the registry failed with RuntimeError$"):
        await registry.list_smes()


@pytest.mark.parametrize(
    ("sort_key", "item"),
    [
        (f"sme#{CORE}", {"version": {"N": "1"}}),
        (f"sme#{CORE}", {"version": {"N": "1"}, "body": {"S": "not json"}}),
        ("kill-switch", {"body": {"S": "null"}}),
        ("kill-switch", {"version": {"N": "1"}, "body": {"S": "{"}}),
        ("kill-switch", {"version": {"N": "1"}, "body": {"S": "[]"}}),
        ("kill-switch", {"version": {"N": "1"}, "body": {"S": '{"reason": "x"}'}}),
        (
            "kill-switch",
            {"version": {"N": "1"}, "body": {"S": '{"engaged_at": "soon", "reason": "x"}'}},
        ),
        ("autonomy-overrides", {"version": {"N": "1"}, "body": {"S": "[]"}}),
        ("autonomy-overrides", {"version": {"N": "1"}, "body": {"S": '{"a": "reckless"}'}}),
    ],
)
async def test_corrupt_items_are_reported(
    sort_key: str, item: dict[str, AttributeValueTypeDef]
) -> None:
    """An item the registry cannot read raises a corrupt-item error."""
    dynamodb = FakeDynamoDB()
    store_raw(dynamodb, sort_key, item)
    registry = registry_on(dynamodb)
    reads = {
        "kill-switch": registry.kill_switch,
        "autonomy-overrides": registry.levels,
    }
    read = reads.get(sort_key, lambda: registry.get(CORE))
    with pytest.raises(CorruptRegistryItemError):
        await read()


async def test_a_listed_item_without_a_body_is_corrupt() -> None:
    """Listing fails on an SME item that lost its body."""
    dynamodb = FakeDynamoDB()
    store_raw(dynamodb, f"sme#{CORE}", {"version": {"N": "1"}})
    with pytest.raises(CorruptRegistryItemError, match="lacks its body"):
        await registry_on(dynamodb).list_smes()


async def test_kill_switch_engages_once_and_releases() -> None:
    """The first engagement holds until released; a second release is a no-op."""
    registry = registry_on(FakeDynamoDB())
    assert await registry.kill_switch() is None
    first = await registry.engage_kill_switch("incident", NOW)
    again = await registry.engage_kill_switch("later", NOW.replace(hour=13))
    assert again == first
    assert await registry.kill_switch() == first
    assert await registry.release_kill_switch() == first
    assert await registry.kill_switch() is None
    assert await registry.release_kill_switch() is None


async def test_kill_switch_rejects_a_naive_time() -> None:
    """Engaging needs a timezone-aware time."""
    with pytest.raises(ValueError, match="timezone-aware"):
        await registry_on(FakeDynamoDB()).engage_kill_switch("x", datetime(2026, 12, 9))  # noqa: DTZ001


async def test_autonomy_overrides_set_and_clear() -> None:
    """Overrides are stored per scope and cleared back to the manifest."""
    registry = registry_on(FakeDynamoDB())
    assert await registry.levels() == {}
    await registry.set_level("omnissiah", Autonomy.SHADOW)
    await registry.set_level("standupless", Autonomy.ACT)
    assert await registry.levels() == {"omnissiah": Autonomy.SHADOW, "standupless": Autonomy.ACT}
    await registry.set_level("omnissiah", None)
    assert await registry.levels() == {"standupless": Autonomy.ACT}
