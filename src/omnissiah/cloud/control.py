"""The AWS reads and writes an operator's controls need over a cloud deployment.

- `ManualWakes` queues a manual wake the way the router delivers any event: the event
  goes to the agent's own FIFO queue, and a due wake on the wake queue tells the router
  to wake the agent.
- `QueueDepths` reads how many events wait on an agent's own queue.
- `LogTail` reads the deployment's structured log lines from CloudWatch Logs.

Every AWS failure becomes a `StoreError` that names the call and the error's type, never
its text.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol, cast

from omnissiah.cloud.ingress.aws import StoreError, error_code
from omnissiah.cloud.router.aws import queue_name
from omnissiah.local.control import manual_event, matches

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from omnissiah.cloud.router.aws import AgentQueues
    from omnissiah.cloud.router.turns import WakeScheduler
    from omnissiah.core.models import AgentId, Event

DEPTH_ATTRIBUTE: Final = "ApproximateNumberOfMessages"
LOG_STEP: Final = timedelta(hours=1)
MAX_LOG_PAGES: Final = 20
_NO_SUCH_QUEUE: Final = frozenset({"AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist"})
_MILLISECOND: Final = timedelta(milliseconds=1)
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


def _millis(moment: datetime) -> int:
    """Turn an aware datetime into milliseconds since the Unix epoch.

    Args:
        moment: The time.

    Returns:
        The milliseconds.
    """
    return (moment - _EPOCH) // _MILLISECOND


@dataclass(frozen=True, slots=True)
class ManualWakes:
    """Queues manual wakes through the router's own queues.

    Attributes:
        agents: The agents' own queues.
        scheduler: The wake queue the router reads due wakes from.
        org_id: The org.
        clock: Returns the current time.
    """

    agents: AgentQueues
    scheduler: WakeScheduler
    org_id: str
    clock: Callable[[], datetime]

    async def wake(self, agent_id: AgentId, note: str) -> Event:
        """Queue a manual wake, due at once.

        Args:
            agent_id: The SME to wake.
            note: Why, which the SME sees as the event's subject.

        Returns:
            The event queued.
        """
        now = self.clock()
        event = manual_event(agent_id, now, note)
        await asyncio.to_thread(self.agents.send, self.org_id, event)
        await self.scheduler.schedule(self.org_id, agent_id, now)
        return event


class QueueDepthClient(Protocol):
    """The slice of a boto3 SQS client `QueueDepths` uses."""

    def get_queue_url(self, *, QueueName: str) -> Mapping[str, object]:  # noqa: N803
        """Look up a queue's URL.

        Args:
            QueueName: The queue's name.

        Returns:
            The response, holding `QueueUrl`.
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
class QueueDepths:
    """Reads how many events wait on each agent's own queue.

    Attributes:
        client: An SQS client.
        prefix: The agent queue name prefix.
        org_id: The org.
    """

    client: QueueDepthClient
    prefix: str
    org_id: str

    def _pending(self, agent_id: AgentId) -> int:
        """Read one agent's queue depth.

        Args:
            agent_id: The agent.

        Returns:
            The approximate number of visible messages, 0 if the queue does not exist.

        Raises:
            StoreError: If a read fails or the response has no depth.
        """
        name = queue_name(self.prefix, self.org_id, agent_id)
        try:
            url = self.client.get_queue_url(QueueName=name).get("QueueUrl")
        except Exception as error:  # noqa: BLE001
            if error_code(error) in _NO_SUCH_QUEUE:
                return 0
            msg = f"finding queue {name} failed with {type(error).__name__}"
            raise StoreError(msg) from None
        if not isinstance(url, str):
            msg = f"queue {name} has no URL"
            raise StoreError(msg)
        try:
            response = self.client.get_queue_attributes(
                QueueUrl=url, AttributeNames=[DEPTH_ATTRIBUTE]
            )
        except Exception as error:  # noqa: BLE001
            msg = f"reading queue {name} failed with {type(error).__name__}"
            raise StoreError(msg) from None
        attributes = response.get("Attributes")
        depth = (
            cast("Mapping[str, object]", attributes).get(DEPTH_ATTRIBUTE)
            if isinstance(attributes, dict)
            else None
        )
        if not isinstance(depth, str) or not depth.isdigit():
            msg = f"queue {name} reported no depth"
            raise StoreError(msg)
        return int(depth)

    async def pending(self, agent_id: AgentId) -> int:
        """Read how many events wait on an agent's own queue.

        Args:
            agent_id: The agent.

        Returns:
            The approximate number of visible messages, 0 if the queue does not exist.
        """
        return await asyncio.to_thread(self._pending, agent_id)


