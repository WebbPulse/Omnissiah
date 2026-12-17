"""A `LockQueue` wrapper that carries each wake's trace across the queue.

Enqueueing runs in a PRODUCER span and remembers the trace headers it was enqueued
under; a claim hands them back on `Lease.trace_context`, so the supervisor's DEQUEUE span
continues the trace of the event that caused the wake. Each agent has one pending wake,
and wakes merge, so the agent keeps the headers of the first wake that arrived while
nothing was pending: the merged wake belongs to the trace that opened it.

The headers live in memory. Local mode runs one supervisor per data directory, and a
wake that outlives the process, or that another process claims, simply starts a trace of
its own, which loses the link but never the work.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from opentelemetry.trace import SpanKind

from omnissiah.observability import SpanName, inject_context, traced, wake_fields

if TYPE_CHECKING:
    from datetime import datetime, timedelta

    from omnissiah.core import AgentId, Lease, LockQueue, Wake


class TracedLockQueue:
    """Wrap a `LockQueue` so each lease carries its wake's trace headers."""

    def __init__(self, inner: LockQueue) -> None:
        """Wrap a queue.

        Args:
            inner: The queue that stores the wakes and leases.
        """
        self._inner = inner
        self._pending: dict[AgentId, dict[str, str]] = {}

    async def enqueue(self, wake: Wake, *, not_before: datetime | None = None) -> None:
        """Enqueue a wake inside an ENQUEUE span, remembering its trace headers.

        Args:
            wake: The wake to add.
            not_before: The earliest time the wake may be claimed, or None for now.
        """
        with traced(SpanName.ENQUEUE, kind=SpanKind.PRODUCER, **wake_fields(wake)):
            carrier = inject_context()
            await self._inner.enqueue(wake, not_before=not_before)
        if carrier:
            self._pending.setdefault(wake.agent_id, carrier)

    async def claim(self, holder: str, ttl: timedelta) -> Lease | None:
        """Lease the next wake, attaching the trace headers it was enqueued under.

        Args:
            holder: Who is claiming.
            ttl: How long the lease lasts unless it is renewed.

        Returns:
            The lease with `trace_context` set, or None if nothing is claimable.
        """
        lease = await self._inner.claim(holder, ttl)
        if lease is None:
            return None
        carrier = self._pending.pop(lease.agent_id, None)
        return lease if carrier is None else replace(lease, trace_context=carrier)

    async def renew(self, lease: Lease, ttl: timedelta) -> Lease:
        """Extend a live lease, keeping its trace headers.

        Args:
            lease: The lease to extend.
            ttl: How long the lease lasts from now.

        Returns:
            The extended lease.
        """
        renewed = await self._inner.renew(lease, ttl)
        return replace(renewed, trace_context=lease.trace_context)

    async def complete(self, lease: Lease) -> None:
        """End a handled lease.

        Args:
            lease: The lease to end.
        """
        await self._inner.complete(lease)

    async def release(self, lease: Lease, *, retry_at: datetime | None = None) -> None:
        """Return a lease's wake to the queue, and its trace headers with it.

        The returned wake is older than anything enqueued during the lease, so its
        headers replace any the agent gathered meanwhile.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the wake may be claimed again, or None for now.
        """
        await self._inner.release(lease, retry_at=retry_at)
        if lease.trace_context:
            self._pending[lease.agent_id] = dict(lease.trace_context)

    async def defer(self, lease: Lease, *, retry_at: datetime) -> None:
        """Back off a failed lease's events.

        The backed-off events are claimed apart from whatever arrives meanwhile, so
        their headers are not kept: the retry starts a trace of its own rather than
        taking over the trace of a newer wake.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the lease's events may be claimed again.
        """
        await self._inner.defer(lease, retry_at=retry_at)
