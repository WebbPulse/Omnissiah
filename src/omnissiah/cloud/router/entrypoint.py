"""The router Lambda's entry point, `omnissiah.cloud.router.entrypoint.handler`.

The function reads its wiring from the environment:

- `ROUTING_BUCKET`: the config bucket that holds `orgs/<org_id>/routing.json`.
- `AGENT_QUEUE_PREFIX`: the name prefix of the agents' own queues.
- `AGENT_DEAD_LETTER_ARN`: the dead-letter queue every agent queue redrives to.
- `PARKED_QUEUE_URL`: the FIFO queue changes wait on until they can be routed.
- `PARKED_QUEUE_ARN`, optional: the parked queue's ARN, whose records the router drains.
- `WAKE_QUEUE_URL` and `WAKE_QUEUE_ARN`: the standard queue that delivers due wakes.
- `GITHUB_APP_ID` and `GITHUB_APP_PRIVATE_KEY_PARAMETER`, optional together: the GitHub
  App the router reads pull requests' files as, and the SSM SecureString parameter
  holding its private key. Without them, pull requests route by repository alone.
- `STANDUPLESS_PARAMETER` and `LINEAR_PARAMETER`, optional: the SSM SecureString
  parameters holding
  each tracker's credential, through which issue changes and tracker comments are routed
  by scope. Without either, those changes are parked.
- `STANDUPLESS_API_URL`, optional: the Standupless API's base URL.
- `TURN_ORG_IDS`, optional: the orgs, comma separated, whose wakes start turn tasks. Each
  needs `LOCK_TABLE` and `REGISTRY_TABLE` for its leases, shaping state and kill switch,
  and `TURN_CLUSTER`, `TURN_TASK_FAMILY`, `TURN_CONTAINER`, `TURN_ROLE_PREFIX`,
  `TURN_SUBNETS` and `TURN_SECURITY_GROUP` for where its tasks run. Events for any other
  org wait on the agents' queues, starting no turn.
- `REGISTRY_SYNC_ORG_IDS`, optional: the orgs, comma separated, whose SME registries the
  scheduled `{"omnissiah": "registry-sync"}` event syncs from each org's manifest in the
  config bucket and its tracker. Needs `REGISTRY_TABLE`.
- `OMNISSIAH_MODEL_INVOCATION_ENABLED`, optional: `true` lets the router start turns.
  Unset or anything else, no turn starts and events wait on the agents' queues.
- `LOG_LEVEL` and `OMNISSIAH_TRACES_EXPORTER`, optional: see
  `omnissiah.cloud.telemetry.start_telemetry`.

Logging and tracing start once per execution environment. The App's private key,
every installation token it mints, and every tracker credential and token are registered
with the telemetry's redactor.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from functools import cache
from typing import TYPE_CHECKING, Final

import boto3

from omnissiah.cloud.ingress.aws import ChangeQueue
from omnissiah.cloud.model_invocation import gate_turns
from omnissiah.cloud.registry_store import DynamoRegistry
from omnissiah.cloud.router.aws import AgentQueues, S3RoutingTables
from omnissiah.cloud.router.files import GitHubFilesSource, ParameterStorePrivateKey
from omnissiah.cloud.router.gates import (
    DynamoTrafficStore,
    OrgTurnGates,
    UnmeteredBudget,
    parse_org_ids,
)
from omnissiah.cloud.router.handler import RouterHandler
from omnissiah.cloud.router.issues import TrackerIssuesSource
from omnissiah.cloud.router.registry_sync import (
    RegistrySyncer,
    is_registry_sync,
    org_manifest,
    tracker_opener,
)
from omnissiah.cloud.router.turns import TurnGate, UndeployedRuntime
from omnissiah.cloud.router.wakes import SqsWakeScheduler
from omnissiah.cloud.telemetry import Telemetry, start_telemetry
from omnissiah.cloud.turn_task.launcher import FargateLauncher, TurnTaskTarget
from omnissiah.cloud.turn_task.leases import DynamoLeases

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.adapters.aws.parameter_store import ParameterStoreClient
    from omnissiah.cloud.ingress.aws import SqsClient as FifoClient
    from omnissiah.cloud.lock_queue import LockTableClient
    from omnissiah.cloud.router.aws import S3Client, SqsClient
    from omnissiah.cloud.router.handler import BatchResponse
    from omnissiah.cloud.router.registry_sync import SyncReport
    from omnissiah.cloud.router.turns import TurnStarter, WakeScheduler
    from omnissiah.cloud.router.wakes import DelayQueueClient
    from omnissiah.cloud.turn_task.launcher import EcsClient
    from omnissiah.observability.redaction import Redactor

SERVICE_NAME: Final = "omnissiah-router"


def now() -> datetime:
    """Read the clock.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