class LogsClient(Protocol):
    """The slice of a boto3 CloudWatch Logs client `LogTail` uses."""

    def filter_log_events(self, **kwargs: object) -> Mapping[str, object]:
        """Read one page of a log group's events.

        Args:
            **kwargs: `logGroupName`, `startTime` and `endTime` in epoch milliseconds,
                and `nextToken` after the first page.

        Returns:
            The page, holding `events` and, when more follow, `nextToken`.
        """
        ...


@dataclass(frozen=True, slots=True)
class LogTail:
    """Reads the newest structured log lines across a deployment's log groups.

    It walks back from now an hour at a time until it has enough lines or reaches the
    window's start, so a short tail costs a few reads however long the window is.

    Attributes:
        client: A CloudWatch Logs client.
        groups: The log groups to read.
        window: How far back to look.
        clock: Returns the current time.
    """

    client: LogsClient
    groups: Sequence[str]
    window: timedelta
    clock: Callable[[], datetime]

    def _events(self, group: str, start: datetime, end: datetime) -> list[tuple[int, str]]:
        """Read every event of one group in a span.

        Args:
            group: The log group.
            start: The span's start, inclusive.
            end: The span's end, exclusive.

        Returns:
            Each event's timestamp and message.

        Raises:
            StoreError: If a read fails.
        """
        found: list[tuple[int, str]] = []
        token: str | None = None
        for _ in range(MAX_LOG_PAGES):
            request: dict[str, object] = {
                "logGroupName": group,
                "startTime": _millis(start),
                "endTime": _millis(end) - 1,
            }
            if token is not None:
                request["nextToken"] = token
            try:
                page = self.client.filter_log_events(**request)
            except Exception as error:  # noqa: BLE001
                msg = f"reading log group {group} failed with {type(error).__name__}"
                raise StoreError(msg) from None
            events = page.get("events")
            for event in cast("list[object]", events) if isinstance(events, list) else []:
                if not isinstance(event, dict):
                    continue
                fields = cast("dict[str, object]", event)
                stamp, message = fields.get("timestamp"), fields.get("message")
                if isinstance(stamp, int) and isinstance(message, str):
                    found.append((stamp, message.rstrip("\n")))
            next_token = page.get("nextToken")
            if not isinstance(next_token, str) or not next_token:
                break
            token = next_token
        return found

    def _tail(self, lines: int, sme: str | None) -> list[str]:
        """Read the newest matching lines.

        Args:
            lines: The most lines to return.
            sme: Keep only this SME's lines, if given.

        Returns:
            The JSON lines, oldest first.
        """
        end = self.clock()
        oldest = end - self.window
        kept: list[tuple[int, str]] = []
        while len(kept) < lines and end > oldest:
            start = max(end - LOG_STEP, oldest)
            span: list[tuple[int, str]] = []
            for group in self.groups:
                span.extend(self._events(group, start, end))
            span.sort(key=lambda event: event[0])
            kept = [event for event in span if _is_json(event[1]) and matches(event[1], sme)] + kept
            end = start
        return [message for _, message in kept[-lines:]] if lines > 0 else []

    async def tail(self, lines: int, sme: str | None) -> list[str]:
        """Read the newest structured log lines.

        Args:
            lines: The most lines to return.
            sme: Keep only this SME's lines, if given.

        Returns:
            The JSON lines, oldest first.
        """
        return await asyncio.to_thread(self._tail, lines, sme)


def _is_json(line: str) -> bool:
    """Tell whether a log line is a structured JSON object.

    Args:
        line: The line.

    Returns:
        True for a JSON object, False for platform lines such as a Lambda's `START`.
    """
    try:
        payload: object = json.loads(line)
    except ValueError:
        return False
    return isinstance(payload, dict)
