"""The router's AWS stores: each org's routing table in S3, and each agent's own queue.

Each talks to a boto3-shaped client through a Protocol that names only the calls it
makes, so tests use in-memory fakes.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from opentelemetry.trace import SpanKind

from omnissiah.cloud.ingress.aws import StoreError, error_code
from omnissiah.cloud.router.routing import decode_table
from omnissiah.cloud.telemetry import event_fields, trace_attributes
from omnissiah.core.events import encode_event
from omnissiah.observability import SpanName, traced

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from omnissiah.cloud.router.routing import RoutingTable
    from omnissiah.cloud.telemetry import MessageAttributeValue
    from omnissiah.core.models import AgentId, Event

TABLE_TTL: Final = timedelta(minutes=5)
SME_RETENTION_SECONDS: Final = 14 * 24 * 60 * 60
SME_VISIBILITY_SECONDS: Final = 15 * 60
SME_MAX_RECEIVES: Final = 5
SME_GROUP: Final = "events"

_NO_SUCH_KEY: Final = frozenset({"NoSuchKey", "404"})
_NO_SUCH_QUEUE: Final = frozenset({"AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist"})


@runtime_checkable
class Body(Protocol):
    """The streaming body of an S3 object."""

    def read(self) -> bytes:
        """Read the whole body.

        Returns:
            The bytes.
        """
        ...


class S3Client(Protocol):
    """The slice of a boto3 S3 client the routing tables use."""

    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, object]:  # noqa: N803
        """Read an object.

        Args:
            Bucket: The bucket.
            Key: The object's key.

        Returns:
            The response, whose `Body` streams the object.
        """
        ...


def table_key(org_id: str) -> str:
    """Name the S3 object that holds an org's routing table.

    Args:
        org_id: The org.

    Returns:
        `orgs/<org_id>/routing.json`.
    """
    return f"orgs/{org_id}/routing.json"


@dataclass(slots=True)
class S3RoutingTables:
    """Reads each org's routing table from S3, with a cache.

    Attributes:
        client: An S3 client.
        bucket: The config bucket.
        clock: The current time, for the cache.
        ttl: How long a read is cached.
    """

    client: S3Client
    bucket: str
    clock: Callable[[], datetime]
    ttl: timedelta = TABLE_TTL
    _cache: dict[str, tuple[datetime, RoutingTable | None]] = field(
        default_factory=dict[str, "tuple[datetime, RoutingTable | None]"]
    )

    def table(self, org_id: str) -> RoutingTable | None:
        """Read an org's routing table.

        Args:
            org_id: The org.

        Returns:
            The table, or None when the org has none.

        Raises:
            StoreError: If the read fails for any reason but a missing object.
            RoutingError: If the object is not a valid routing table.
        """
        now = self.clock()
        cached = self._cache.get(org_id)
        if cached is not None and now - cached[0] < self.ttl:
            return cached[1]
        key = table_key(org_id)
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
            body = response.get("Body")
            data = body.read() if isinstance(body, Body) else b""
        except Exception as error:  # noqa: BLE001
            if error_code(error) not in _NO_SUCH_KEY:
                msg = f"reading {key} failed with {type(error).__name__}"
                raise StoreError(msg) from None
            table = None
        else:
            table = decode_table(data)
        self._cache[org_id] = (now, table)
        return table


class SqsClient(Protocol):
    """The slice of a boto3 SQS client the agent queues use."""

    def get_queue_url(self, *, QueueName: str) -> Mapping[str, object]:  # noqa: N803
        """Look up a queue's URL.

        Args:
            QueueName: The queue's name.

        Returns:
            The response, holding `QueueUrl`.
        """
        ...

    def create_queue(
        self,
        *,
        QueueName: str,  # noqa: N803
        Attributes: Mapping[str, str],  # noqa: N803
        tags: Mapping[str, str],
    ) -> Mapping[str, object]:
        """Create a queue, or return the existing one if its attributes match.

        Args:
            QueueName: The queue's name.
            Attributes: The queue's attributes.
            tags: The queue's tags.

        Returns:
            The response, holding `QueueUrl`.
        """
        ...

    def send_message(
        self,
        *,
        QueueUrl: str,  # noqa: N803
        MessageBody: str,  # noqa: N803
        MessageGroupId: str,  # noqa: N803
        MessageDeduplicationId: str,  # noqa: N803
        MessageAttributes: Mapping[str, MessageAttributeValue],  # noqa: N803
    ) -> Mapping[str, object]:
        """Send a message to a FIFO queue.

        Args:
            QueueUrl: The queue.
            MessageBody: The body.
            MessageGroupId: The ordering group.
            MessageDeduplicationId: The deduplication ID.
            MessageAttributes: The message attributes, which carry the trace context.

        Returns:
            The response.
        """
        ...


def queue_name(prefix: str, org_id: str, agent_id: AgentId) -> str:
    """Name an agent's own FIFO queue.

    Org and agent IDs may hold characters a queue name cannot, so the name carries a
    digest of both and the queue's tags carry them in full.

    Args:
        prefix: The name prefix, such as `omnissiah`.
        org_id: The org.
        agent_id: The agent.

    Returns:
        `<prefix>-sme-<first 32 hex digits of SHA-256 of org and agent>.fifo`.
    """
    digest = hashlib.sha256(f"{org_id}\x1f{agent_id}".encode()).hexdigest()[:32]
    return f"{prefix}-sme-{digest}.fifo"


def event_deduplication_id(org_id: str, event: Event) -> str:
    """Derive an agent event's FIFO deduplication ID.

    Args:
        org_id: The org.
        event: The event.

    Returns:
        A SHA-256 hex digest of the org, agent and event ID.
    """
    material = "\x1f".join([org_id, event.agent_id, event.event_id])
    return hashlib.sha256(material.encode()).hexdigest()


@dataclass(slots=True)
class AgentQueues:
    """Sends each agent's events to its own FIFO queue, creating the queue on first use.

    Every agent queue redrives to one shared dead-letter queue, keeps messages for 14
    days, and is encrypted with SQS-managed keys.

    Attributes:
        client: An SQS client.
        prefix: The queue name prefix.
        dead_letter_arn: The shared dead-letter queue's ARN.
    """

    client: SqsClient
    prefix: str
    dead_letter_arn: str
    _urls: dict[str, str] = field(default_factory=dict[str, str])

    def send(self, org_id: str, event: Event) -> None:
        """Send one event to its agent's queue inside a PRODUCER span it carries.

        Args:
            org_id: The org the agent belongs to.
            event: The event.

        Raises:
            StoreError: If the queue cannot be found, created or sent to.
        """
        with traced(SpanName.ENQUEUE, kind=SpanKind.PRODUCER, **event_fields(event)):
            url = self.url(org_id, event.agent_id)
            try:
                self.client.send_message(
                    QueueUrl=url,
                    MessageBody=encode_event(event),
                    MessageGroupId=SME_GROUP,
                    MessageDeduplicationId=event_deduplication_id(org_id, event),
                    MessageAttributes=trace_attributes(),
                )
            except Exception as error:  # noqa: BLE001
                msg = f"queueing an agent event failed with {type(error).__name__}"
                raise StoreError(msg) from None

    def url(self, org_id: str, agent_id: AgentId) -> str:
        """Find an agent's queue, creating it if it does not exist.

        Args:
            org_id: The org.
            agent_id: The agent.

        Returns:
            The queue's URL.

        Raises:
            StoreError: If the queue cannot be found or created.
        """
        name = queue_name(self.prefix, org_id, agent_id)
        cached = self._urls.get(name)
        if cached is not None:
            return cached
        try:
            response = self.client.get_queue_url(QueueName=name)
        except Exception as error:  # noqa: BLE001
            if error_code(error) not in _NO_SUCH_QUEUE:
                msg = f"finding queue {name} failed with {type(error).__name__}"
                raise StoreError(msg) from None
            response = self._create(name, org_id, agent_id)
        url = response.get("QueueUrl")
        if not isinstance(url, str) or not url:
            msg = f"queue {name} has no URL"
            raise StoreError(msg)
        self._urls[name] = url
        return url

    def _create(self, name: str, org_id: str, agent_id: AgentId) -> Mapping[str, object]:
        """Create an agent's queue.

        Args:
            name: The queue's name.
            org_id: The org.
            agent_id: The agent.

        Returns:
            The response.

        Raises:
            StoreError: If the create fails.
        """
        try:
            return self.client.create_queue(
                QueueName=name,
                Attributes=self.attributes(),
                tags={"omnissiah:org_id": org_id, "omnissiah:agent_id": agent_id},
            )
        except Exception as error:  # noqa: BLE001
            msg = f"creating queue {name} failed with {type(error).__name__}"
            raise StoreError(msg) from None

    def attributes(self) -> dict[str, str]:
        """Give the attributes every agent queue is created with.

        Returns:
            The attributes, as SQS takes them.
        """
        return {
            "FifoQueue": "true",
            "ContentBasedDeduplication": "false",
            "MessageRetentionPeriod": str(SME_RETENTION_SECONDS),
            "VisibilityTimeout": str(SME_VISIBILITY_SECONDS),
            "SqsManagedSseEnabled": "true",
            "RedrivePolicy": json.dumps(
                {"deadLetterTargetArn": self.dead_letter_arn, "maxReceiveCount": SME_MAX_RECEIVES},
                separators=(",", ":"),
            ),
        }
