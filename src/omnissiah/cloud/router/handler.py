"""The router's SQS batch handler.

The router's Lambda reads three queues:

- The ingress FIFO queue. Each change is routed through its org's routing table, and a
  pull request change by the files it touches when a `FilesSource` is wired: every
  agent event goes to the agent's own queue and then wakes the agent. An issue change,
  a comment on a tracker issue, or an agent session's change that several agents could
  own, is routed by the issue's scope when an `IssuesSource` can read it from its
  tracker; when it cannot, the change goes to the
  parked queue, though the agents it mentions are still woken. An issue the tracker
  does not have wakes only the agents mentioned. A change for an org with no routing
  table is acknowledged and logged as a warning, since retrying cannot route it until
  the org's table is published. A candidate `ci_passed`, which ingress emits for any
  passing check run, is first confirmed against every check run on the pull request's
  head, as the poller reads them (`confirmed_pass`): it is delivered only once every check
  on the head finished green, and dropped otherwise, or when no GitHub session is wired,
  since the last green run's webhook yields it again. A message that does not decode
  fails its record, so after the queue's receive limit the change lands in the ingress
  dead-letter queue, whose alarm fires.
- The parked FIFO queue. Each change is routed by its issue's scope, now read from the
  tracker, to the agents it did not already reach by mention. A change that cannot be
  routed at all (a message that does not decode, an org with no routing table, a change
  on no tracker issue, or an issue the tracker does not have) is acknowledged and
  logged. A change whose tracker cannot be read yet, for want of a credential or because
  the read failed, fails its record and is retried until the queue's retention drops it.
  A change the current table can route without a read, such as a session whose app user
  only one agent now owns, is routed without one.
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
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Protocol, TypedDict, cast

from opentelemetry.trace import SpanKind

from omnissiah.adapters.github._payload import GitHubApiError
from omnissiah.adapters.github.auth import RepoRef
from omnissiah.adapters.github.normalize import CHANGE_REASONS, head_checks_change, is_app
from omnissiah.cloud.ingress.changes import ChangeKind, MessageError, decode_change
from omnissiah.cloud.ingress.signatures import Provider
from omnissiah.cloud.router.files import ChangedFiles
from omnissiah.cloud.router.issues import (
    IssueLookupError,
    LookedUpIssues,
    TrackerUnavailableError,
)
from omnissiah.cloud.router.routing import mentioned, needs_tracker, route
from omnissiah.cloud.router.wakes import decode_due
from omnissiah.cloud.telemetry import change_fields, record_carrier
from omnissiah.core.models import WakeReason
from omnissiah.observability import (
    SpanName,
    extract_context,
    log_context,
    span_attributes,
    traced,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from datetime import datetime

    from opentelemetry.trace import Span

    from omnissiah.adapters.github.normalize import GitHubChange
    from omnissiah.cloud.ingress.changes import IngressChange
    from omnissiah.cloud.router.files import FilesSource
    from omnissiah.cloud.router.issues import IssuesSource
    from omnissiah.cloud.router.routing import RoutingTable
    from omnissiah.cloud.router.turns import TurnStarter, WakeScheduler
    from omnissiah.core.models import Event, Issue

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


_TRACKERS = frozenset({Provider.LINEAR, Provider.STANDUPLESS})


@dataclass(frozen=True, slots=True)
class _Lookups:
    """One invocation's caches of upstream reads.

    Attributes:
        files: Pull requests' files, or None to route pull requests by repository alone.
        issues: Tracker issues, or None when no tracker can be read.
    """

    files: ChangedFiles | None = None
    issues: LookedUpIssues | None = None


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
        issues: Where tracker issues are read, or None to park every change that needs
            one.
        parked_queue_arn: The parked queue's ARN, which tells its records apart, or an
            empty string when the router does not read it.
    """

    tables: RoutingTables
    agents: AgentSink
    parked: ParkedSink
    starter: TurnStarter
    scheduler: WakeScheduler
    wake_queue_arn: str
    clock: Callable[[], datetime]
    files: FilesSource | None = None
    issues: IssuesSource | None = None
    parked_queue_arn: str = ""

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
            lookups = _Lookups(
                files=None
                if self.files is None
                else ChangedFiles(await stack.enter_async_context(self.files.session())),
                issues=None
                if self.issues is None
                else LookedUpIssues(await stack.enter_async_context(self.issues.session())),
            )
            for record in records(event):
                if failures:
                    failures.append({"itemIdentifier": record.message_id})
                    continue
                try:
                    await self.process(record, lookups.files, lookups.issues)
                except Exception as error:  # noqa: BLE001
                    logger.warning(
                        "record %s failed: %s: %s", record.message_id, type(error).__name__, error
                    )
                    failures.append({"itemIdentifier": record.message_id})
        return {"batchItemFailures": failures}

    async def process(
        self,
        record: Record,
        files: ChangedFiles | None = None,
        issues: LookedUpIssues | None = None,
    ) -> None:
        """Process one record inside a CONSUMER span that continues the sender's trace.

        Args:
            record: The record.
            files: This invocation's cache of pull requests' files, or None to route pull
                requests by repository alone.
            issues: This invocation's cache of tracker issues, or None when no tracker
                can be read.
        """
        with traced(
            SpanName.DEQUEUE,
            kind=SpanKind.CONSUMER,
            context=extract_context(record.trace_context),
        ) as span:
            if record.source_arn == self.wake_queue_arn:
                await self._due(record, span)
            elif self.parked_queue_arn and record.source_arn == self.parked_queue_arn:
                await self._unpark(record, issues)
            else:
                await self._change(record, files, issues)

    async def _change(
        self, record: Record, files: ChangedFiles | None, issues: LookedUpIssues | None
    ) -> None:
        """Route one ingress change and wake the agents it reaches.

        Args:
            record: The record, whose body is an encoded `IngressChange`.
            files: This invocation's cache of pull requests' files, if any.
            issues: This invocation's cache of tracker issues, if any.
        """
        change = decode_change(record.body)
        with traced(SpanName.ROUTE, **change_fields(change)):
            org_id = change.origin.org_id
            table = self.tables.table(org_id)
            if table is None:
                logger.warning(
                    "change %s dropped: org %s has no routing table (%s %s)",
                    record.message_id,
                    org_id,
                    change.origin.provider.value,
                    change.kind.value,
                )
                return
            if change.reason is WakeReason.CI_PASSED:
                confirmed = await confirmed_pass(change, table, files)
                if confirmed is None:
                    logger.info(
                        "change %s dropped: its head is not all green yet", record.message_id
                    )
                    return
                change = confirmed
            issue, read = await _live_issue(change, table, issues)
            routed = route(change, table, files=await _files_of(change, table, files), issue=issue)
            if routed.parked and read:
                logger.info("change %s is on no issue its tracker has", record.message_id)
            elif routed.parked:
                self.parked.send(change)
                logger.info("change %s parked for a tracker read", record.message_id)
            await self._deliver(org_id, routed.events)

    async def _unpark(self, record: Record, issues: LookedUpIssues | None) -> None:
        """Route one parked change by its issue's scope, now read from the tracker.

        Args:
            record: The record, whose body is an encoded `IngressChange`.
            issues: This invocation's cache of tracker issues, if any.

        Raises:
            TrackerUnavailableError: If the change's tracker cannot be read yet.
        """
        try:
            change = decode_change(record.body)
        except MessageError as error:
            logger.warning("parked record %s dropped: %s", record.message_id, error)
            return
        with traced(SpanName.ROUTE, **change_fields(change)):
            org_id = change.origin.org_id
            table = self.tables.table(org_id)
            key = change.issue or change.upstream_issue_id
            if table is None or key is None or change.origin.provider not in _TRACKERS:
                logger.warning(
                    "parked change %s dropped: it has no routing table or tracker issue",
                    record.message_id,
                )
                return
            if not needs_tracker(change, table):
                await self._deliver(org_id, route(change, table).events)
                return
            if issues is None:
                msg = "the router reads no tracker"
                raise TrackerUnavailableError(msg)
            issue = await issues.of(change.origin.provider, key, table.standupless_workspace_id)
            if issue is None:
                logger.warning("parked change %s dropped: no issue %s", record.message_id, key)
                return
            already = mentioned(change, table)
            routed = route(change, table, issue=issue)
            events = [e for e in routed.events if e.agent_id not in already]
            if not events:
                logger.info("parked change %s reaches no agent's scope", record.message_id)
            await self._deliver(org_id, events)

    async def _deliver(self, org_id: str, events: Iterable[Event]) -> None:
        """Send events to their agents' queues, then wake each agent.

        Args:
            org_id: The org.
            events: The events.
        """
        events = tuple(events)
        for agent_event in events:
            self.agents.send(org_id, agent_event)
        for agent_event in events:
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


