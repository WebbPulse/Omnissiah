"""Due wakes: the delayed messages that end a held burst, and their SQS scheduler.

SQS delays a message by at most 15 minutes, so a wake due later is sent with the
longest delay and carries its due time; the router sends it again until it is due. Each
message carries the trace context it was scheduled in, so the wake continues that trace.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol, cast

from opentelemetry.trace import SpanKind

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.telemetry import trace_attributes
from omnissiah.core.models import AgentId
from omnissiah.observability import SpanName, traced

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from omnissiah.cloud.telemetry import MessageAttributeValue

DUE_VERSION: Final = 1
MAX_DELAY: Final = timedelta(minutes=15)

_ENVELOPE_FIELDS: Final = frozenset({"version", "due"})
_DUE_FIELDS: Final = frozenset({"org_id", "agent_id", "at"})


class DueWakeError(ValueError):
    """A due wake message is not valid JSON of the expected shape and version."""


@dataclass(frozen=True, slots=True)
class DueWake:
    """A held burst's wake, due at a set time.

    Attributes:
        org_id: The org.
        agent_id: The agent.
        at: When it is due. Timezone-aware.
    """

    org_id: str
    agent_id: AgentId
    at: datetime


def encode_due(wake: DueWake) -> str:
    """Encode a due wake as versioned JSON.

    Args:
        wake: The wake.

    Returns:
        The JSON text.

    Raises:
        DueWakeError: If the due time is not timezone-aware.
    """
    if wake.at.utcoffset() is None:
        msg = "a due wake's time must be timezone-aware"
        raise DueWakeError(msg)
    body = {"org_id": wake.org_id, "agent_id": wake.agent_id, "at": wake.at.isoformat()}
    return json.dumps({"version": DUE_VERSION, "due": body}, separators=(",", ":"))


def decode_due(data: str | bytes) -> DueWake:
    """Decode a due wake that `encode_due` wrote.

    Args:
        data: The JSON text.

    Returns:
        The wake.

    Raises:
        DueWakeError: If the text is not a valid version 1 due wake.
    """
    try:
        raw: object = json.loads(data)
    except (ValueError, RecursionError):
        msg = "the due wake is not JSON"
        raise DueWakeError(msg) from None
    if not isinstance(raw, dict):
        msg = "the due wake is not an object"
        raise DueWakeError(msg)
    envelope = cast("dict[str, object]", raw)
    version = envelope.get("version")
    if frozenset(envelope) != _ENVELOPE_FIELDS or isinstance(version, bool):
        msg = "the due wake does not have the expected fields"
        raise DueWakeError(msg)
    if version != DUE_VERSION:
        msg = f"the due wake version is not {DUE_VERSION}"
        raise DueWakeError(msg)
    due = envelope["due"]
    if not isinstance(due, dict):
        msg = "due is not an object"
        raise DueWakeError(msg)
    body = cast("dict[str, object]", due)
    if frozenset(body) != _DUE_FIELDS:
        msg = "due does not have the expected fields"
        raise DueWakeError(msg)
    org_id, agent_id, at = body["org_id"], body["agent_id"], body["at"]
    if not (isinstance(org_id, str) and org_id and isinstance(agent_id, str) and agent_id):
        msg = "due.org_id and due.agent_id must be non-empty strings"
        raise DueWakeError(msg)
    if not isinstance(at, str):
        msg = "due.at is not a string"
        raise DueWakeError(msg)
    try:
        when = datetime.fromisoformat(at)
    except ValueError:
        msg = "due.at is not an ISO 8601 time"
        raise DueWakeError(msg) from None
    if when.utcoffset() is None:
        msg = "due.at is not timezone-aware"
        raise DueWakeError(msg)
    return DueWake(org_id=org_id, agent_id=AgentId(agent_id), at=when)


def delay_seconds(at: datetime, now: datetime) -> int:
    """Pick the SQS delay that delivers a wake at, or as near as allowed before, its time.

    Args:
        at: When the wake is due.
        now: The current time.

    Returns:
        The seconds until `at`, rounded up, between zero and `MAX_DELAY`.
    """
    seconds = math.ceil((at - now).total_seconds())
    return max(0, min(seconds, int(MAX_DELAY.total_seconds())))


class DelayQueueClient(Protocol):
    """The slice of a boto3 SQS client the scheduler uses on a standard queue."""

    def send_message(
        self,
        *,
        QueueUrl: str,  # noqa: N803
        MessageBody: str,  # noqa: N803
        DelaySeconds: int,  # noqa: N803
        MessageAttributes: Mapping[str, MessageAttributeValue],  # noqa: N803
    ) -> Mapping[str, object]:
        """Send a delayed message.

        Args:
            QueueUrl: The queue.
            MessageBody: The body.
            DelaySeconds: How long SQS hides the message.
            MessageAttributes: The message attributes, which carry the trace context.

        Returns:
            The response.
        """
        ...


@dataclass(frozen=True, slots=True)
class SqsWakeScheduler:
    """Schedules due wakes as delayed messages on a standard SQS queue.

    Attributes:
        client: An SQS client.
        queue_url: The wake queue's URL.
        clock: The current time.
    """

    client: DelayQueueClient
    queue_url: str
    clock: Callable[[], datetime]

    async def schedule(self, org_id: str, agent_id: AgentId, at: datetime) -> None:
        """Schedule a due wake inside a PRODUCER span the message carries.

        Args:
            org_id: The org.
            agent_id: The agent.
            at: When it is due.

        Raises:
            StoreError: If the send fails.
        """
        body = encode_due(DueWake(org_id=org_id, agent_id=agent_id, at=at))
        with traced(SpanName.ENQUEUE, kind=SpanKind.PRODUCER, sme_id=str(agent_id)):
            try:
                self.client.send_message(
                    QueueUrl=self.queue_url,
                    MessageBody=body,
                    DelaySeconds=delay_seconds(at, self.clock()),
                    MessageAttributes=trace_attributes(),
                )
            except Exception as error:  # noqa: BLE001
                msg = f"scheduling a wake failed with {type(error).__name__}"
                raise StoreError(msg) from None
