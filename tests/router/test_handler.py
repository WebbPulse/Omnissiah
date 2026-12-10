"""Tests for the router's SQS batch handler and its Lambda wiring."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.cloud.ingress.aws import ChangeQueue
from omnissiah.cloud.ingress.changes import ChangeKind, decode_change, encode_change
from omnissiah.cloud.ingress.signatures import Provider
from omnissiah.cloud.router.aws import AgentQueues, S3RoutingTables, queue_name
from omnissiah.cloud.router.entrypoint import build
from omnissiah.cloud.router.files import PullRequestFilesError
from omnissiah.cloud.router.handler import RouterHandler, records
from omnissiah.cloud.router.routing import AgentRoute, RoutingTable, encode_table
from omnissiah.cloud.router.turns import UndeployedRuntime, WakeOutcome, WakeResult
from omnissiah.cloud.router.wakes import DueWake, SqsWakeScheduler, decode_due, encode_due
from omnissiah.core.events import decode_event
from omnissiah.core.models import WakeReason
from tests.fakes import ManualClock
from tests.router.support import (
    BUILDER,
    NOW,
    ORG,
    REVIEWER,
    TABLE,
    FakeQueues,
    FakeS3,
    change,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence

    from omnissiah.cloud.router.files import FilesSource, PullRequestFiles
    from omnissiah.core.models import AgentId

pytestmark = pytest.mark.component

BUCKET: Final = "omnissiah-config"
INGRESS_ARN: Final = "arn:aws:sqs:us-east-1:123456789012:omnissiah-ingress.fifo"
WAKE_ARN: Final = "arn:aws:sqs:us-east-1:123456789012:omnissiah-wakes"
DLQ_ARN: Final = "arn:aws:sqs:us-east-1:123456789012:omnissiah-sme-dlq.fifo"
PARKED_URL: Final = "https://sqs/omnissiah-parked.fifo"
WAKE_URL: Final = "https://sqs/omnissiah-wakes"


@dataclass
class RecordingStarter:
    """A turn starter that records each request.

    Attributes:
        woken: Each wake's org and agent.
        due_woken: Each due wake's org and agent.
        fail: Whether every request raises.
    """

    woken: list[tuple[str, AgentId]] = field(default_factory=list[tuple[str, "AgentId"]])
    due_woken: list[tuple[str, AgentId]] = field(default_factory=list[tuple[str, "AgentId"]])
    fail: bool = False

    async def wake(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Record a wake.

        Args:
            org_id: The org.
            agent_id: The agent.

        Returns:
            `STARTED`.

        Raises:
            RuntimeError: When `fail` is set.
        """
        if self.fail:
            msg = "launch failed"
            raise RuntimeError(msg)
        self.woken.append((org_id, agent_id))
        return WakeResult(WakeOutcome.STARTED)

    async def due(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Record a due wake.

        Args:
            org_id: The org.
            agent_id: The agent.

        Returns:
            `STARTED`.
        """
        self.due_woken.append((org_id, agent_id))
        return WakeResult(WakeOutcome.STARTED)


@dataclass
class FakeFilesSource:
    """Pull request files from a mapping, counting sessions and reads.

    Attributes:
        files: Each pull request's files, by repository and number.
        reads: Each read's repository and number, in order.
        sessions: How many sessions were opened.
        closed: How many sessions were closed.
    """

    files: dict[tuple[str, int], tuple[str, ...]] = field(
        default_factory=dict[tuple[str, int], tuple[str, ...]]
    )
    reads: list[tuple[str, int]] = field(default_factory=list[tuple[str, int]])
    sessions: int = 0
    closed: int = 0

    async def list_files(self, repo: str, number: int) -> Sequence[str]:
        """List a pull request's files.

        Args:
            repo: The repository.
            number: The pull request number.

        Returns:
            Its files.

        Raises:
            PullRequestFilesError: If the mapping does not hold the pull request.
        """
        self.reads.append((repo, number))
        if (repo, number) not in self.files:
            msg = f"{repo}#{number} is unknown"
            raise PullRequestFilesError(msg)
        return self.files[repo, number]

    @contextlib.asynccontextmanager
    async def session(self) -> AsyncGenerator[PullRequestFiles]:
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
class Rig:
    """A router handler over in-memory AWS clients.

    Attributes:
        s3: The config bucket.
        sqs: The queues.
        clock: The clock.
        starter: The turn starter.
        table: The test org's routing table.
        files: Where pull requests' files come from, or None to route by repository.
    """

    s3: FakeS3 = field(default_factory=FakeS3)
    sqs: FakeQueues = field(default_factory=FakeQueues)
    clock: ManualClock = field(default_factory=lambda: ManualClock(NOW))
    starter: RecordingStarter = field(default_factory=RecordingStarter)
    table: RoutingTable = TABLE
    files: FilesSource | None = None

    def __post_init__(self) -> None:
        """Store the routing table for the test org."""
        self.s3.objects[BUCKET, f"orgs/{ORG}/routing.json"] = encode_table(self.table).encode()

    @property
    def handler(self) -> RouterHandler:
        """Build the handler.

        Returns:
            The handler.
        """
        return RouterHandler(
            tables=S3RoutingTables(client=self.s3, bucket=BUCKET, clock=self.clock),
            agents=AgentQueues(client=self.sqs, prefix="omnissiah", dead_letter_arn=DLQ_ARN),
            parked=ChangeQueue(client=self.sqs, queue_url=PARKED_URL),
            starter=self.starter,
            scheduler=SqsWakeScheduler(client=self.sqs, queue_url=WAKE_URL, clock=self.clock),
            wake_queue_arn=WAKE_ARN,
            clock=self.clock,
            files=self.files,
        )

    def agent_bodies(self, agent_id: AgentId) -> list[str]:
        """Read the bodies sent to an agent's queue.

        Args:
            agent_id: The agent.

        Returns:
            The bodies.
        """
        suffix = queue_name("omnissiah", ORG, agent_id)
        return [body for url, body, _, _ in self.sqs.sent if url.endswith(suffix)]


def sqs_event(*bodies: tuple[str, str]) -> dict[str, object]:
    """Build a Lambda SQS event.

    Args:
        bodies: Each record's body and source queue ARN.

    Returns:
        The event, with message IDs `m0`, `m1` and so on.
    """
    return {
        "Records": [
            {"messageId": f"m{i}", "body": body, "eventSourceARN": arn}
            for i, (body, arn) in enumerate(bodies)
        ]
    }


def test_a_change_is_queued_for_each_agent_then_wakes_it() -> None:
    """A change is queued on each agent's own queue, then wakes it."""
    rig = Rig()
    body = encode_change(change(ChangeKind.PULL_REQUEST, repo="acme/api"))

    response = rig.handler.handle(sqs_event((body, INGRESS_ARN)))

    assert response == {"batchItemFailures": []}
    assert [decode_event(b).agent_id for b in rig.agent_bodies(BUILDER)] == [BUILDER]
    assert [decode_event(b).agent_id for b in rig.agent_bodies(REVIEWER)] == [REVIEWER]
    assert rig.starter.woken == [(ORG, BUILDER), (ORG, REVIEWER)]


PATH_TABLE: Final = RoutingTable(
    agents=(
        AgentRoute(
            BUILDER, repos=frozenset({"acme/api"}), paths=frozenset({("acme/api", "src/**")})
        ),
        AgentRoute(
            REVIEWER, repos=frozenset({"acme/api"}), paths=frozenset({("acme/api", "web/**")})
        ),
    ),
    repo_owners=frozenset({("acme/api", REVIEWER)}),
)


def pull_request(event_id: str, head_sha: str | None = "a" * 40) -> str:
    """Encode a change to pull request 7 on `acme/api`.

    Args:
        event_id: Its idempotency key.
        head_sha: The pull request's head commit.

    Returns:
        The message body.
    """
    found = change(ChangeKind.PULL_REQUEST, event_id=event_id, repo="acme/api")
    return encode_change(replace(found, head_sha=head_sha))


def test_a_pull_request_wakes_only_the_agent_owning_its_paths() -> None:
    """A pull request touching only one agent's paths wakes only that agent."""
    files = FakeFilesSource({("acme/api", 7): ("src/main.py",)})
    rig = Rig(table=PATH_TABLE, files=files)

    response = rig.handler.handle(sqs_event((pull_request("e1"), INGRESS_ARN)))

    assert response == {"batchItemFailures": []}
    assert rig.starter.woken == [(ORG, BUILDER)]
    assert rig.agent_bodies(REVIEWER) == []


def test_a_pull_request_no_agent_owns_reaches_the_repo_owner() -> None:
    """A pull request whose paths no agent owns reaches the repository's owner."""
    files = FakeFilesSource({("acme/api", 7): ("README.md",)})
    rig = Rig(table=PATH_TABLE, files=files)

    rig.handler.handle(sqs_event((pull_request("e1"), INGRESS_ARN)))

    assert rig.starter.woken == [(ORG, REVIEWER)]


def test_a_batch_reads_a_pull_requests_files_once_per_head_commit() -> None:
    """Changes to one pull request at one head commit share one read and one session."""
    files = FakeFilesSource({("acme/api", 7): ("src/main.py",)})
    rig = Rig(table=PATH_TABLE, files=files)

    rig.handler.handle(
        sqs_event(
            (pull_request("e1"), INGRESS_ARN),
            (pull_request("e2"), INGRESS_ARN),
            (pull_request("e3", head_sha="b" * 40), INGRESS_ARN),
        )
    )

    assert files.reads == [("acme/api", 7), ("acme/api", 7)]
    assert (files.sessions, files.closed) == (1, 1)


def test_unreadable_files_route_a_pull_request_by_repo() -> None:
    """When its files cannot be read, a pull request reaches every agent on its repository."""
    rig = Rig(table=PATH_TABLE, files=FakeFilesSource())

    response = rig.handler.handle(sqs_event((pull_request("e1"), INGRESS_ARN)))

    assert response == {"batchItemFailures": []}
    assert rig.starter.woken == [(ORG, BUILDER), (ORG, REVIEWER)]


def test_a_pull_request_on_a_repo_no_agent_is_on_reads_no_files() -> None:
    """A pull request no agent's repositories name is not read at all."""
    files = FakeFilesSource()
    rig = Rig(files=files)
    body = encode_change(change(ChangeKind.PULL_REQUEST, repo="acme/elsewhere"))

    rig.handler.handle(sqs_event((body, INGRESS_ARN)))

    assert files.reads == []


def test_a_change_needing_a_tracker_read_is_parked() -> None:
    """A change that needs a tracker read is parked, whole, and wakes no one."""
    rig = Rig()
    source = change(ChangeKind.ISSUE, event_id=None)

    response = rig.handler.handle(sqs_event((encode_change(source), INGRESS_ARN)))

    assert response == {"batchItemFailures": []}
    ((url, body, _, _),) = rig.sqs.sent
    assert url == PARKED_URL
    assert decode_change(body) == source
    assert rig.starter.woken == []


def test_a_parked_comment_still_wakes_the_agent_it_mentions() -> None:
    """A tracker comment is parked whole, and the agent it mentions is woken now."""
    rig = Rig()
    source = change(ChangeKind.COMMENT, provider=Provider.STANDUPLESS, body="@builder help")

    response = rig.handler.handle(sqs_event((encode_change(source), INGRESS_ARN)))

    assert response == {"batchItemFailures": []}
    assert [decode_change(b) for u, b, _, _ in rig.sqs.sent if u == PARKED_URL] == [source]
    assert [decode_event(b).reason for b in rig.agent_bodies(BUILDER)] == [WakeReason.MENTION]
    assert rig.agent_bodies(REVIEWER) == []
    assert rig.starter.woken == [(ORG, BUILDER)]


def test_an_org_without_a_routing_table_fails_its_record() -> None:
    """An org without a routing table fails its record, so it reaches the dead-letter queue."""
    rig = Rig()
    rig.s3.objects.clear()
    body = encode_change(change(ChangeKind.PULL_REQUEST, repo="acme/api"))

    response = rig.handler.handle(sqs_event((body, INGRESS_ARN)))

    assert response == {"batchItemFailures": [{"itemIdentifier": "m0"}]}
    assert rig.sqs.sent == []


def test_after_a_failure_every_later_record_fails_to_keep_fifo_order() -> None:
    """After one record fails, every later record fails too, keeping FIFO order."""
    rig = Rig()
    good = encode_change(change(ChangeKind.PULL_REQUEST, repo="acme/web"))

    response = rig.handler.handle(
        sqs_event((good, INGRESS_ARN), ("garbage", INGRESS_ARN), (good, INGRESS_ARN))
    )

    assert response == {"batchItemFailures": [{"itemIdentifier": "m1"}, {"itemIdentifier": "m2"}]}
    assert len(rig.agent_bodies(REVIEWER)) == 1


def test_a_failed_wake_fails_the_record_after_the_event_is_queued() -> None:
    """A failed wake fails the record, but the event is already on the agent's queue."""
    rig = Rig(starter=RecordingStarter(fail=True))
    body = encode_change(change(ChangeKind.SESSION, app_user_id="app-b"))

    response = rig.handler.handle(sqs_event((body, INGRESS_ARN)))

    assert response == {"batchItemFailures": [{"itemIdentifier": "m0"}]}
    assert len(rig.agent_bodies(BUILDER)) == 1


def test_a_due_wake_wakes_its_agent() -> None:
    """A due wake that is due wakes its agent."""
    rig = Rig()
    body = encode_due(DueWake(org_id=ORG, agent_id=BUILDER, at=NOW))

    assert rig.handler.handle(sqs_event((body, WAKE_ARN))) == {"batchItemFailures": []}
    assert rig.starter.due_woken == [(ORG, BUILDER)]


def test_a_due_wake_not_yet_due_is_sent_again() -> None:
    """A due wake not yet due is sent again with the remaining delay."""
    rig = Rig()
    at = NOW + timedelta(minutes=20)
    body = encode_due(DueWake(org_id=ORG, agent_id=BUILDER, at=at))

    rig.handler.handle(sqs_event((body, WAKE_ARN)))

    ((url, sent, delay),) = rig.sqs.delayed
    assert url == WAKE_URL
    assert decode_due(sent).at == at
    assert delay == 900
    assert rig.starter.due_woken == []


def test_records_skip_entries_without_a_message_id() -> None:
    """Records without a message ID are skipped and missing fields read as empty."""
    event: dict[str, object] = {"Records": [{"body": "x"}, "nope", {"messageId": "m1"}]}

    (record,) = records(event)

    assert (record.message_id, record.body, record.source_arn) == ("m1", "", "")
    assert records({}) == []


def test_build_wires_the_handler_from_the_environment() -> None:
    """The entry point wires the handler from the environment, with no runtime deployed."""
    sqs, s3 = FakeQueues(), FakeS3()
    environ = {
        "ROUTING_BUCKET": BUCKET,
        "AGENT_QUEUE_PREFIX": "omnissiah",
        "AGENT_DEAD_LETTER_ARN": DLQ_ARN,
        "PARKED_QUEUE_URL": PARKED_URL,
        "WAKE_QUEUE_URL": WAKE_URL,
        "WAKE_QUEUE_ARN": WAKE_ARN,
    }

    handler = build(environ, s3=s3, sqs=sqs, parked_sqs=sqs, wake_sqs=sqs)

    assert isinstance(handler.starter, UndeployedRuntime)
    assert handler.wake_queue_arn == WAKE_ARN
    assert handler.files is None


def test_build_requires_every_variable() -> None:
    """The entry point refuses an environment missing a variable."""
    with pytest.raises(KeyError):
        build({}, s3=FakeS3(), sqs=FakeQueues(), parked_sqs=FakeQueues(), wake_sqs=FakeQueues())