def github_files(
    environ: Mapping[str, str], *, ssm: ParameterStoreClient, redactor: Redactor
) -> GitHubFilesSource | None:
    """Wire the GitHub App that reads pull requests' files, if the environment names it.

    Args:
        environ: The process environment.
        ssm: An SSM client.
        redactor: Where the App's key and tokens are registered for masking.

    Returns:
        The source, or None when the App's ID or key parameter is unset or empty.
    """
    app_id = environ.get("GITHUB_APP_ID", "")
    parameter = environ.get("GITHUB_APP_PRIVATE_KEY_PARAMETER", "")
    if not app_id or not parameter:
        return None
    return GitHubFilesSource(
        app_id=app_id,
        private_key=ParameterStorePrivateKey(client=ssm, name=parameter),
        redactor=redactor,
    )


def tracker_issues(
    environ: Mapping[str, str], *, ssm: ParameterStoreClient, redactor: Redactor
) -> TrackerIssuesSource | None:
    """Wire the trackers that issues are read from, if the environment names any.

    Args:
        environ: The process environment.
        ssm: An SSM client.
        redactor: Where every tracker credential and token is registered for masking.

    Returns:
        The source, or None when neither tracker's parameter is set.
    """
    standupless = environ.get("STANDUPLESS_PARAMETER", "")
    linear = environ.get("LINEAR_PARAMETER", "")
    if not standupless and not linear:
        return None
    source = TrackerIssuesSource(
        ssm=ssm, redactor=redactor, standupless_secret=standupless, linear_secret=linear
    )
    api_url = environ.get("STANDUPLESS_API_URL", "")
    if api_url:
        source.standupless_api_url = api_url
    return source


def turn_starter(
    environ: Mapping[str, str],
    *,
    ecs: EcsClient,
    dynamodb: LockTableClient,
    scheduler: WakeScheduler,
) -> TurnStarter:
    """Wire the turn gates for the orgs the environment lets run turns.

    Args:
        environ: The process environment.
        ecs: An ECS client that launches turn tasks.
        dynamodb: A DynamoDB client for the locks and registry tables.
        scheduler: What delivers held wakes when they are due.

    Returns:
        One gate per org in `TURN_ORG_IDS`, or a starter that starts nothing when it
        names none.

    Raises:
        KeyError: If an org may run turns but a variable its gate needs is unset.
        ValueError: If `TURN_SUBNETS` lists no subnet.
    """
    orgs = parse_org_ids(environ.get("TURN_ORG_IDS", ""))
    if not orgs:
        return UndeployedRuntime()
    lock_table = environ["LOCK_TABLE"]
    registry_table = environ["REGISTRY_TABLE"]
    launcher = FargateLauncher(ecs, TurnTaskTarget.from_environ(environ))
    budget = UnmeteredBudget()

    def gate(org_id: str) -> TurnGate:
        """Build one org's gate.

        Args:
            org_id: The org.

        Returns:
            The gate.
        """
        registry = DynamoRegistry(dynamodb, registry_table, org_id=org_id)
        return TurnGate(
            kill_switch=registry,
            smes=registry,
            leases=DynamoLeases(client=dynamodb, table=lock_table, org_id=org_id, clock=now),
            budget=budget,
            traffic=DynamoTrafficStore(dynamodb, lock_table, org_id, now),
            launcher=launcher,
            scheduler=scheduler,
            clock=now,
        )

    return OrgTurnGates.of(orgs, gate)


