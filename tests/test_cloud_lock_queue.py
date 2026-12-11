"""Tests for `DynamoLockQueue`: the shared contract, item layout, TTL and write races."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.cloud.lock_queue import (
    IDLE_RETENTION,
    CorruptLockItemError,
    DynamoLockQueue,
    LockContentionError,
    LockTableClient,
)
from omnissiah.core import LeaseLostError, lease_fence
from tests.dynamodb_fakes import FakeDynamoDB
from tests.fakes import ManualClock
from tests.lock_queue_contract import TTL, LockQueueContract, must_claim, wake
from tests.s3_fakes import FakeClientError

if TYPE_CHECKING:
    from collections.abc import Callable

    from types_boto3_dynamodb import DynamoDBClient
    from types_boto3_dynamodb.type_defs import AttributeValueTypeDef

    from omnissiah.core import LockQueue

pytestmark = [pytest.mark.anyio, pytest.mark.component]

TABLE = "omnissiah-locks"
NAMESPACE = "org-1"
PARTITION = "queue#org-1"


def boto3_client_fits(client: DynamoDBClient) -> LockTableClient:
    """Let pyright prove a stubbed boto3 DynamoDB client satisfies `LockTableClient`.

    Args:
        client: A boto3 DynamoDB client.

    Returns:
        The same client, as the queue's protocol.
    """
    return client


def queue_on(
    dynamodb: FakeDynamoDB, clock: ManualClock, namespace: str = NAMESPACE
) -> DynamoLockQueue:
    """Open a queue on a fake table.

    Args:
        dynamodb: The fake DynamoDB.
        clock: The clock the queue reads.
        namespace: The queue's namespace.

    Returns:
        The queue.
    """
    return DynamoLockQueue(dynamodb, TABLE, namespace=namespace, clock=clock)


def agent_item(dynamodb: FakeDynamoDB, agent: str) -> dict[str, AttributeValueTypeDef]:
    """Read an agent's stored item.

    Args:
        dynamodb: The fake DynamoDB.
        agent: The agent.

    Returns:
        The item.
    """
    return dynamodb.tables[TABLE][(PARTITION, f"agent#{agent}")]


class TestDynamoLockQueueContract(LockQueueContract):
    """The shared `LockQueue` contract, run against `DynamoLockQueue`."""

    @pytest.fixture
    def queue_factory(self) -> Callable[[ManualClock], LockQueue]:
        """Make queues, each on its own fake DynamoDB.

        Returns:
            A callable that makes an empty queue on the given clock.
        """

        def make(clock: ManualClock) -> LockQueue:
            """Open a queue on a fresh fake.

            Args:
                clock: The clock the queue reads.

            Returns:
                The queue.
            """
            return queue_on(FakeDynamoDB(), clock)

        return make


@pytest.fixture
def clock() -> ManualClock:
    """Make a fresh manual clock.

    Returns:
        A clock at the fakes' epoch.
    """
    return ManualClock()


@pytest.fixture
def dynamodb() -> FakeDynamoDB:
    """Make an empty fake DynamoDB.

    Returns:
        The fake.
    """
    return FakeDynamoDB()


async def test_two_queues_on_one_table_lease_each_agent_once(
    dynamodb: FakeDynamoDB, clock: ManualClock
) -> None:
    """Queues in separate processes share leases through the table."""
    first = queue_on(dynamodb, clock)
    second = queue_on(dynamodb, clock)
    await first.enqueue(wake(clock, "a", "1"))
    await must_claim(first, "w1")
    assert await second.claim("w2", TTL) is None


async def test_namespaces_do_not_see_each_other(dynamodb: FakeDynamoDB, clock: ManualClock) -> None:
    """A wake enqueued in one namespace is not claimable from another."""
    await queue_on(dynamodb, clock).enqueue(wake(clock, "a", "1"))
    assert await queue_on(dynamodb, clock, "org-2").claim("w1", TTL) is None


async def test_tokens_keep_rising_after_an_idle_item_expires(
    dynamodb: FakeDynamoDB, clock: ManualClock
) -> None:
    """The table's TTL deleting an idle agent item never reissues an old fence."""
    queue = queue_on(dynamodb, clock)
    await queue.enqueue(wake(clock, "a", "1"))
    first = await must_claim(queue)
    await queue.complete(first)
    del dynamodb.tables[TABLE][(PARTITION, "agent#a")]
    await queue.enqueue(wake(clock, "a", "2"))
    assert lease_fence(await must_claim(queue)) > lease_fence(first)


async def test_idle_items_expire_and_busy_items_do_not(
    dynamodb: FakeDynamoDB, clock: ManualClock
) -> None:
    """Only an agent with nothing pending and no lease carries the TTL attribute."""
    queue = queue_on(dynamodb, clock)
    await queue.enqueue(wake(clock, "a", "1"))
    assert "expires_at" not in agent_item(dynamodb, "a")
    lease = await must_claim(queue)
    assert "expires_at" not in agent_item(dynamodb, "a")
    await queue.complete(lease)
    idle_until = int((clock() + IDLE_RETENTION).timestamp())
    assert agent_item(dynamodb, "a")["expires_at"] == {"N": str(idle_until)}


