"""The router's SQS batch handler.

The router's Lambda reads two queues:

- The ingress FIFO queue. Each change is routed through its org's routing table, and a
  pull request change by the files it touches when a `FilesSource` is wired: every
  agent event goes to the agent's own queue and then wakes the agent; a change that
  needs a tracker read to route goes to the parked queue, though the agents it mentions
  are still woken. An org with no routing table, or a message that does not decode,
  fails its record, so after the queue's receive limit the change lands in the ingress
  dead-letter queue, whose alarm fires.
- The wake queue, which holds due wakes. One not yet due is sent again; one that is due
  wakes its agent.

The handler reports partial batch failures. Once a record fails, every later record in
the batch fails too, so a FIFO group is never processed out of order.

Each record is processed in a CONSUMER span, `SpanName.DEQUEUE`, whose parent is the
trace context the message carries, so routing continues the webhook's trace, and a due
wake continues the trace that scheduled it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, TypedDict, cast

from opentelemetry.trace import SpanKind

from omnissiah.cloud.ingress.changes import ChangeKind, decode_change
from omnissiah.cloud.router.files import ChangedFiles
from omnissiah.cloud.router.routing import route
from omnissiah.cloud.router.wakes import decode_due
from omnissiah.cloud.telemetry import change_fields, record_carrier
from omnissiah.observability import (
    SpanName,
    extract_context,
    log_context,
    span_attributes,
    traced,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import datetime

    from opentelemetry.trace import Span

    from omnissiah.cloud.ingress.changes import IngressChange
    from omnissiah.cloud.router.files import FilesSource
    from omnissiah.cloud.router.routing import RoutingTable
    from omnissiah.cloud.router.turns import TurnStarter, WakeScheduler
    from omnissiah.core.models import Event

logger = logging.getLogger(__name__)


class ItemFailure(TypedDict):
    """One record SQS should deliver again.

    Attributes:
        itemIdentifier: The record's message ID.
    """

    itemIdentifier: str


class BatchResponse(TypedDict):
    """The partial batch response Lambda reads back from an SQS-triggered function.

    Attributes:
        batchItemFailures: The records that failed.
    """

    batchItemFailures: list[ItemFailure]


class RoutingTables(Protocol):
    """Reads each org's routing table."""

    def table(self, org_id: str) -> RoutingTable | None:
        """Read an org's routing table.

        Args:
            org_id: The org.

        Returns:
            The table, or None when the org has none.
        """
        ...


class AgentSink(Protocol):
    """Sends an event to its agent's own queue."""

    def send(self, org_id: str, event: Event) -> None:
        """Send one event.

        Args:
            org_id: The org.
            event: The event.
        """
        ...


class ParkedSink(Protocol):
    """Holds changes the router cannot route yet."""

    def send(self, change: IngressChange) -> None:
        """Park one change.

        Args:
            change: The change.
        """
        ...


class MissingRoutingTableError(LookupError):
    """A change arrived for an org with no routing table."""


@dataclass(frozen=True, slots=True)
class Record:
    """The parts of an SQS record the router reads.

    Attributes:
        message_id: The message ID.
        body: The body.
        source_arn: The ARN of the queue it came from.
        trace_context: The W3C trace headers its message attributes carry.
    """

    message_id: str
    body: str
    source_arn: str
    trace_context: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True, slots=True)