def _parkable(change: IngressChange, table: RoutingTable) -> bool:
    """Report whether a change is one the parked queue can route.

    Args:
        change: The change.
        table: The org's routing table.

    Returns:
        True for a change from a tracker that needs its issue read.
    """
    return change.origin.provider in _TRACKERS and needs_tracker(change, table)


async def _live_issue(
    change: IngressChange, table: RoutingTable, issues: LookedUpIssues | None
) -> tuple[Issue | None, bool]:
    """Read the issue a live change is on, when routing it needs one and it can be read.

    Args:
        change: The change.
        table: The org's routing table.
        issues: This invocation's cache of tracker issues, if any.

    Returns:
        The issue, or None, and whether the tracker was read: an issue that is None
        after a read is one the tracker does not have. A change whose tracker cannot be
        read, or whose read fails, reports no read, so it is parked.
    """
    key = change.issue or change.upstream_issue_id
    if issues is None or key is None or not _parkable(change, table):
        return None, False
    try:
        issue = await issues.of(change.origin.provider, key, table.standupless_workspace_id)
    except (TrackerUnavailableError, IssueLookupError) as error:
        logger.info("cannot read issue %s yet: %s", key, error)
        return None, False
    return issue, True


async def confirmed_pass(
    change: IngressChange, table: RoutingTable, files: ChangedFiles | None
) -> IngressChange | None:
    """Confirm a candidate `ci_passed` against every check run on its pull request's head.

    Ingress emits the candidate for any passing check run, since one run cannot show the
    rest passed. This lists the head's check runs and runs them through
    `head_checks_change`, as the poller does, so a pass is delivered only once every check
    on the head finished green.

    Args:
        change: The candidate.
        table: The org's routing table, whose GitHub handles name the App.
        files: This invocation's GitHub session, or None when none is wired.

    Returns:
        The candidate, with the head's subject and actor, when every check on the head
        passed and not every one was the App's own; otherwise None.
    """
    if (
        files is None
        or change.repo is None
        or change.pull_request is None
        or change.head_sha is None
    ):
        return None
    try:
        repo = RepoRef.parse(change.repo)
    except ValueError:
        return None
    runs = await files.check_runs(change.repo, change.head_sha)
    if runs is None:
        return None
    head = _head_pass(repo, change.pull_request, change.head_sha, runs)
    if head is None:
        return None
    if any(is_app(head.actor, handle) for handle in table.github_handles()):
        return None
    return replace(change, subject=head.subject, actor=head.actor)


def _head_pass(
    repo: RepoRef, number: int, head_sha: str, runs: Iterable[Mapping[str, object]]
) -> GitHubChange | None:
    """Coalesce a pull request head's check runs and keep the result only if it is a pass.

    Args:
        repo: The repository.
        number: The pull request's number.
        head_sha: The head commit.
        runs: Every check run on the head.

    Returns:
        The head's change when every check on it passed; otherwise None, including when
        the check runs cannot be read.
    """
    try:
        head = head_checks_change(repo, number, head_sha, runs)
    except GitHubApiError as error:
        logger.warning("cannot read the check runs on %s: %s", head_sha, error)
        return None
    if head is None or CHANGE_REASONS[head.kind] is not WakeReason.CI_PASSED:
        return None
    return head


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
