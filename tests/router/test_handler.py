"""Tests for the router's SQS batch handler and its Lambda wiring."""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.cloud.ingress.aws import ChangeQueue
from omnissiah.cloud.ingress.changes import ChangeKind, decode_change, encode_change
from omnissiah.cloud.ingress.signatures import Provider
from omnissiah.cloud.router.aws import AgentQueues, S3RoutingTables, queue_name
from omnissiah.cloud.router.entrypoint import build, tracker_issues
from omnissiah.cloud.router.files import PullRequestFilesError
from omnissiah.cloud.router.handler import RouterHandler, records
from omnissiah.cloud.router.issues import TrackerIssuesSource
from omnissiah.cloud.router.routing import AgentRoute, RoutingTable, encode_table
from omnissiah.cloud.router.turns import UndeployedRuntime, WakeOutcome, WakeResult
from omnissiah.cloud.router.wakes import DueWake, SqsWakeScheduler, decode_due, encode_due
from omnissiah.core.events import decode_event, event_key
from omnissiah.core.models import IssueKey, StatusCategory, WakeReason
from omnissiah.observability.redaction import Redactor
from tests.fakes import ManualClock
from tests.ingress.support import FakeSsm
from tests.router.support import (
    BUILDER,
    NOW,
    ORG,
    REVIEWER,
    SCOPE_TABLE,
    TABLE,
    WORKSPACE,
    FakeIssues,
    FakeQueues,
    FakeS3,
    change,
    tracker_issue,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping, Sequence

    from omnissiah.cloud.ingress.changes import IngressChange
    from omnissiah.cloud.router.files import FilesSource, PullRequestFiles
    from omnissiah.core.models import AgentId

pytestmark = pytest.mark.component

BUCKET: Final = "omnissiah-config"
INGRESS_ARN: Final = "arn:aws:sqs:us-east-1:123456789012:omnissiah-ingress.fifo"
WAKE_ARN: Final = "arn:aws:sqs:us-east-1:123456789012:omnissiah-wakes"
PARKED_ARN: Final = "arn:aws:sqs:us-east-1:123456789012:omnissiah-parked.fifo"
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
        runs: Each commit's check runs, by repository and commit.
        sessions: How many sessions were opened.
        closed: How many sessions were closed.
    """

    files: dict[tuple[str, int], tuple[str, ...]] = field(
        default_factory=dict[tuple[str, int], tuple[str, ...]]
    )
    reads: list[tuple[str, int]] = field(default_factory=list[tuple[str, int]])
    runs: dict[tuple[str, str], list[dict[str, object]]] = field(
        default_factory=dict[tuple[str, str], list[dict[str, object]]]
    )
    sessions: int = 0
    closed: int = 0

    async def list_check_runs(self, repo: str, head_sha: str) -> Sequence[Mapping[str, object]]:
        """List a commit's check runs.

        Args:
            repo: The repository.
            head_sha: The commit.

        Returns:
            Its check runs.

        Raises:
            PullRequestFilesError: If the mapping does not hold the commit.
        """
        if (repo, head_sha) not in self.runs:
            msg = f"{repo}@{head_sha} is unknown"
            raise PullRequestFilesError(msg)
        return self.runs[repo, head_sha]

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
        issues: Where tracker issues come from, or None to park every change needing one.
    """

    s3: FakeS3 = field(default_factory=FakeS3)
    sqs: FakeQueues = field(default_factory=FakeQueues)
    clock: ManualClock = field(default_factory=lambda: ManualClock(NOW))
    starter: RecordingStarter = field(default_factory=RecordingStarter)
    table: RoutingTable = TABLE
    files: FilesSource | None = None
    issues: FakeIssues | None = None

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
            issues=self.issues,
            parked_queue_arn=PARKED_ARN,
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


HEAD: Final = "a" * 40
CI_SOURCE: Final = "github:acme/api"


def ci_passed(delivery_id: str = "d1", head_sha: str = HEAD) -> str:
    """Encode a candidate pass, as ingress emits it for one passing check run.

    Args:
        delivery_id: The webhook delivery it came in.
        head_sha: The head commit the run checked.

    Returns:
        The message body.
    """
    found = change(ChangeKind.PULL_REQUEST, repo="acme/api", provider=Provider.GITHUB)
    return encode_change(
        replace(
            found,
            origin=replace(found.origin, delivery_id=delivery_id),
            reason=WakeReason.CI_PASSED,
            source=CI_SOURCE,
            event_id=event_key(WakeReason.CI_PASSED, CI_SOURCE, "acme/api", 7, head_sha),
            subject=f"check run from {delivery_id} passed",
            issue=None,
            head_sha=head_sha,
        )
    )


def check_run(
    run_id: int, status: str = "completed", conclusion: str | None = "success", app: str = "ci"
) -> dict[str, object]:
    """Build a check run object as GitHub lists it on a commit.

    Args:
        run_id: Its ID.
        status: Its status.
        conclusion: Its conclusion, None while it runs.
        app: The slug of the App that ran it.

    Returns:
        The check run.
    """
    return {
        "id": run_id,
        "name": f"check-{run_id}",
        "head_sha": HEAD,
        "status": status,
        "conclusion": conclusion,
        "completed_at": "2026-12-14T12:00:00Z",
        "app": {"id": sum(map(ord, app)), "slug": app},
    }


def ci_rig(*runs: dict[str, object], files: bool = True) -> Rig:
    """Build a rig whose head commit on `acme/api` carries some check runs.

    Args:
        runs: The check runs on the head.
        files: Whether a forge session is wired at all.

    Returns:
        The rig.
    """
    return Rig(files=FakeFilesSource(runs={("acme/api", HEAD): list(runs)}) if files else None)


def test_a_candidate_pass_on_an_all_green_head_is_delivered() -> None:
    """A candidate pass is delivered once every check run on its head finished green."""
    rig = ci_rig(check_run(1), check_run(2, conclusion="skipped"), check_run(3))

    response = rig.handler.handle(sqs_event((ci_passed(), INGRESS_ARN)))

    assert response == {"batchItemFailures": []}
    assert rig.starter.woken == [(ORG, BUILDER), (ORG, REVIEWER)]
    (body,) = rig.agent_bodies(BUILDER)
    event = decode_event(body)
    assert event.reason is WakeReason.CI_PASSED
    assert event.event_id == event_key(WakeReason.CI_PASSED, CI_SOURCE, "acme/api", 7, HEAD)


@pytest.mark.parametrize(
    "runs",
    [
        (check_run(1), check_run(2, status="in_progress", conclusion=None)),
        (check_run(1), check_run(2, status="queued", conclusion=None)),
        (check_run(1), check_run(2, conclusion="failure")),
        (),
    ],
)
def test_a_candidate_pass_on_a_head_not_all_green_is_dropped(
    runs: tuple[dict[str, object], ...],
) -> None:
    """A candidate pass is dropped while a check runs, after one failed, or with none."""
    rig = ci_rig(*runs)

    response = rig.handler.handle(sqs_event((ci_passed(), INGRESS_ARN)))

    assert response == {"batchItemFailures": []}
    assert rig.starter.woken == []
    assert rig.sqs.sent == []


def test_a_candidate_pass_without_a_forge_session_is_dropped() -> None:
    """Without a GitHub session to confirm it, a candidate pass wakes no one."""
    rig = ci_rig(check_run(1), files=False)

    rig.handler.handle(sqs_event((ci_passed(), INGRESS_ARN)))

    assert rig.starter.woken == []
    assert rig.sqs.sent == []


def test_a_candidate_pass_whose_checks_cannot_be_read_is_dropped() -> None:
    """A head whose check runs GitHub will not list is not confirmed."""
    rig = ci_rig(check_run(1))

    rig.handler.handle(sqs_event((ci_passed(head_sha="b" * 40), INGRESS_ARN)))

    assert rig.starter.woken == []


def test_candidate_passes_for_one_head_share_one_event_id() -> None:
    """Two passing runs on one head make two candidates that dedupe to one event."""
    rig = ci_rig(check_run(1), check_run(2))

    rig.handler.handle(sqs_event((ci_passed("d1"), INGRESS_ARN), (ci_passed("d2"), INGRESS_ARN)))

    ids = {decode_event(body).event_id for body in rig.agent_bodies(BUILDER)}
    assert ids == {event_key(WakeReason.CI_PASSED, CI_SOURCE, "acme/api", 7, HEAD)}


def test_a_pass_only_the_apps_own_checks_decide_is_dropped() -> None:
    """A head whose every deciding run is the App's own wakes no one, as the poller drops it."""
    own = ci_rig(check_run(1, app="omni-builder"), check_run(2, app="omni-builder"))
    mixed = ci_rig(check_run(1, app="omni-builder"), check_run(2))

    own.handler.handle(sqs_event((ci_passed(), INGRESS_ARN)))
    mixed.handler.handle(sqs_event((ci_passed(), INGRESS_ARN)))

    assert own.starter.woken == []
    assert mixed.starter.woken == [(ORG, BUILDER), (ORG, REVIEWER)]


def test_a_change_needing_a_tracker_read_is_parked() -> None:
    """A change that needs a tracker read is parked, whole, and wakes no one."""
    rig = Rig()
    source = change(ChangeKind.COMMENT)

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


def test_a_change_for_an_org_without_a_routing_table_is_acknowledged_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A change for an org with no routing table is dropped with a warning, not retried."""
    rig = Rig()
    rig.s3.objects.clear()
    body = encode_change(change(ChangeKind.SESSION, app_user_id="app-b"))

    with caplog.at_level(logging.WARNING, logger="omnissiah.cloud.router.handler"):
        response = rig.handler.handle(sqs_event((body, INGRESS_ARN)))

    assert response == {"batchItemFailures": []}
    assert rig.sqs.sent == []
    assert rig.starter.woken == []
    assert any(f"org {ORG} has no routing table" in m for m in caplog.messages)


def test_a_missing_routing_table_does_not_fail_the_records_after_it() -> None:
    """A change dropped for want of a routing table lets later records in the batch route."""
    rig = Rig()
    routed = change(ChangeKind.PULL_REQUEST, repo="acme/web")
    orphan = replace(routed, origin=replace(routed.origin, org_id="unrouted"))

    response = rig.handler.handle(
        sqs_event((encode_change(orphan), INGRESS_ARN), (encode_change(routed), INGRESS_ARN))
    )

    assert response == {"batchItemFailures": []}
    assert len(rig.agent_bodies(REVIEWER)) == 1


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


def scoped(issues: FakeIssues) -> Rig:
    """Build a rig over the scope table, reading issues from a fake tracker.

    Args:
        issues: The fake tracker.

    Returns:
        The rig.
    """
    return Rig(table=SCOPE_TABLE, issues=issues)


def parked(source: IngressChange) -> dict[str, object]:
    """Build an event of one record from the parked queue.

    Args:
        source: The parked change.

    Returns:
        The event.
    """
    return sqs_event((encode_change(source), PARKED_ARN))


@pytest.mark.parametrize("provider", [Provider.LINEAR, Provider.STANDUPLESS])
def test_a_parked_tracker_comment_reaches_its_scopes_agent_queue(provider: Provider) -> None:
    """A parked tracker comment is read from its tracker and queued for the agent in scope."""
    issues = FakeIssues({(provider, "ENG-1"): tracker_issue("ENG-1")})
    rig = scoped(issues)
    source = change(ChangeKind.COMMENT, provider=provider)

    response = rig.handler.handle(parked(source))

    assert response == {"batchItemFailures": []}
    assert issues.reads == [(provider, "ENG-1", WORKSPACE)]
    ((body,),) = [rig.agent_bodies(BUILDER)]
    event = decode_event(body)
    assert (event.reason, event.issue) == (WakeReason.COMMENT, IssueKey("ENG-1"))
    assert rig.agent_bodies(REVIEWER) == []
    assert rig.starter.woken == [(ORG, BUILDER)]
    assert all(url != PARKED_URL for url, _, _, _ in rig.sqs.sent)
    assert (issues.sessions, issues.closed) == (1, 1)


def test_a_parked_linear_change_is_read_by_its_issue_id() -> None:
    """A parked Linear change carrying only the issue's ID is read by that ID."""
    issues = FakeIssues({(Provider.LINEAR, "uuid-1"): tracker_issue("ENG-1")})
    rig = scoped(issues)
    source = replace(change(ChangeKind.COMMENT), issue=None, upstream_issue_id="uuid-1")

    rig.handler.handle(parked(source))

    assert [decode_event(b).issue for b in rig.agent_bodies(BUILDER)] == [IssueKey("ENG-1")]


def test_a_batch_reads_each_issue_once() -> None:
    """Two parked changes to one issue read it once per invocation."""
    issues = FakeIssues({(Provider.LINEAR, "ENG-1"): tracker_issue("ENG-1")})
    rig = scoped(issues)
    first = change(ChangeKind.COMMENT)
    second = replace(first, occurred_at=NOW + timedelta(minutes=1))

    response = rig.handler.handle(
        sqs_event((encode_change(first), PARKED_ARN), (encode_change(second), PARKED_ARN))
    )

    assert response == {"batchItemFailures": []}
    assert len(issues.reads) == 1
    assert len(rig.agent_bodies(BUILDER)) == 2


def test_a_drained_comment_skips_the_agent_it_already_woke_by_mention() -> None:
    """A parked comment reaches its scope, minus the agent woken by mention when parked."""
    issue = tracker_issue("ENG-1", labels=("review",))
    rig = scoped(FakeIssues({(Provider.STANDUPLESS, "ENG-1"): issue}))
    source = change(ChangeKind.COMMENT, provider=Provider.STANDUPLESS, body="@builder look")

    rig.handler.handle(parked(source))

    assert rig.agent_bodies(BUILDER) == []
    assert [decode_event(b).reason for b in rig.agent_bodies(REVIEWER)] == [WakeReason.COMMENT]


@pytest.mark.parametrize(
    "body",
    [
        "not a change",
        encode_change(change(ChangeKind.PULL_REQUEST, repo="acme/api")),
        encode_change(change(ChangeKind.COMMENT, provider=Provider.GITHUB)),
        encode_change(replace(change(ChangeKind.COMMENT), issue=None)),
        encode_change(change(ChangeKind.COMMENT, provider=Provider.STANDUPLESS)),
    ],
)
def test_an_unroutable_parked_record_is_acknowledged(body: str) -> None:
    """A parked record that can never route is acknowledged, not retried forever."""
    rig = scoped(FakeIssues())

    response = rig.handler.handle(sqs_event((body, PARKED_ARN)))

    assert response == {"batchItemFailures": []}
    assert rig.sqs.sent == []


def test_a_parked_change_for_an_org_without_a_table_is_acknowledged() -> None:
    """A parked change whose org has no routing table is acknowledged."""
    rig = scoped(FakeIssues())
    rig.s3.objects.clear()

    response = rig.handler.handle(parked(change(ChangeKind.COMMENT)))

    assert response == {"batchItemFailures": []}


@pytest.mark.parametrize("issues", [FakeIssues(unavailable=True), FakeIssues(failing=True), None])
def test_a_parked_change_whose_tracker_cannot_be_read_is_retried(
    issues: FakeIssues | None,
) -> None:
    """A parked change whose tracker cannot be read yet fails, so it is received again."""
    rig = Rig(table=SCOPE_TABLE, issues=issues)

    response = rig.handler.handle(parked(change(ChangeKind.COMMENT)))

    assert response == {"batchItemFailures": [{"itemIdentifier": "m0"}]}
    assert rig.sqs.sent == []


SESSION_TABLE: Final = replace(
    SCOPE_TABLE,
    agents=tuple(replace(a, app_user_ids=frozenset({"app-1"})) for a in SCOPE_TABLE.agents),
)


def test_a_live_session_reaches_only_the_scope_holding_its_issue() -> None:
    """A session on an app every agent shares is read and goes to the one agent in scope."""
    issue = tracker_issue("OPS-1", labels=("review",))
    rig = Rig(table=SESSION_TABLE, issues=FakeIssues({(Provider.LINEAR, "ENG-1"): issue}))
    source = change(ChangeKind.SESSION, app_user_id="app-1")

    response = rig.handler.handle(sqs_event((encode_change(source), INGRESS_ARN)))

    assert response == {"batchItemFailures": []}
    assert rig.starter.woken == [(ORG, REVIEWER)]
    assert all(url != PARKED_URL for url, _, _, _ in rig.sqs.sent)


def test_a_parked_session_is_replayed_to_the_scope_holding_its_issue() -> None:
    """A session parked for want of a read goes to the agent whose scope holds its issue."""
    issues = FakeIssues({(Provider.LINEAR, "ENG-1"): tracker_issue("ENG-1")})
    rig = Rig(table=SESSION_TABLE, issues=issues)

    rig.handler.handle(parked(change(ChangeKind.SESSION, app_user_id="app-1")))

    assert rig.starter.woken == [(ORG, BUILDER)]


def test_a_parked_session_one_agent_now_owns_is_routed_without_a_read() -> None:
    """A parked session whose app user only one agent owns now goes to it unread."""
    issues = FakeIssues()
    rig = Rig(table=replace(SESSION_TABLE, agents=SESSION_TABLE.agents[1:]), issues=issues)

    rig.handler.handle(parked(change(ChangeKind.SESSION, app_user_id="app-1")))

    assert rig.starter.woken == [(ORG, REVIEWER)]
    assert issues.reads == []


def test_a_parked_summons_wakes_only_the_scope_holding_its_issue() -> None:
    """A parked delegation to the shared app is read and goes to the one SME in scope."""
    issues = FakeIssues({(Provider.STANDUPLESS, "ENG-1"): tracker_issue("ENG-1")})
    rig = Rig(table=SESSION_TABLE, issues=issues)
    source = change(ChangeKind.ISSUE, app_user_id="app-1", provider=Provider.STANDUPLESS)

    rig.handler.handle(parked(source))

    assert rig.starter.woken == [(ORG, BUILDER)]
    assert [decode_event(b).reason for b in rig.agent_bodies(BUILDER)] == [WakeReason.DELEGATION]


def test_a_parked_mention_of_a_shared_handle_wakes_its_owner_once() -> None:
    """A parked comment mentioning every SME's handle wakes the issue's owner, as mentioned."""
    handles = frozenset({(Provider.STANDUPLESS, "omni")})
    table = replace(
        SESSION_TABLE, agents=tuple(replace(a, handles=handles) for a in SESSION_TABLE.agents)
    )
    issues = FakeIssues(
        {(Provider.STANDUPLESS, "ENG-1"): tracker_issue("OPS-1", labels=("review",))}
    )
    rig = Rig(table=table, issues=issues)
    source = change(ChangeKind.COMMENT, provider=Provider.STANDUPLESS, body="@omni look")

    rig.handler.handle(parked(source))

    assert rig.starter.woken == [(ORG, REVIEWER)]
    assert [decode_event(b).reason for b in rig.agent_bodies(REVIEWER)] == [WakeReason.MENTION]


def test_a_live_tracker_comment_is_routed_by_scope_without_parking() -> None:
    """A live tracker comment is read from its tracker and routed by scope, not parked."""
    issue = tracker_issue("ENG-1", labels=("review",))
    rig = scoped(FakeIssues({(Provider.LINEAR, "ENG-1"): issue}))

    response = rig.handler.handle(
        sqs_event((encode_change(change(ChangeKind.COMMENT)), INGRESS_ARN))
    )

    assert response == {"batchItemFailures": []}
    assert all(url != PARKED_URL for url, _, _, _ in rig.sqs.sent)
    assert rig.starter.woken == [(ORG, BUILDER), (ORG, REVIEWER)]


def test_a_live_change_on_a_closed_issue_wakes_no_one() -> None:
    """A live change on a completed issue wakes no agent and is not parked."""
    issue = tracker_issue("ENG-1", category=StatusCategory.COMPLETED)
    rig = scoped(FakeIssues({(Provider.LINEAR, "ENG-1"): issue}))

    rig.handler.handle(sqs_event((encode_change(change(ChangeKind.COMMENT)), INGRESS_ARN)))

    assert rig.sqs.sent == []


def test_a_live_change_on_a_missing_issue_is_not_parked() -> None:
    """A live comment on an issue the tracker lacks wakes only its mention, and is not parked."""
    rig = scoped(FakeIssues())
    source = change(ChangeKind.COMMENT, provider=Provider.STANDUPLESS, body="@builder look")

    response = rig.handler.handle(sqs_event((encode_change(source), INGRESS_ARN)))

    assert response == {"batchItemFailures": []}
    assert all(url != PARKED_URL for url, _, _, _ in rig.sqs.sent)
    assert rig.starter.woken == [(ORG, BUILDER)]


@pytest.mark.parametrize("issues", [FakeIssues(unavailable=True), FakeIssues(failing=True)])
def test_a_live_change_whose_tracker_cannot_be_read_is_parked(issues: FakeIssues) -> None:
    """A live change whose tracker cannot be read is parked, as before credentials existed."""
    rig = scoped(issues)
    source = change(ChangeKind.COMMENT)

    response = rig.handler.handle(sqs_event((encode_change(source), INGRESS_ARN)))

    assert response == {"batchItemFailures": []}
    assert [decode_change(b) for u, b, _, _ in rig.sqs.sent if u == PARKED_URL] == [source]


def test_tracker_issues_are_wired_only_when_a_parameter_is_named() -> None:
    """Tracker reads are wired from the environment's parameters, and off without them."""
    ssm, redactor = FakeSsm(), Redactor()
    environ = {"STANDUPLESS_PARAMETER": "s", "STANDUPLESS_API_URL": "https://api.example.test"}

    source = tracker_issues(environ, ssm=ssm, redactor=redactor)

    assert isinstance(source, TrackerIssuesSource)
    assert (source.standupless_secret, source.linear_secret) == ("s", "")
    assert source.standupless_api_url == "https://api.example.test"
    assert tracker_issues({}, ssm=ssm, redactor=redactor) is None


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
    assert handler.issues is None
    assert handler.parked_queue_arn == ""


def test_build_starts_turns_only_when_model_invocation_is_enabled() -> None:
    """A wired starter is used only where the environment lets turns call a model."""
    sqs, s3, starter = FakeQueues(), FakeS3(), RecordingStarter()
    environ = {
        "ROUTING_BUCKET": BUCKET,
        "AGENT_QUEUE_PREFIX": "omnissiah",
        "AGENT_DEAD_LETTER_ARN": DLQ_ARN,
        "PARKED_QUEUE_URL": PARKED_URL,
        "WAKE_QUEUE_URL": WAKE_URL,
        "WAKE_QUEUE_ARN": WAKE_ARN,
    }

    gated = build(environ, s3=s3, sqs=sqs, parked_sqs=sqs, wake_sqs=sqs, starter=starter)
    enabled = build(
        {**environ, "OMNISSIAH_MODEL_INVOCATION_ENABLED": "true"},
        s3=s3,
        sqs=sqs,
        parked_sqs=sqs,
        wake_sqs=sqs,
        starter=starter,
    )

    assert isinstance(gated.starter, UndeployedRuntime)
    assert enabled.starter is starter


def test_build_requires_every_variable() -> None:
    """The entry point refuses an environment missing a variable."""
    with pytest.raises(KeyError):
        build({}, s3=FakeS3(), sqs=FakeQueues(), parked_sqs=FakeQueues(), wake_sqs=FakeQueues())
