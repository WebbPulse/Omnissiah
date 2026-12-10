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
- `OMNISSIAH_MODEL_INVOCATION_ENABLED`, optional: `true` lets the router start turns.
  Unset or anything else, no turn starts and events wait on the agents' queues.
- `LOG_LEVEL` and `OMNISSIAH_TRACES_EXPORTER`, optional: see
  `omnissiah.cloud.telemetry.start_telemetry`.

Logging and tracing start once per execution environment. The App's private key,
every installation token it mints, and every tracker credential and token are registered
with the telemetry's redactor.

No turn runtime is deployed yet, so no turn starts: events wait on the agents' queues.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from functools import cache
from typing import TYPE_CHECKING, Final

import boto3

from omnissiah.cloud.ingress.aws import ChangeQueue
from omnissiah.cloud.model_invocation import gate_turns
from omnissiah.cloud.router.aws import AgentQueues, S3RoutingTables
from omnissiah.cloud.router.files import GitHubFilesSource, ParameterStorePrivateKey
from omnissiah.cloud.router.handler import RouterHandler
from omnissiah.cloud.router.issues import TrackerIssuesSource
from omnissiah.cloud.router.turns import UndeployedRuntime
from omnissiah.cloud.router.wakes import SqsWakeScheduler
from omnissiah.cloud.telemetry import Telemetry, start_telemetry

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.adapters.aws.parameter_store import ParameterStoreClient
    from omnissiah.cloud.ingress.aws import SqsClient as FifoClient
    from omnissiah.cloud.router.aws import S3Client, SqsClient
    from omnissiah.cloud.router.handler import BatchResponse
    from omnissiah.cloud.router.wakes import DelayQueueClient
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


def build(  # noqa: PLR0913
    environ: Mapping[str, str],
    *,
    s3: S3Client,
    sqs: SqsClient,
    parked_sqs: FifoClient,
    wake_sqs: DelayQueueClient,
    files: GitHubFilesSource | None = None,
    issues: TrackerIssuesSource | None = None,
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

    Returns:
        The handler.

    Raises:
        KeyError: If a required variable is unset.
    """
    return RouterHandler(
        tables=S3RoutingTables(client=s3, bucket=environ["ROUTING_BUCKET"], clock=now),
        agents=AgentQueues(
            client=sqs,
            prefix=environ["AGENT_QUEUE_PREFIX"],
            dead_letter_arn=environ["AGENT_DEAD_LETTER_ARN"],
        ),
        parked=ChangeQueue(client=parked_sqs, queue_url=environ["PARKED_QUEUE_URL"]),
        starter=gate_turns(UndeployedRuntime(), environ),
        scheduler=SqsWakeScheduler(client=wake_sqs, queue_url=environ["WAKE_QUEUE_URL"], clock=now),
        wake_queue_arn=environ["WAKE_QUEUE_ARN"],
        clock=now,
        files=files,
        issues=issues,
        parked_queue_arn=environ.get("PARKED_QUEUE_ARN", ""),
    )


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
    return build(
        os.environ,
        s3=boto3.client("s3"),
        sqs=sqs,
        parked_sqs=sqs,
        wake_sqs=sqs,
        files=github_files(os.environ, ssm=ssm, redactor=redactor),
        issues=tracker_issues(os.environ, ssm=ssm, redactor=redactor),
    )


def handler(event: Mapping[str, object], context: object) -> BatchResponse:
    """Handle an SQS batch.

    Args:
        event: The Lambda SQS event.
        context: The Lambda context, unused.

    Returns:
        The records SQS should deliver again.
    """
    del context
    telemetry = _telemetry()
    try:
        return _handler().handle(event)
    finally:
        telemetry.flush()
