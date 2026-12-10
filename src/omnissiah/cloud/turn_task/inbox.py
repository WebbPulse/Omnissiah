"""An agent's own SQS queue, as the turn task drains and acknowledges it."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Protocol, cast

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.router.aws import SME_VISIBILITY_SECONDS, queue_name
from omnissiah.core.events import EnvelopeError, decode_event
from omnissiah.core.scheduling import coalesce

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from omnissiah.core.models import AgentId, Event, Wake

logger = logging.getLogger(__name__)

MAX_MESSAGES: Final = 10
WAITING: Final = "ApproximateNumberOfMessages"


class InboxClient(Protocol):
    """The slice of a boto3 SQS client the inbox uses."""

    def get_queue_url(self, *, QueueName: str) -> Mapping[str, object]:  # noqa: N803
        """Look up a queue's URL.

        Args:
            QueueName: The queue's name.

        Returns:
            The response, holding `QueueUrl`.
        """
        ...

    def receive_message(
        self,
        *,
        QueueUrl: str,  # noqa: N803
        MaxNumberOfMessages: int,  # noqa: N803
        VisibilityTimeout: int,  # noqa: N803
        WaitTimeSeconds: int,  # noqa: N803
        MessageAttributeNames: Sequence[str],  # noqa: N803
    ) -> Mapping[str, object]:
        """Receive messages.

        Args:
            QueueUrl: The queue.
            MaxNumberOfMessages: The most to receive.
            VisibilityTimeout: How long they stay hidden from other receivers.
            WaitTimeSeconds: How long to wait for one.
            MessageAttributeNames: The attributes to return.

        Returns:
            The response, holding `Messages`.
        """
        ...

    def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> Mapping[str, object]:  # noqa: N803
        """Delete a received message.

        Args:
            QueueUrl: The queue.
            ReceiptHandle: The receipt of the message.

        Returns:
            The response.
        """
        ...

    def get_queue_attributes(
        self,
        *,
        QueueUrl: str,  # noqa: N803
        AttributeNames: Sequence[str],  # noqa: N803
    ) -> Mapping[str, object]:
        """Read a queue's attributes.

        Args:
            QueueUrl: The queue.
            AttributeNames: The attributes to read.

        Returns:
            The response, holding `Attributes`.
        """
        ...


@dataclass(frozen=True, slots=True)
class Delivery:
    """One event taken off the queue and not yet acknowledged.

    Attributes:
        event: The event.
        receipt: The receipt handle that deletes it.
        trace_context: The W3C trace headers the router sent it with.
    """

    event: Event
    receipt: str
    trace_context: dict[str, str]


def message_carrier(message: Mapping[str, object]) -> dict[str, str]:
    """Read the string message attributes off a message `ReceiveMessage` returned.

    This is the `ReceiveMessage` counterpart of `omnissiah.cloud.telemetry.record_carrier`,
    which reads the differently cased attributes of a Lambda SQS event record.

    Args:
        message: The message, whose `MessageAttributes` maps each name to an object
            with a `StringValue`.

    Returns:
        Each string attribute by name, ready for `extract_context`.
    """
    raw = message.get("MessageAttributes")
    if not isinstance(raw, dict):
        return {}
    carrier: dict[str, str] = {}
    for name, value in cast("dict[str, object]", raw).items():
        if isinstance(value, dict):
            string = cast("dict[str, object]", value).get("StringValue")
            if isinstance(string, str):
                carrier[name] = string
    return carrier


@dataclass(slots=True)
class AgentInbox:
    """One agent's own FIFO queue.

    Events stay on the queue, hidden, until `ack` deletes them after a turn answers
    them; a turn that fails leaves them to come back when their visibility lapses.

    Attributes:
        client: An SQS client.
        prefix: The name prefix of the agents' queues.
        org_id: The org.
        agent_id: The agent.
        visibility_seconds: How long a received event stays hidden.
    """

    client: InboxClient
    prefix: str
    org_id: str
    agent_id: AgentId
    visibility_seconds: int = SME_VISIBILITY_SECONDS
    _url: str | None = field(default=None, init=False)
    _taken: list[Delivery] = field(default_factory=list[Delivery], init=False)

    async def _queue_url(self) -> str:
        """Find the agent's queue.

        Returns:
            Its URL.

        Raises:
            StoreError: If the queue cannot be found.
        """
        if self._url is not None:
            return self._url
        name = queue_name(self.prefix, self.org_id, self.agent_id)
        try:
            response = await asyncio.to_thread(self.client.get_queue_url, QueueName=name)
        except Exception as error:  # noqa: BLE001
            msg = f"finding queue {name} failed with {type(error).__name__}"
            raise StoreError(msg) from None
        url = response.get("QueueUrl")
        if not isinstance(url, str) or not url:
            msg = f"queue {name} has no URL"
            raise StoreError(msg)
        self._url = url
        return url

    async def drain(self) -> list[Delivery]:
        """Receive every event waiting on the queue.

        Messages that are not events are logged and deleted, so they never block the
        queue's message group.

        Returns:
            The events received, in queue order.

        Raises:
            StoreError: If the queue cannot be read.
        """
        url = await self._queue_url()
        received: list[Delivery] = []
        while True:
            try:
                response = await asyncio.to_thread(
                    self.client.receive_message,
                    QueueUrl=url,
                    MaxNumberOfMessages=MAX_MESSAGES,
                    VisibilityTimeout=self.visibility_seconds,
                    WaitTimeSeconds=0,
                    MessageAttributeNames=["All"],
                )
            except Exception as error:  # noqa: BLE001
                msg = f"receiving from {self.agent_id}'s queue failed with {type(error).__name__}"
                raise StoreError(msg) from None
            messages = response.get("Messages")
            if not isinstance(messages, list) or not messages:
                return received
            for message in cast("list[object]", messages):
                delivery = await self._delivery(url, message)
                if delivery is not None:
                    received.append(delivery)

    async def _delivery(self, url: str, message: object) -> Delivery | None:
        """Decode one received message.

        Args:
            url: The queue.
            message: The message.

        Returns:
            The delivery, or None for a message that holds no event and was deleted.
        """
        if not isinstance(message, dict):
            return None
        body = cast("dict[str, object]", message)
        receipt = body.get("ReceiptHandle")
        if not isinstance(receipt, str):
            return None
        data = body.get("Body")
        try:
            event = decode_event(data if isinstance(data, str) else "")
        except EnvelopeError:
            logger.warning("dropping a message that holds no event", extra={"queue": url})
            await self._delete(url, receipt)
            return None
        return Delivery(event=event, receipt=receipt, trace_context=message_carrier(body))

    async def take(self, agent_id: AgentId) -> Wake | None:
        """Take the events that arrived while a turn ran, as the runtime's `TurnInbox`.

        Args:
            agent_id: The agent whose turn is running.

        Returns:
            A wake carrying them, or None if none arrived.
        """
        deliveries = await self.drain() if agent_id == self.agent_id else []
        self._taken.extend(deliveries)
        wakes = coalesce(delivery.event for delivery in deliveries)
        return wakes[0] if wakes else None

    def taken(self) -> list[Delivery]:
        """Hand over the events `take` received during a turn.

        Returns:
            Them, so the caller acknowledges them with the turn's own events.
        """
        taken, self._taken = self._taken, []
        return taken

    async def ack(self, deliveries: Sequence[Delivery]) -> None:
        """Delete events a turn answered.

        Args:
            deliveries: The events.

        Raises:
            StoreError: If the queue cannot be found.
        """
        url = await self._queue_url()
        for delivery in deliveries:
            await self._delete(url, delivery.receipt)

    async def _delete(self, url: str, receipt: str) -> None:
        """Delete one message, logging a failure: it comes back and is answered again.

        Args:
            url: The queue.
            receipt: The message's receipt handle.
        """
        try:
            await asyncio.to_thread(self.client.delete_message, QueueUrl=url, ReceiptHandle=receipt)
        except Exception as error:  # noqa: BLE001
            logger.warning(
                "deleting a message failed; it will be delivered again",
                extra={"error": type(error).__name__},
            )

    async def waiting(self) -> bool:
        """Tell whether events are waiting to be received.

        Returns:
            Whether the queue reports any visible message.

        Raises:
            StoreError: If the queue cannot be read.
        """
        url = await self._queue_url()
        try:
            response = await asyncio.to_thread(
                self.client.get_queue_attributes, QueueUrl=url, AttributeNames=[WAITING]
            )
        except Exception as error:  # noqa: BLE001
            msg = f"reading {self.agent_id}'s queue failed with {type(error).__name__}"
            raise StoreError(msg) from None
        attributes = response.get("Attributes")
        if not isinstance(attributes, dict):
            return False
        count = cast("dict[str, object]", attributes).get(WAITING)
        return isinstance(count, str) and count.isdigit() and int(count) > 0