async def test_lease_is_stored_with_its_fence_holder_and_wake(
    dynamodb: FakeDynamoDB, clock: ManualClock
) -> None:
    """The agent's item holds the live lease and no pending wake."""
    queue = queue_on(dynamodb, clock)
    await queue.enqueue(wake(clock, "a", "1"))
    lease = await must_claim(queue, "w1")
    item = agent_item(dynamodb, "a")
    assert item["fence"] == {"N": lease.token}
    assert item["holder"] == {"S": "w1"}
    assert "pending" not in item
    assert len(json.loads(item["leased"].get("S", ""))) == 1


async def test_a_lost_race_is_retried(dynamodb: FakeDynamoDB, clock: ManualClock) -> None:
    """A conditional write refused because another writer won is retried from a fresh read."""
    queue = queue_on(dynamodb, clock)
    dynamodb.conflicts = 3
    await queue.enqueue(wake(clock, "a", "1"))
    assert dynamodb.puts == 4
    assert (await must_claim(queue)).agent_id == "a"


async def test_contention_on_every_attempt_fails(
    dynamodb: FakeDynamoDB, clock: ManualClock
) -> None:
    """An operation that loses every race gives up with `LockContentionError`."""
    queue = DynamoLockQueue(dynamodb, TABLE, namespace=NAMESPACE, clock=clock, max_attempts=2)
    dynamodb.conflicts = 2
    with pytest.raises(LockContentionError):
        await queue.enqueue(wake(clock, "a", "1"))


async def test_other_write_errors_propagate(dynamodb: FakeDynamoDB, clock: ManualClock) -> None:
    """A failure other than a lost condition is raised as is, not retried."""
    queue = queue_on(dynamodb, clock)
    dynamodb.put_error = "ProvisionedThroughputExceededException"
    with pytest.raises(FakeClientError):
        await queue.enqueue(wake(clock, "a", "1"))
    assert dynamodb.puts == 1


async def test_a_stale_lease_with_a_fresh_expiry_is_still_refused(
    dynamodb: FakeDynamoDB, clock: ManualClock
) -> None:
    """Only the stored fence decides liveness, never the expiry the caller carries."""
    queue = queue_on(dynamodb, clock)
    await queue.enqueue(wake(clock, "a", "1"))
    stale = await must_claim(queue, "w1")
    clock.advance(TTL)
    fresh = await must_claim(queue, "w2")
    with pytest.raises(LeaseLostError):
        await queue.complete(replace(stale, expires_at=fresh.expires_at))
    assert agent_item(dynamodb, "a")["holder"] == {"S": "w2"}


def test_rejects_an_empty_namespace(dynamodb: FakeDynamoDB) -> None:
    """A queue needs a namespace to own a partition."""
    with pytest.raises(ValueError, match="namespace"):
        DynamoLockQueue(dynamodb, TABLE, namespace="")


def test_rejects_fewer_than_one_attempt(dynamodb: FakeDynamoDB) -> None:
    """A queue must try every write at least once."""
    with pytest.raises(ValueError, match="max_attempts"):
        DynamoLockQueue(dynamodb, TABLE, namespace=NAMESPACE, max_attempts=0)


@pytest.mark.parametrize(
    ("attributes", "message"),
    [
        ({"sk": {"S": "agent#a"}}, "not an agent item"),
        ({"sk": {"S": "agent#a"}, "version": {"N": "1"}, "pending": {"S": "[]"}}, "not a list"),
        ({"sk": {"S": "agent#a"}, "version": {"N": "1"}, "pending": {"S": "[1]"}}, "non-string"),
    ],
)
async def test_corrupt_items_are_refused(
    dynamodb: FakeDynamoDB,
    clock: ManualClock,
    attributes: dict[str, AttributeValueTypeDef],
    message: str,
) -> None:
    """An item the queue did not write is reported, not guessed at."""
    item: dict[str, AttributeValueTypeDef] = {"pk": {"S": PARTITION}, **attributes}
    dynamodb.tables[TABLE] = {(PARTITION, "agent#a"): item}
    with pytest.raises(CorruptLockItemError, match=message):
        await queue_on(dynamodb, clock).claim("w1", TTL)


async def test_a_corrupt_fence_counter_is_refused(
    dynamodb: FakeDynamoDB, clock: ManualClock
) -> None:
    """A fence counter DynamoDB cannot add to stops the claim."""
    queue = queue_on(dynamodb, clock)
    await queue.enqueue(wake(clock, "a", "1"))
    dynamodb.tables[TABLE][(PARTITION, "fence")] = {
        "pk": {"S": PARTITION},
        "sk": {"S": "fence"},
        "fence": {"S": "x"},
    }
    with pytest.raises(FakeClientError):
        await queue.claim("w1", TTL)


def test_the_idle_retention_outlasts_any_lease() -> None:
    """An idle item is kept well beyond a lease's lifetime."""
    assert timedelta(days=1) < IDLE_RETENTION
