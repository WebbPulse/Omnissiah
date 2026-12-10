"""Tests for the router's S3 routing tables, agent queues and due wakes."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.router.aws import (
    AgentQueues,
    S3RoutingTables,
    event_deduplication_id,
    queue_name,
    table_key,
)
from omnissiah.cloud.router.routing import RoutingError, encode_table
from omnissiah.cloud.router.wakes import (
    DueWake,
    DueWakeError,
    SqsWakeScheduler,
    decode_due,
    delay_seconds,
    encode_due,
)
from omnissiah.core.events import decode_event
from omnissiah.core.models import AgentId, Event, WakeReason
from tests.fakes import ManualClock
from tests.ingress.support import AwsError
from tests.router.support import BUILDER, NOW, ORG, TABLE, UNAVAILABLE, FakeQueues, FakeS3

BUCKET = "omnissiah-config"
DLQ = "arn:aws:sqs:us-east-1:123456789012:omnissiah-sme-dlq.fifo"
EVENT = Event(event_id="evt-1", agent_id=BUILDER, reason=WakeReason.DELEGATION, occurred_at=NOW)


def tables(s3: FakeS3, clock: ManualClock) -> S3RoutingTables:
    """Build the routing tables store.

    Args:
        s3: The bucket.
        clock: The clock.

    Returns:
        The store.
    """
    return S3RoutingTables(client=s3, bucket=BUCKET, clock=clock)


def test_a_table_is_read_from_the_orgs_key() -> None:
    """A table is read from the orgs key."""
    s3 = FakeS3({(BUCKET, "orgs/acme/routing.json"): encode_table(TABLE).encode()})

    assert tables(s3, ManualClock(NOW)).table(ORG) == TABLE
    assert table_key(ORG) == "orgs/acme/routing.json"


def test_a_missing_table_reads_as_none_and_is_cached() -> None:
    """A missing table reads as none and is cached."""
    s3, clock = FakeS3(), ManualClock(NOW)
    store = tables(s3, clock)

    assert store.table(ORG) is None
    assert store.table(ORG) is None
    assert s3.reads == 1
    clock.advance(timedelta(minutes=5))
    store.table(ORG)
    assert s3.reads == 2


def test_a_failed_read_is_a_store_error() -> None:
    """A failed read is a store error."""
    with pytest.raises(StoreError, match="AwsError"):
        tables(FakeS3(fail=AwsError(UNAVAILABLE)), ManualClock(NOW)).table(ORG)


def test_a_malformed_table_is_a_routing_error() -> None:
    """A malformed table is a routing error."""
    s3 = FakeS3({(BUCKET, "orgs/acme/routing.json"): b"{}"})

    with pytest.raises(RoutingError):
        tables(s3, ManualClock(NOW)).table(ORG)


def test_an_agents_queue_is_created_once_then_reused() -> None:
    """An agents queue is created once then reused."""
    sqs = FakeQueues()
    queues = AgentQueues(client=sqs, prefix="omnissiah", dead_letter_arn=DLQ)

    queues.send(ORG, EVENT)
    queues.send(ORG, EVENT)

    name = queue_name("omnissiah", ORG, BUILDER)
    attributes, tags = sqs.queues[name]
    assert attributes["FifoQueue"] == "true"
    assert attributes["SqsManagedSseEnabled"] == "true"
    assert attributes["MessageRetentionPeriod"] == "1209600"
    assert json.loads(attributes["RedrivePolicy"]) == {
        "deadLetterTargetArn": DLQ,
        "maxReceiveCount": 5,
    }
    assert tags == {"omnissiah:org_id": ORG, "omnissiah:agent_id": BUILDER}
    assert sqs.lookups == 1
    assert len(sqs.sent) == 2


def test_an_agent_event_is_sent_as_a_core_event_envelope() -> None:
    """An agent event is sent as a core event envelope."""
    sqs = FakeQueues()

    AgentQueues(client=sqs, prefix="omnissiah", dead_letter_arn=DLQ).send(ORG, EVENT)

    ((url, body, group, dedup),) = sqs.sent
    assert url.endswith(queue_name("omnissiah", ORG, BUILDER))
    assert decode_event(body) == EVENT
    assert group == "events"
    assert dedup == event_deduplication_id(ORG, EVENT)


def test_queue_names_fit_sqs_and_differ_by_org_and_agent() -> None:
    """Queue names fit sqs and differ by org and agent."""
    name = queue_name("omnissiah", ORG, BUILDER)

    assert name.startswith("omnissiah-sme-")
    assert name.endswith(".fifo")
    assert len(name) <= 80
    assert name != queue_name("omnissiah", "other", BUILDER)
    assert name != queue_name("omnissiah", ORG, AgentId("sme-other"))


def test_deduplication_ids_differ_by_org() -> None:
    """Deduplication ids differ by org."""
    assert event_deduplication_id(ORG, EVENT) != event_deduplication_id("other", EVENT)


def test_a_failed_queue_lookup_or_send_is_a_store_error() -> None:
    """A failed queue lookup or send is a store error."""
    queues = AgentQueues(
        client=FakeQueues(fail=AwsError(UNAVAILABLE)), prefix="o", dead_letter_arn=DLQ
    )

    with pytest.raises(StoreError, match="finding queue"):
        queues.send(ORG, EVENT)


def test_a_due_wake_survives_a_round_trip() -> None:
    """A due wake survives a round trip."""
    wake = DueWake(org_id=ORG, agent_id=BUILDER, at=NOW)

    assert decode_due(encode_due(wake)) == wake


@pytest.mark.parametrize(
    "data",
    [
        "nope",
        "[]",
        '{"version":2,"due":{"org_id":"a","agent_id":"b","at":"2026-01-01T00:00:00+00:00"}}',
        '{"version":true,"due":{"org_id":"a","agent_id":"b","at":"2026-01-01T00:00:00+00:00"}}',
        '{"version":1,"due":[]}',
        '{"version":1,"due":{"org_id":"a","agent_id":"b"}}',
        '{"version":1,"due":{"org_id":"","agent_id":"b","at":"2026-01-01T00:00:00+00:00"}}',
        '{"version":1,"due":{"org_id":"a","agent_id":"b","at":1}}',
        '{"version":1,"due":{"org_id":"a","agent_id":"b","at":"yesterday"}}',
        '{"version":1,"due":{"org_id":"a","agent_id":"b","at":"2026-01-01T00:00:00"}}',
    ],
)
def test_a_malformed_due_wake_is_refused(data: str) -> None:
    """A malformed due wake is refused."""
    with pytest.raises(DueWakeError):
        decode_due(data)


def test_a_naive_due_time_cannot_be_encoded() -> None:
    """A naive due time cannot be encoded."""
    with pytest.raises(DueWakeError):
        encode_due(DueWake(org_id=ORG, agent_id=BUILDER, at=NOW.replace(tzinfo=None)))


@pytest.mark.parametrize(
    ("offset", "delay"),
    [
        (timedelta(seconds=-5), 0),
        (timedelta(seconds=29.2), 30),
        (timedelta(hours=1), 900),
    ],
)
def test_delays_round_up_and_stay_within_what_sqs_allows(offset: timedelta, delay: int) -> None:
    """Delays round up and stay within what sqs allows."""
    assert delay_seconds(NOW + offset, NOW) == delay


@pytest.mark.anyio
async def test_the_scheduler_sends_a_delayed_due_wake() -> None:
    """The scheduler sends a delayed due wake."""
    sqs = FakeQueues()
    scheduler = SqsWakeScheduler(client=sqs, queue_url="https://sqs/wakes", clock=ManualClock(NOW))

    await scheduler.schedule(ORG, BUILDER, NOW + timedelta(seconds=30))

    ((url, body, delay),) = sqs.delayed
    assert url == "https://sqs/wakes"
    assert decode_due(body) == DueWake(ORG, BUILDER, NOW + timedelta(seconds=30))
    assert delay == 30


@pytest.mark.anyio
async def test_a_failed_schedule_is_a_store_error() -> None:
    """A failed schedule is a store error."""
    scheduler = SqsWakeScheduler(
        client=FakeQueues(fail=AwsError(UNAVAILABLE)), queue_url="u", clock=ManualClock(NOW)
    )

    with pytest.raises(StoreError, match="scheduling"):
        await scheduler.schedule(ORG, BUILDER, NOW)