class RouterHandler:
    """Routes ingress changes to agents' queues and starts their turns.

    Attributes:
        tables: Each org's routing table.
        agents: The agents' own queues.
        parked: Where unroutable changes wait.
        starter: What starts an agent's turn.
        scheduler: What sends a due wake again when it is not yet due.
        wake_queue_arn: The wake queue's ARN, which tells its records apart.
        clock: The current time.
        files: Where pull requests' files are read, or None to route pull requests by
            repository alone.
    """

    tables: RoutingTables
    agents: AgentSink
    parked: ParkedSink
    starter: TurnStarter
    scheduler: WakeScheduler
    wake_queue_arn: str
    clock: Callable[[], datetime]
    files: FilesSource | None = None

    def handle(self, event: Mapping[str, object]) -> BatchResponse:
        """Handle one SQS batch.

        Args:
            event: The Lambda SQS event.

        Returns:
            The records SQS should deliver again.
        """
        return asyncio.run(self.handle_async(event))

    async def handle_async(self, event: Mapping[str, object]) -> BatchResponse:
        """Handle one SQS batch on a running event loop.

        Args:
            event: The Lambda SQS event.

        Returns:
            The records SQS should deliver again.
        """
        failures: list[ItemFailure] = []
        async with contextlib.AsyncExitStack() as stack:
            files = (
                None
                if self.files is None
                else ChangedFiles(await stack.enter_async_context(self.files.session()))
            )
            for record in records(event):
                if failures:
                    failures.append({"itemIdentifier": record.message_id})
                    continue
                try:
                    await self.process(record, files)
                except Exception as error:  # noqa: BLE001
                    logger.warning(
                        "record %s failed: %s: %s", record.message_id, type(error).__name__, error
                    )
                    failures.append({"itemIdentifier": record.message_id})
        return {"batchItemFailures": failures}

    async def process(self, record: Record, files: ChangedFiles | None = None) -> None:
        """Process one record inside a CONSUMER span that continues the sender's trace.

        Args:
            record: The record.
            files: This invocation's cache of pull requests' files, or None to route pull
                requests by repository alone.
        """
        with traced(
            SpanName.DEQUEUE,
            kind=SpanKind.CONSUMER,
            context=extract_context(record.trace_context),
        ) as span:
            if record.source_arn == self.wake_queue_arn:
                await self._due(record, span)
            else:
                await self._change(record, files)

    async def _change(self, record: Record, files: ChangedFiles | None) -> None:
        """Route one ingress change and wake the agents it reaches.

        Args:
            record: The record, whose body is an encoded `IngressChange`.
            files: This invocation's cache of pull requests' files, if any.

        Raises:
            MissingRoutingTableError: If the change's org has no routing table.
        """
        change = decode_change(record.body)
        with traced(SpanName.ROUTE, **change_fields(change)):
            org_id = change.origin.org_id
            table = self.tables.table(org_id)
            if table is None:
                msg = f"org {org_id} has no routing table"
                raise MissingRoutingTableError(msg)
            routed = route(change, table, files=await _files_of(change, table, files))
            if routed.parked:
                self.parked.send(change)
                logger.info("change %s parked for a tracker read", record.message_id)
            for agent_event in routed.events:
                self.agents.send(org_id, agent_event)
            for agent_event in routed.events:
                with log_context(sme_id=agent_event.agent_id, event_id=agent_event.event_id):
                    result = await self.starter.wake(org_id, agent_event.agent_id)
                    logger.info(
                        "event %s for %s/%s: %s",
                        agent_event.event_id,
                        org_id,
                        agent_event.agent_id,
                        result.outcome.value,
                    )

    async def _due(self, record: Record, span: Span) -> None:
        """Deliver one due wake, or send it again if it is not yet due.

        Args:
            record: The record, whose body is an encoded `DueWake`.
            span: The record's DEQUEUE span, tagged with the wake's agent.
        """
        due = decode_due(record.body)
        span.set_attributes(span_attributes(sme_id=due.agent_id))
        with log_context(sme_id=due.agent_id):
            if due.at > self.clock():
                await self.scheduler.schedule(due.org_id, due.agent_id, due.at)
                return
            result = await self.starter.due(due.org_id, due.agent_id)
            logger.info("due wake for %s/%s: %s", due.org_id, due.agent_id, result.outcome.value)


async def _files_of(
    change: IngressChange, table: RoutingTable, files: ChangedFiles | None
) -> tuple[str, ...] | None:
    """Read the files a pull request change touches, when they can narrow its routing.

    Args:
        change: The change.
        table: The org's routing table.
        files: This invocation's cache of pull requests' files, if any.

    Returns:
        The files, or None for any other change, a repository no agent is on, or files
        that cannot be read.
    """
    if (
        files is None
        or change.kind is not ChangeKind.PULL_REQUEST
        or change.repo is None
        or change.pull_request is None
        or not table.by_repo(change.repo)
    ):
        return None
    return await files.of(change.repo, change.pull_request, change.head_sha)


def records(event: Mapping[str, object]) -> list[Record]:
    """Read the records out of a Lambda SQS event.

    Args:
        event: The event.

    Returns:
        Each record with a message ID and the trace headers its message attributes
        carry; records missing a field read as empty strings, so they fail when
        processed and are reported by ID.
    """
    raw = event.get("Records")
    if not isinstance(raw, list):
        return []
    found: list[Record] = []
    for item in cast("list[object]", raw):
        if not isinstance(item, dict):
            continue
        fields = cast("dict[str, object]", item)
        message_id = fields.get("messageId")
        if not isinstance(message_id, str) or not message_id:
            continue
        body = fields.get("body")
        source = fields.get("eventSourceARN")
        found.append(
            Record(
                message_id=message_id,
                body=body if isinstance(body, str) else "",
                source_arn=source if isinstance(source, str) else "",
                trace_context=record_carrier(fields),
            )
        )
    return found