def build(  # noqa: PLR0913
    environ: Mapping[str, str],
    *,
    s3: S3Client,
    sqs: SqsClient,
    parked_sqs: FifoClient,
    wake_sqs: DelayQueueClient,
    files: GitHubFilesSource | None = None,
    issues: TrackerIssuesSource | None = None,
    starter: TurnStarter | None = None,
) -> RouterHandler:
    """Wire the handler from the environment.

    Args:
        environ: The process environment.
        s3: An S3 client.
        sqs: An SQS client for the agents' queues.
        parked_sqs: An SQS client for the parked queue.
        wake_sqs: An SQS client for the wake queue.
        files: Where pull requests' files are read, or None to route them by repository.
        issues: Where tracker issues are read, or None to park every change needing one.
        starter: What starts turns, or None to start none.

    Returns:
        The handler.

    Raises:
        KeyError: If a required variable is unset.
    """
    scheduler = SqsWakeScheduler(client=wake_sqs, queue_url=environ["WAKE_QUEUE_URL"], clock=now)
    return RouterHandler(
        tables=S3RoutingTables(client=s3, bucket=environ["ROUTING_BUCKET"], clock=now),
        agents=AgentQueues(
            client=sqs,
            prefix=environ["AGENT_QUEUE_PREFIX"],
            dead_letter_arn=environ["AGENT_DEAD_LETTER_ARN"],
        ),
        parked=ChangeQueue(client=parked_sqs, queue_url=environ["PARKED_QUEUE_URL"]),
        starter=gate_turns(UndeployedRuntime() if starter is None else starter, environ),
        scheduler=scheduler,
        wake_queue_arn=environ["WAKE_QUEUE_ARN"],
        clock=now,
        files=files,
        issues=issues,
        parked_queue_arn=environ.get("PARKED_QUEUE_ARN", ""),
    )


def registry_syncer(
    environ: Mapping[str, str],
    *,
    s3: S3Client,
    dynamodb: LockTableClient,
    issues: TrackerIssuesSource | None,
) -> tuple[RegistrySyncer, frozenset[str]]:
    """Wire the scheduled registry sync and the orgs it syncs.

    Args:
        environ: The process environment.
        s3: An S3 client for the config bucket.
        dynamodb: A DynamoDB client for the registry table.
        issues: The router's tracker credentials, or None when it holds none.

    Returns:
        The syncer, and the orgs in `REGISTRY_SYNC_ORG_IDS`, none when it is unset.

    Raises:
        KeyError: If `ROUTING_BUCKET`, or `REGISTRY_TABLE` while an org is named, is unset.
    """
    bucket = environ["ROUTING_BUCKET"]
    orgs = parse_org_ids(environ.get("REGISTRY_SYNC_ORG_IDS", ""))
    registry_table = environ["REGISTRY_TABLE"] if orgs else ""
    syncer = RegistrySyncer(
        tables=S3RoutingTables(client=s3, bucket=bucket, clock=now),
        manifests=lambda org_id: org_manifest(s3, bucket, org_id),
        registries=lambda org_id: DynamoRegistry(dynamodb, registry_table, org_id=org_id),
        trackers=tracker_opener(issues),
    )
    return syncer, orgs


@cache
def _telemetry() -> Telemetry:
    """Start logging and tracing once per Lambda environment.

    Returns:
        The redactor and tracer provider.
    """
    return start_telemetry(SERVICE_NAME, os.environ)


@cache
def _handler() -> RouterHandler:
    """Build the handler once per Lambda environment.

    Returns:
        The handler.
    """
    sqs = boto3.client("sqs")
    ssm = boto3.client("ssm")
    redactor = _telemetry().redactor
    starter = turn_starter(
        os.environ,
        ecs=boto3.client("ecs"),
        dynamodb=boto3.client("dynamodb"),
        scheduler=SqsWakeScheduler(client=sqs, queue_url=os.environ["WAKE_QUEUE_URL"], clock=now),
    )
    return build(
        os.environ,
        s3=boto3.client("s3"),
        sqs=sqs,
        parked_sqs=sqs,
        wake_sqs=sqs,
        files=github_files(os.environ, ssm=ssm, redactor=redactor),
        issues=tracker_issues(os.environ, ssm=ssm, redactor=redactor),
        starter=starter,
    )


@cache
def _registry_syncer() -> tuple[RegistrySyncer, frozenset[str]]:
    """Build the registry sync once per Lambda environment.

    Returns:
        The syncer and the orgs it syncs.
    """
    return registry_syncer(
        os.environ,
        s3=boto3.client("s3"),
        dynamodb=boto3.client("dynamodb"),
        issues=tracker_issues(os.environ, ssm=boto3.client("ssm"), redactor=_telemetry().redactor),
    )


def handler(event: Mapping[str, object], context: object) -> BatchResponse | SyncReport:
    """Handle an SQS batch, or the scheduled registry sync.

    Args:
        event: The Lambda SQS event, or `{"omnissiah": "registry-sync"}`.
        context: The Lambda context, unused.

    Returns:
        The records SQS should deliver again, or how many changes each org's sync applied.
    """
    del context
    telemetry = _telemetry()
    try:
        if is_registry_sync(event):
            syncer, orgs = _registry_syncer()
            return asyncio.run(syncer.sync(orgs))
        return _handler().handle(event)
    finally:
        telemetry.flush()
