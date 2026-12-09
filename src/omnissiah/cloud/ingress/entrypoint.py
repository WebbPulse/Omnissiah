"""The webhook ingress Lambda's entry point, `omnissiah.cloud.ingress.entrypoint.handler`.

The function reads its wiring from the environment:

- `WEBHOOK_SECRET_PREFIX`: the SSM path the signing secrets live under.
- `REPLAY_TABLE`: the DynamoDB replay table.
- `INGRESS_QUEUE_URL`: the FIFO queue the router reads.

The deploy workflow bundles the locked boto3 into the package, so the function never
depends on the SDK version the Lambda runtime happens to ship.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from functools import cache
from typing import TYPE_CHECKING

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

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.cloud.ingress.handler import Response


def build(
    environ: Mapping[str, str],
    *,
    ssm: SsmClient,
    dynamodb: DynamoDbClient,
    sqs: SqsClient,
) -> IngressHandler:
    """Wire the handler from the environment.

    Args:
        environ: The process environment.
        ssm: A Parameter Store client.
        dynamodb: A DynamoDB client.
        sqs: An SQS client.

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
        secrets=SsmSecrets(client=ssm, prefix=environ["WEBHOOK_SECRET_PREFIX"], clock=now),
        replay=DynamoReplayGuard(client=dynamodb, table=environ["REPLAY_TABLE"]),
        sink=ChangeQueue(client=sqs, queue_url=environ["INGRESS_QUEUE_URL"]),
        clock=now,
    )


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
    return _handler().handle(event)
