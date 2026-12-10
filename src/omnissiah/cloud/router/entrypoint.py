"""The router Lambda's entry point, `omnissiah.cloud.router.entrypoint.handler`.

The function reads its wiring from the environment:

- `ROUTING_BUCKET`: the config bucket that holds `orgs/<org_id>/routing.json`.
- `AGENT_QUEUE_PREFIX`: the name prefix of the agents' own queues.
- `AGENT_DEAD_LETTER_ARN`: the dead-letter queue every agent queue redrives to.
- `PARKED_QUEUE_URL`: the FIFO queue changes wait on until they can be routed.
- `WAKE_QUEUE_URL` and `WAKE_QUEUE_ARN`: the standard queue that delivers due wakes.
- `LOG_LEVEL` and `OMNISSIAH_TRACES_EXPORTER`, optional: see
  `omnissiah.cloud.telemetry.start_telemetry`.

Logging and tracing start once per execution environment. The router reads no secrets,
so it registers none for redaction.

No turn runtime is deployed yet, so no turn starts: events wait on the agents' queues.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from functools import cache
from typing import TYPE_CHECKING, Final

import boto3

from omnissiah.cloud.ingress.aws import ChangeQueue
from omnissiah.cloud.router.aws import AgentQueues, S3RoutingTables
from omnissiah.cloud.router.handler import RouterHandler
from omnissiah.cloud.router.turns import UndeployedRuntime
from omnissiah.cloud.router.wakes import SqsWakeScheduler
from omnissiah.cloud.telemetry import Telemetry, start_telemetry

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.cloud.ingress.aws import SqsClient as FifoClient
    from omnissiah.cloud.router.aws import S3Client, SqsClient
    from omnissiah.cloud.router.handler import BatchResponse
    from omnissiah.cloud.router.wakes import DelayQueueClient

SERVICE_NAME: Final = "omnissiah-router"


def now() -> datetime:
    """Read the clock.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


def build(
    environ: Mapping[str, str],
    *,
    s3: S3Client,
    sqs: SqsClient,
    parked_sqs: FifoClient,
    wake_sqs: DelayQueueClient,
) -> RouterHandler:
    """Wire the handler from the environment.

    Args:
        environ: The process environment.
        s3: An S3 client.
        sqs: An SQS client for the agents' queues.
        parked_sqs: An SQS client for the parked queue.
        wake_sqs: An SQS client for the wake queue.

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
        starter=UndeployedRuntime(),
        scheduler=SqsWakeScheduler(client=wake_sqs, queue_url=environ["WAKE_QUEUE_URL"], clock=now),
        wake_queue_arn=environ["WAKE_QUEUE_ARN"],
        clock=now,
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
    return build(os.environ, s3=boto3.client("s3"), sqs=sqs, parked_sqs=sqs, wake_sqs=sqs)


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
