"""Tests for the lock queue wrapper that carries each wake's trace across the queue."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from omnissiah.local.traced_queue import TracedLockQueue
from omnissiah.observability import (
    SpanName,
    configure_tracing,
    extract_context,
    reset_tracing,
    traced,
)
from tests.fakes import InMemoryLockQueue, ManualClock
from tests.lock_queue_contract import TTL, LockQueueContract, must_claim, wake

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from omnissiah.core import Lease, LockQueue

pytestmark = [pytest.mark.anyio, pytest.mark.component]


class TestTracedLockQueueContract(LockQueueContract):
    """The shared `LockQueue` contract, run through the tracing wrapper."""

    @pytest.fixture
    def queue_factory(self) -> Callable[[ManualClock], LockQueue]:
        """Make traced in-memory queues.

        Returns:
            A callable that makes an empty queue on the given clock.
        """
        return lambda clock: TracedLockQueue(InMemoryLockQueue(clock))


@pytest.fixture
def spans() -> Generator[InMemorySpanExporter]:
    """Yield an exporter that collects every span ended while the test runs."""
    exporter = InMemorySpanExporter()
    configure_tracing("omnissiah-test", exporter, batch=False)
    yield exporter
    reset_tracing()


def trace_of(lease: Lease) -> int:
    """Read the trace id a lease's headers carry.

    Args:
        lease: The lease.

    Returns:
        The trace id.
    """
    with traced(SpanName.DEQUEUE, context=extract_context(lease.trace_context)) as span:
        return span.get_span_context().trace_id


async def enqueue_in_trace(queue: TracedLockQueue, clock: ManualClock, event_id: str) -> int:
    """Enqueue a one-event wake for `alpha` inside a fresh ROUTE span.

    Args:
        queue: The queue.
        clock: The clock to stamp the event with.
        event_id: The event's ID.

    Returns:
        The trace id the wake was enqueued in.
    """
    with traced(SpanName.ROUTE) as span:
        await queue.enqueue(wake(clock, "alpha", event_id))
        return span.get_span_context().trace_id


async def test_a_claimed_lease_continues_the_trace_it_was_enqueued_in(
    spans: InMemorySpanExporter,
) -> None:
    """The ENQUEUE span is a producer child of the caller, and the lease carries its trace."""
    clock = ManualClock()
    queue = TracedLockQueue(InMemoryLockQueue(clock))

    trace_id = await enqueue_in_trace(queue, clock, "e1")
    lease = await must_claim(queue)

    (enqueue,) = [span for span in spans.get_finished_spans() if span.name == SpanName.ENQUEUE]
    assert enqueue.kind is SpanKind.PRODUCER
    assert trace_of(lease) == trace_id
    assert trace_of(await queue.renew(lease, TTL)) == trace_id


async def test_a_merged_wake_keeps_the_first_trace_and_a_release_restores_it(
    spans: InMemorySpanExporter,
) -> None:
    """Wakes merged before a claim keep the oldest trace, which survives a release."""
    del spans
    clock = ManualClock()
    queue = TracedLockQueue(InMemoryLockQueue(clock))
    first = await enqueue_in_trace(queue, clock, "e1")
    await enqueue_in_trace(queue, clock, "e2")

    lease = await must_claim(queue)
    assert trace_of(lease) == first
    await enqueue_in_trace(queue, clock, "e3")
    await queue.release(lease)

    again = await must_claim(queue)
    assert trace_of(again) == first
    await queue.complete(again)
    assert await queue.claim("w1", TTL) is None


async def test_a_wake_after_a_deferred_lease_carries_its_own_trace(
    spans: InMemorySpanExporter,
) -> None:
    """A failed turn's trace is not handed to the next wake claimed for the agent."""
    del spans
    clock = ManualClock()
    queue = TracedLockQueue(InMemoryLockQueue(clock))
    first = await enqueue_in_trace(queue, clock, "e1")
    lease = await must_claim(queue)
    await queue.defer(lease, retry_at=clock() + TTL)
    second = await enqueue_in_trace(queue, clock, "e2")
    fresh = await must_claim(queue)
    assert trace_of(fresh) == second
    assert second != first


async def test_without_tracing_leases_carry_no_headers() -> None:
    """With tracing off nothing is propagated and leases pass through untouched."""
    clock = ManualClock()
    queue = TracedLockQueue(InMemoryLockQueue(clock))

    await queue.enqueue(wake(clock, "alpha", "e1"))

    assert (await must_claim(queue)).trace_context == {}
