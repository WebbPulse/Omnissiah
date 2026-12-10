"""Tests for the agent's own queue as the turn task drains it."""

from __future__ import annotations

import pytest

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.router.aws import queue_name
from omnissiah.cloud.turn_task.inbox import AgentInbox, message_carrier
from tests.ingress.support import AwsError
from tests.turn_task.support import BUILDER, ORG, TRACEPARENT, FakeQueue, event

pytestmark = [pytest.mark.anyio, pytest.mark.unit]

PREFIX = "omnissiah"


def inbox(queue: FakeQueue) -> AgentInbox:
    """Build the builder's inbox over a fake queue.

    Args:
        queue: The queue.

    Returns:
        The inbox.
    """
    return AgentInbox(client=queue, prefix=PREFIX, org_id=ORG, agent_id=BUILDER)


def queue() -> FakeQueue:
    """Build the builder's empty queue.

    Returns:
        The queue.
    """
    return FakeQueue(name=queue_name(PREFIX, ORG, BUILDER))


async def test_drain_receives_every_batch_in_order() -> None:
    """Draining keeps receiving until the queue is empty."""
    fake = queue()
    for number in range(12):
        fake.put(event(f"e{number}"))

    deliveries = await inbox(fake).drain()

    assert [d.event.event_id for d in deliveries] == [f"e{n}" for n in range(12)]
    assert fake.messages == []


async def test_a_message_with_no_event_is_deleted_and_skipped() -> None:
    """A body that does not decode is dropped for good, not redelivered forever."""
    fake = queue()
    bad = fake.put("not an event")
    fake.put(event("e1"))

    deliveries = await inbox(fake).drain()

    assert [d.event.event_id for d in deliveries] == ["e1"]
    assert fake.deleted == [bad]


async def test_a_delivery_carries_its_trace_headers() -> None:
    """The trace the router enqueued under travels with the delivery."""
    fake = queue()
    fake.put(event("e1"), traceparent=TRACEPARENT)

    (delivery,) = await inbox(fake).drain()

    assert delivery.trace_context == {"traceparent": TRACEPARENT}


def test_message_carrier_reads_only_string_attributes() -> None:
    """Binary and malformed attributes are left out of the carrier."""
    message: dict[str, object] = {
        "MessageAttributes": {
            "traceparent": {"StringValue": TRACEPARENT, "DataType": "String"},
            "blob": {"BinaryValue": b"x", "DataType": "Binary"},
            "odd": "flat",
        }
    }

    assert message_carrier(message) == {"traceparent": TRACEPARENT}
    assert message_carrier({}) == {}


async def test_take_hands_the_runtime_a_wake_and_keeps_its_deliveries() -> None:
    """Events taken mid-turn become one wake and are kept for acknowledgement."""
    fake = queue()
    fake.put(event("e1"))
    fake.put(event("e2"))
    agent_inbox = inbox(fake)

    wake = await agent_inbox.take(BUILDER)

    assert wake is not None
    assert [e.event_id for e in wake.events] == ["e1", "e2"]
    taken = agent_inbox.taken()
    assert [d.event.event_id for d in taken] == ["e1", "e2"]
    assert agent_inbox.taken() == []


async def test_take_returns_nothing_from_an_empty_queue() -> None:
    """With nothing waiting, the runtime ends its turn."""
    assert await inbox(queue()).take(BUILDER) is None


async def test_ack_deletes_each_delivery() -> None:
    """Acknowledged events are deleted by their receipt handles."""
    fake = queue()
    first = fake.put(event("e1"))
    second = fake.put(event("e2"))
    agent_inbox = inbox(fake)

    await agent_inbox.ack(await agent_inbox.drain())

    assert fake.deleted == [first, second]


async def test_waiting_reports_visible_messages() -> None:
    """The task re-checks the queue after giving its lease back."""
    fake = queue()
    agent_inbox = inbox(fake)
    assert not await agent_inbox.waiting()
    fake.put(event("e1"))
    assert await agent_inbox.waiting()


async def test_a_missing_queue_is_a_store_error() -> None:
    """An agent with no queue cannot be drained."""
    fake = FakeQueue(name="someone-else")

    with pytest.raises(StoreError):
        await inbox(fake).drain()


async def test_a_failing_queue_is_a_store_error() -> None:
    """SQS errors surface as `StoreError`."""
    fake = queue()
    fake.fail = AwsError("ServiceUnavailable")

    with pytest.raises(StoreError):
        await inbox(fake).waiting()
