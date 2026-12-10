"""Tests for the agents' fenced turn leases in DynamoDB."""

from __future__ import annotations

from datetime import timedelta

import pytest

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.turn_task.leases import DynamoLeases, lease_key
from omnissiah.core.fencing import lease_fence
from omnissiah.core.models import Wake
from tests.fakes import ManualClock
from tests.ingress.support import AwsError
from tests.turn_task.support import BUILDER, NOW, ORG, FakeDynamo, event

pytestmark = [pytest.mark.anyio, pytest.mark.unit]

TTL = timedelta(minutes=10)


def leases(table: FakeDynamo, clock: ManualClock) -> DynamoLeases:
    """Build the leases over a fake table.

    Args:
        table: The table.
        clock: The clock.

    Returns:
        The leases.
    """
    return DynamoLeases(client=table, table="leases", org_id=ORG, clock=clock, ttl=TTL)


async def test_a_free_agent_is_leased_with_the_first_token() -> None:
    """A lease on an agent never leased before carries token 1 and expires one TTL out."""
    table = FakeDynamo()
    lease = await leases(table, ManualClock(NOW)).acquire(BUILDER, "task-a")

    assert lease is not None
    assert (lease.token, lease.holder, lease.expires_at) == (1, "task-a", NOW + TTL)
    assert f"{ORG}#lease#{BUILDER}" in table.items


async def test_a_held_lease_refuses_another_holder() -> None:
    """While a lease is unexpired, nobody else gets the agent, not even the same holder."""
    table = FakeDynamo()
    store = leases(table, ManualClock(NOW))
    await store.acquire(BUILDER, "task-a")

    assert await store.acquire(BUILDER, "task-b") is None
    assert await store.acquire(BUILDER, "task-a") is None


async def test_every_later_lease_has_a_larger_token() -> None:
    """Released or lapsed, each new lease's token is larger, so it fences the old one."""
    table = FakeDynamo()
    clock = ManualClock(NOW)
    store = leases(table, clock)
    first = await store.acquire(BUILDER, "task-a")
    assert first is not None
    await store.release(first)
    second = await store.acquire(BUILDER, "task-b")
    assert second is not None
    clock.advance(TTL)
    third = await store.acquire(BUILDER, "task-c")

    assert third is not None
    assert (first.token, second.token, third.token) == (1, 2, 3)


async def test_renewal_extends_only_the_current_lease() -> None:
    """Renewal keeps the token and moves the expiry; a superseded lease cannot renew."""
    table = FakeDynamo()
    clock = ManualClock(NOW)
    store = leases(table, clock)
    stale = await store.acquire(BUILDER, "task-a")
    assert stale is not None
    clock.advance(TTL)
    current = await store.acquire(BUILDER, "task-b")
    assert current is not None
    clock.advance(timedelta(minutes=1))

    renewed = await store.renew(current)

    assert renewed is not None
    assert (renewed.token, renewed.expires_at) == (current.token, clock.now + TTL)
    assert await store.renew(stale) is None


async def test_a_stale_release_leaves_the_current_lease_held() -> None:
    """Releasing a superseded lease does not free the agent."""
    table = FakeDynamo()
    clock = ManualClock(NOW)
    store = leases(table, clock)
    stale = await store.acquire(BUILDER, "task-a")
    assert stale is not None
    clock.advance(TTL)
    await store.acquire(BUILDER, "task-b")

    await store.release(stale)

    assert await store.held(BUILDER)


async def test_held_reports_only_unexpired_leases() -> None:
    """The router's probe sees a lease until it is released or lapses."""
    table = FakeDynamo()
    clock = ManualClock(NOW)
    store = leases(table, clock)
    assert not await store.held(BUILDER)
    lease = await store.acquire(BUILDER, "task-a")
    assert lease is not None
    assert await store.held(BUILDER)
    await store.release(lease)
    assert not await store.held(BUILDER)
    await store.acquire(BUILDER, "task-b")
    clock.advance(TTL)
    assert not await store.held(BUILDER)


async def test_the_lease_describes_a_core_lease_that_fences() -> None:
    """The core lease a turn runs under carries the token as a fencing token."""
    lease = await leases(FakeDynamo(), ManualClock(NOW)).acquire(BUILDER, "task-a")
    assert lease is not None
    wake_event = event("e1")

    core = lease.for_wake(Wake(BUILDER, (wake_event,)))

    assert lease_fence(core) == lease.token
    assert (core.agent_id, core.holder, core.expires_at) == (BUILDER, "task-a", NOW + TTL)


async def test_table_errors_are_store_errors() -> None:
    """Anything but a failed condition surfaces as a `StoreError`."""
    table = FakeDynamo(fail=AwsError("ProvisionedThroughputExceededException"))
    store = leases(table, ManualClock(NOW))

    with pytest.raises(StoreError):
        await store.acquire(BUILDER, "task-a")
    with pytest.raises(StoreError):
        await store.held(BUILDER)


def test_the_org_leads_the_key() -> None:
    """Each org's task role reaches only keys that start with its org."""
    assert lease_key(ORG, BUILDER) == "acme#lease#sme-builder"
