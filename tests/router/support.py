"""Changes, routing tables and in-memory AWS clients and seams for the router tests."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from omnissiah.cloud.ingress.changes import ChangeKind, IngressChange, Origin
from omnissiah.cloud.ingress.signatures import Provider
from omnissiah.cloud.router.issues import IssueLookupError, TrackerUnavailableError
from omnissiah.cloud.router.routing import AgentRoute, RoutingTable
from omnissiah.core.manifest import Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import (
    Actor,
    AgentId,
    Issue,
    IssueKey,
    Scope,
    Status,
    StatusCategory,
    WakeReason,
)
from omnissiah.core.registry import DEFAULT_AUTONOMY, Sme, SmeStatus
from tests.ingress.support import AwsError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping

    from omnissiah.cloud.telemetry import MessageAttributeValue

ORG: Final = "acme"
NOW: Final = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
BUILDER: Final = AgentId("sme-builder")
REVIEWER: Final = AgentId("sme-reviewer")
OMNISSIAH: Final = Actor(actor_id="omni-bot", name="omnissiah")
HUMAN: Final = Actor(actor_id="user-1", name="ada")


def registered(agent_id: AgentId, status: SmeStatus = SmeStatus.DORMANT) -> Sme:
    """Describe an SME as the registry holds it.

    Args:
        agent_id: The SME's agent ID.
        status: Its status.

    Returns:
        The SME.
    """
    return Sme(
        agent_id=agent_id,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
        name="Builder",
        status=status,
        autonomy=DEFAULT_AUTONOMY,
        model=Model.OPUS,
        scope_ids=("builder",),
    )


TABLE: Final = RoutingTable(
    agents=(
        AgentRoute(
            BUILDER,
            app_user_ids=frozenset({"app-b"}),
            repos=frozenset({"Acme/api"}),
            handles=frozenset(
                {
                    (Provider.GITHUB, "omni-builder[bot]"),
                    (Provider.LINEAR, "builder-app"),
                    (Provider.STANDUPLESS, "Builder"),
                }
            ),
        ),
        AgentRoute(
            REVIEWER,
            app_user_ids=frozenset({"app-r"}),
            repos=frozenset({"acme/api", "acme/web"}),
            handles=frozenset(
                {(Provider.GITHUB, "omni-reviewer"), (Provider.STANDUPLESS, "reviewer")}
            ),
        ),
    ),
    own_actor_ids=frozenset({"omni-bot"}),
)
WORKSPACE: Final = "ws-acme"
SCOPE_TABLE: Final = RoutingTable(
    agents=(
        AgentRoute(
            BUILDER,
            handles=frozenset(
                {(Provider.LINEAR, "builder-app"), (Provider.STANDUPLESS, "Builder")}
            ),
            scope=Scope(team_keys=frozenset({"ENG"})),
        ),
        AgentRoute(REVIEWER, scope=Scope(labels=frozenset({"review"}))),
    ),
    own_actor_ids=frozenset({"omni-bot"}),
    standupless_workspace_id=WORKSPACE,
)
NO_SUCH_KEY: Final = "NoSuchKey"
NO_SUCH_QUEUE: Final = "AWS.SimpleQueueService.NonExistentQueue"
UNAVAILABLE: Final = "ServiceUnavailable"


def change(  # noqa: PLR0913
    kind: ChangeKind,
    *,
    event_id: str | None = "evt-1",
    repo: str | None = None,
    app_user_id: str | None = None,
    session_apps: tuple[str, ...] = (),
    provider: Provider = Provider.LINEAR,
    body: str = "",
) -> IngressChange:
    """Build an ingress change.

    Args:
        kind: What it is about.
        event_id: Its idempotency key.
        repo: Its repository.
        app_user_id: Its session's app user.
        session_apps: The app users whose session a comment is in.
        provider: Who sent it.
        body: The comment or prompt text.

    Returns:
        The change.
    """
    reasons = {
        ChangeKind.PULL_REQUEST: WakeReason.PR_REVIEW,
        ChangeKind.SESSION: WakeReason.DELEGATION,
        ChangeKind.PROMPT: WakeReason.DELEGATION,
        ChangeKind.COMMENT: WakeReason.COMMENT,
        ChangeKind.ISSUE: WakeReason.ISSUE_ENTERED_SCOPE,
    }
    return IngressChange(
        origin=Origin(org_id=ORG, provider=provider, received_at=NOW, delivery_id="d1"),
        kind=kind,
        reason=reasons[kind],
        source="linear",
        occurred_at=NOW,
        event_id=event_id,
        subject="Fix the thing",
        actor=HUMAN,
        repo=repo,
        pull_request=7 if kind is ChangeKind.PULL_REQUEST else None,
        issue="ENG-1",
        app_user_id=app_user_id,
        session_apps=session_apps,
        body=body,
    )


def tracker_issue(
    key: str = "ENG-1",
    *,
    labels: tuple[str, ...] = (),
    category: StatusCategory = StatusCategory.STARTED,
) -> Issue:
    """Build an issue as a tracker reads it.

    Args:
        key: Its key, whose prefix is its team.
        labels: Its labels.
        category: Its status's workflow stage.

    Returns:
        The issue.
    """
    return Issue(
        key=IssueKey(key),
        title=f"Title of {key}",
        status=Status(category.value, category),
        labels=labels,
    )


@dataclass
class FakeIssues:
    """Tracker issues from a mapping, counting sessions and reads.

    Attributes:
        issues: Each issue, by provider and key.
        reads: Each read's provider, key and workspace, in order.
        unavailable: Whether every read finds no credential.
        failing: Whether every read fails.
        sessions: How many sessions were opened.
        closed: How many sessions were closed.
    """

    issues: dict[tuple[Provider, str], Issue] = field(
        default_factory=dict[tuple[Provider, str], Issue]
    )
    reads: list[tuple[Provider, str, str | None]] = field(
        default_factory=list[tuple[Provider, str, "str | None"]]
    )
    unavailable: bool = False
    failing: bool = False
    sessions: int = 0
    closed: int = 0

    async def get_issue(
        self, provider: Provider, key: str, workspace_id: str | None
    ) -> Issue | None:
        """Read an issue.

        Args:
            provider: The tracker.
            key: The issue's key.
            workspace_id: The Standupless workspace, if any.

        Returns:
            The issue, or None when the mapping does not hold it.

        Raises:
            TrackerUnavailableError: When `unavailable` is set.
            IssueLookupError: When `failing` is set.
        """
        self.reads.append((provider, key, workspace_id))
        if self.unavailable:
            msg = "no credential"
            raise TrackerUnavailableError(msg)
        if self.failing:
            msg = "tracker down"
            raise IssueLookupError(msg)
        return self.issues.get((provider, key))

    @contextlib.asynccontextmanager
    async def session(self) -> AsyncGenerator[FakeIssues]:
        """Open a session over the mapping.

        Yields:
            This source.
        """
        self.sessions += 1
        try:
            yield self
        finally:
            self.closed += 1


@dataclass
class FakeBody:
    """An S3 object body.

    Attributes:
        data: The bytes.
    """

    data: bytes

    def read(self) -> bytes:
        """Read the body.

        Returns:
            The bytes.
        """
        return self.data


@dataclass
class FakeS3:
    """An in-memory S3 bucket.

    Attributes:
        objects: Each object's bytes by bucket and key.
        reads: How many reads were made.
        fail: An error every read raises instead, if set.
    """

    objects: dict[tuple[str, str], bytes] = field(default_factory=dict[tuple[str, str], bytes])
    reads: int = 0
    fail: Exception | None = None

    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, object]:  # noqa: N803
        """Read an object.

        Args:
            Bucket: The bucket.
            Key: The key.

        Returns:
            The response.

        Raises:
            AwsError: When the object is missing.
        """
        self.reads += 1
        if self.fail is not None:
            raise self.fail
        data = self.objects.get((Bucket, Key))
        if data is None:
            raise AwsError(NO_SUCH_KEY)
        return {"Body": FakeBody(data)}


@dataclass
class FakeQueues:
    """In-memory SQS queues, FIFO or delayed standard.

    Attributes:
        queues: Each queue's attributes and tags by name.
        sent: Each FIFO message's queue URL, body, group and deduplication ID.
        delayed: Each delayed message's queue URL, body and delay.
        attributes: Each message's queue URL and attributes, FIFO or delayed, in send
            order.
        lookups: How many URL lookups were made.
        fail: An error every call raises instead, if set.
    """

    queues: dict[str, tuple[Mapping[str, str], Mapping[str, str]]] = field(
        default_factory=dict[str, "tuple[Mapping[str, str], Mapping[str, str]]"]
    )
    sent: list[tuple[str, str, str, str]] = field(default_factory=list[tuple[str, str, str, str]])
    delayed: list[tuple[str, str, int]] = field(default_factory=list[tuple[str, str, int]])
    attributes: list[tuple[str, Mapping[str, MessageAttributeValue]]] = field(
        default_factory=list["tuple[str, Mapping[str, MessageAttributeValue]]"]
    )
    lookups: int = 0
    fail: Exception | None = None

    def get_queue_url(self, *, QueueName: str) -> Mapping[str, object]:  # noqa: N803
        """Look up a queue.

        Args:
            QueueName: The name.

        Returns:
            The response.

        Raises:
            AwsError: When the queue does not exist.
        """
        self.lookups += 1
        if self.fail is not None:
            raise self.fail
        if QueueName not in self.queues:
            raise AwsError(NO_SUCH_QUEUE)
        return {"QueueUrl": f"https://sqs/{QueueName}"}

    def create_queue(
        self,
        *,
        QueueName: str,  # noqa: N803
        Attributes: Mapping[str, str],  # noqa: N803
        tags: Mapping[str, str],
    ) -> Mapping[str, object]:
        """Create a queue.

        Args:
            QueueName: The name.
            Attributes: The attributes.
            tags: The tags.

        Returns:
            The response.
        """
        if self.fail is not None:
            raise self.fail
        self.queues[QueueName] = (Attributes, tags)
        return {"QueueUrl": f"https://sqs/{QueueName}"}

    def send_message(  # noqa: PLR0913
        self,
        *,
        QueueUrl: str,  # noqa: N803
        MessageBody: str,  # noqa: N803
        MessageGroupId: str = "",  # noqa: N803
        MessageDeduplicationId: str = "",  # noqa: N803
        DelaySeconds: int | None = None,  # noqa: N803
        MessageAttributes: Mapping[str, MessageAttributeValue] | None = None,  # noqa: N803
    ) -> Mapping[str, object]:
        """Record a message.

        Args:
            QueueUrl: The queue.
            MessageBody: The body.
            MessageGroupId: The FIFO group.
            MessageDeduplicationId: The FIFO deduplication ID.
            DelaySeconds: The delay, for a standard queue.
            MessageAttributes: The attributes.

        Returns:
            An empty response.
        """
        if self.fail is not None:
            raise self.fail
        if DelaySeconds is None:
            self.sent.append((QueueUrl, MessageBody, MessageGroupId, MessageDeduplicationId))
        else:
            self.delayed.append((QueueUrl, MessageBody, DelaySeconds))
        self.attributes.append((QueueUrl, MessageAttributes or {}))
        return {}


@dataclass
class FakeLeases:
    """Turn leases, held by a set of agents.

    Attributes:
        holders: The agents whose turn is running.
    """

    holders: set[AgentId] = field(default_factory=set[AgentId])

    async def held(self, agent_id: AgentId) -> bool:
        """Tell whether an agent's lease is held.

        Args:
            agent_id: The agent.

        Returns:
            Whether it is.
        """
        return agent_id in self.holders


@dataclass
class FakeLauncher:
    """Records launched turns.

    Attributes:
        launched: Each launch's org and agent.
    """

    launched: list[tuple[str, AgentId]] = field(default_factory=list[tuple[str, AgentId]])

    async def launch(self, org_id: str, agent_id: AgentId) -> None:
        """Record a launch.

        Args:
            org_id: The org.
            agent_id: The agent.
        """
        self.launched.append((org_id, agent_id))


@dataclass
class FakeScheduler:
    """Records scheduled due wakes.

    Attributes:
        scheduled: Each wake's org, agent and due time.
    """

    scheduled: list[tuple[str, AgentId, datetime]] = field(
        default_factory=list[tuple[str, AgentId, datetime]]
    )

    async def schedule(self, org_id: str, agent_id: AgentId, at: datetime) -> None:
        """Record a wake.

        Args:
            org_id: The org.
            agent_id: The agent.
            at: When it is due.
        """
        self.scheduled.append((org_id, agent_id, at))
