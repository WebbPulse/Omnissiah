"""In-memory ECS, SQS and DynamoDB clients for the turn task tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from omnissiah.core.events import encode_event
from omnissiah.core.models import AgentId, Event, WakeReason
from tests.ingress.support import AwsError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

ORG: Final = "acme"
NOW: Final = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
BUILDER: Final = AgentId("sme-builder")
NO_SUCH_QUEUE: Final = "AWS.SimpleQueueService.NonExistentQueue"
TRACEPARENT: Final = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


def event(event_id: str, agent_id: AgentId = BUILDER) -> Event:
    """Build an event for an agent.

    Args:
        event_id: Its ID.
        agent_id: Its agent.

    Returns:
        The event.
    """
    return Event(event_id, agent_id, WakeReason.COMMENT, NOW, subject=f"comment {event_id}")


@dataclass
class FakeEcs:
    """An ECS client that records each `RunTask` call.

    Attributes:
        calls: Each call's keyword arguments.
        response: What each call answers.
        fail: An error each call raises instead, if set.
    """

    calls: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    response: Mapping[str, object] = field(
        default_factory=lambda: {"tasks": [{"taskArn": "arn:task/1"}], "failures": []}
    )
    fail: Exception | None = None

    def run_task(  # noqa: PLR0913
        self,
        *,
        cluster: str,
        taskDefinition: str,  # noqa: N803
        launchType: str,  # noqa: N803
        count: int,
        networkConfiguration: Mapping[str, object],  # noqa: N803
        overrides: Mapping[str, object],
        tags: Sequence[Mapping[str, str]],
        propagateTags: str,  # noqa: N803
    ) -> Mapping[str, object]:
        """Record a call.

        Args:
            cluster: The cluster.
            taskDefinition: The family.
            launchType: The launch type.
            count: How many tasks.
            networkConfiguration: The network.
            overrides: The overrides.
            tags: The tags.
            propagateTags: Where tags come from.

        Returns:
            The canned response.

        Raises:
            Exception: The canned failure, if set.
        """
        if self.fail is not None:
            raise self.fail
        self.calls.append(
            {
                "cluster": cluster,
                "taskDefinition": taskDefinition,
                "launchType": launchType,
                "count": count,
                "networkConfiguration": networkConfiguration,
                "overrides": overrides,
                "tags": tags,
                "propagateTags": propagateTags,
            }
        )
        return self.response


@dataclass
class FakeQueue:
    """One SQS FIFO queue that hands out its messages in batches of ten.

    Attributes:
        name: The queue's name.
        messages: The visible messages, as `ReceiveMessage` returns them.
        deleted: The receipt handles deleted.
        fail: An error every call raises instead, if set.
    """

    name: str
    messages: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    deleted: list[str] = field(default_factory=list[str])
    fail: Exception | None = None
    _sent: int = 0

    def put(self, body: Event | str, *, traceparent: str | None = None) -> str:
        """Make a message visible.

        Args:
            body: The event, or a raw body.
            traceparent: A trace header to attach.

        Returns:
            Its receipt handle.
        """
        self._sent += 1
        receipt = f"r-{self._sent}"
        message: dict[str, object] = {
            "ReceiptHandle": receipt,
            "Body": body if isinstance(body, str) else encode_event(body),
        }
        if traceparent is not None:
            message["MessageAttributes"] = {
                "traceparent": {"StringValue": traceparent, "DataType": "String"}
            }
        self.messages.append(message)
        return receipt

    def get_queue_url(self, *, QueueName: str) -> Mapping[str, object]:  # noqa: N803
        """Look up the queue.

        Args:
            QueueName: The name.

        Returns:
            The response.

        Raises:
            AwsError: For any other name.
        """
        if self.fail is not None:
            raise self.fail
        if QueueName != self.name:
            raise AwsError(NO_SUCH_QUEUE)
        return {"QueueUrl": f"https://sqs/{QueueName}"}

    def receive_message(
        self,
        *,
        QueueUrl: str,  # noqa: ARG002, N803
        MaxNumberOfMessages: int,  # noqa: N803
        VisibilityTimeout: int,  # noqa: ARG002, N803
        WaitTimeSeconds: int,  # noqa: ARG002, N803
        MessageAttributeNames: Sequence[str],  # noqa: ARG002, N803
    ) -> Mapping[str, object]:
        """Hand out the next batch, hiding it.

        Args:
            QueueUrl: The queue.
            MaxNumberOfMessages: The batch size.
            VisibilityTimeout: How long the batch stays hidden.
            WaitTimeSeconds: How long to wait for messages.
            MessageAttributeNames: The attributes to return.

        Returns:
            The batch, with no `Messages` once the queue is empty.
        """
        if self.fail is not None:
            raise self.fail
        batch = self.messages[:MaxNumberOfMessages]
        del self.messages[:MaxNumberOfMessages]
        return {"Messages": batch} if batch else {}

    def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> Mapping[str, object]:  # noqa: ARG002, N803
        """Delete a message.

        Args:
            QueueUrl: The queue.
            ReceiptHandle: The message's receipt handle.

        Returns:
            An empty response.
        """
        self.deleted.append(ReceiptHandle)
        return {}

    def get_queue_attributes(
        self,
        *,
        QueueUrl: str,  # noqa: ARG002, N803
        AttributeNames: Sequence[str],  # noqa: ARG002, N803
    ) -> Mapping[str, object]:
        """Count the visible messages.

        Args:
            QueueUrl: The queue.
            AttributeNames: The attributes to return.

        Returns:
            The response.
        """
        if self.fail is not None:
            raise self.fail
        return {"Attributes": {"ApproximateNumberOfMessages": str(len(self.messages))}}
