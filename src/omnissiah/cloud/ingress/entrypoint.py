"""The webhook ingress Lambda's entry point, `omnissiah.cloud.ingress.entrypoint.handler`.

The function reads its wiring from the environment:

- `WEBHOOK_SECRET_PREFIX`: the SSM path the signing secrets live under.
- `REPLAY_TABLE`: the DynamoDB replay table.
- `INGRESS_QUEUE_URL`: the FIFO queue the router reads.
- `OMNISSIAH_GITHUB_TRUSTED_LOGINS`, optional: a comma-separated list of GitHub logins
  whose comments and reviews wake an agent beside each repository's owner, members and
  collaborators. Unset, only those roles do.
- `LOG_LEVEL` and `OMNISSIAH_TRACES_EXPORTER`, optional: see
  `omnissiah.cloud.telemetry.start_telemetry`.

Logging and tracing start once per execution environment, and the signing secrets the
function reads are masked in every log line.

The deploy workflow bundles the locked boto3 into the package, so the function never
depends on the SDK version the Lambda runtime happens to ship.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from functools import cache
from typing import TYPE_CHECKING, Final

import boto3

from omnissiah.cloud.ingress.aws import (
    ChangeQueue,
    DynamoDbClient,
    DynamoReplayGuard,
    SqsClient,
    SsmClient,
    SsmSecrets,
)
from omnissiah.cloud.ingress.handler import IngressHandler
from omnissiah.cloud.telemetry import Telemetry, start_telemetry

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.cloud.ingress.handler import Response
    from omnissiah.observability import Redactor

SERVICE_NAME: Final = "omnissiah-ingress"
TRUSTED_LOGINS_VARIABLE: Final = "OMNISSIAH_GITHUB_TRUSTED_LOGINS"


def build(
    environ: Mapping[str, str],
    *,
    ssm: SsmClient,
    dynamodb: DynamoDbClient,
    sqs: SqsClient,
    redactor: Redactor | None = None,
) -> IngressHandler:
    """Wire the handler from the environment.

    Args:
        environ: The process environment.
        ssm: A Parameter Store client.
        dynamodb: A DynamoDB client.
        sqs: An SQS client.
        redactor: Where each signing secret read is registered for masking.

    Returns:
        The handler.

    Raises:
        KeyError: If a required variable is unset.
    """

    def now() -> datetime:
        """Read the clock.

        Returns:
            The current time in UTC.
        """
        return datetime.now(UTC)

    return IngressHandler(
        secrets=SsmSecrets(
            client=ssm, prefix=environ["WEBHOOK_SECRET_PREFIX"], clock=now, redactor=redactor
        ),
        replay=DynamoReplayGuard(client=dynamodb, table=environ["REPLAY_TABLE"]),
        sink=ChangeQueue(client=sqs, queue_url=environ["INGRESS_QUEUE_URL"]),
        clock=now,
        trusted_logins=trusted_logins(environ),
    )


def trusted_logins(environ: Mapping[str, str]) -> frozenset[str]:
    """Read the GitHub logins trusted beside each repository's owner, members and collaborators.

    Args:
        environ: The process environment.

    Returns:
        The non-empty logins in `OMNISSIAH_GITHUB_TRUSTED_LOGINS`, stripped, or none.
    """
    raw = environ.get(TRUSTED_LOGINS_VARIABLE, "")
    return frozenset(login for part in raw.split(",") if (login := part.strip()))


@cache
def _telemetry() -> Telemetry:
    """Start logging and tracing once per Lambda environment.

    Returns:
        The redactor and tracer provider.
    """
    return start_telemetry(SERVICE_NAME, os.environ)


@cache
def _handler() -> IngressHandler:
    """Build the handler once per Lambda environment.

    Returns:
        The handler.
    """
    return build(
        os.environ,
        ssm=boto3.client("ssm"),
        dynamodb=boto3.client("dynamodb"),
        sqs=boto3.client("sqs"),
        redactor=_telemetry().redactor,
    )


def handler(event: Mapping[str, object], context: object) -> Response:
    """Answer an API Gateway request.

    Args:
        event: The HTTP API payload 2.0 event.
        context: The Lambda context, unused.

    Returns:
        The response.
    """
    del context
    telemetry = _telemetry()
    try:
        return _handler().handle(event)
    finally:
        telemetry.flush()
