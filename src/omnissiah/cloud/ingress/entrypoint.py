"""The webhook ingress Lambda's entry point, `omnissiah.cloud.ingress.entrypoint.handler`.

The function reads its wiring from the environment:

- `WEBHOOK_SECRET_PREFIX`: the SSM path the signing secrets live under.
- `REPLAY_TABLE`: the DynamoDB replay table.
- `INGRESS_QUEUE_URL`: the FIFO queue the router reads.

It uses the boto3 the Lambda Python runtime ships, imported when the first request
arrives, so the package keeps no AWS SDK dependency.
"""

from __future__ import annotations

import importlib
import os
from datetime import UTC, datetime
from functools import cache
from typing import TYPE_CHECKING, Protocol, cast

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


class ClientFactory(Protocol):
    """`boto3.client`, narrowed to what the entry point calls."""

    def __call__(self, service_name: str) -> object:
        """Create a client.

        Args:
            service_name: The AWS service.

        Returns:
            The client.
        """
        ...


def build(environ: Mapping[str, str], client: ClientFactory) -> IngressHandler:
    """Wire the handler from the environment.

    Args:
        environ: The process environment.
        client: Creates an AWS client for a service.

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
            client=cast("SsmClient", client("ssm")),
            prefix=environ["WEBHOOK_SECRET_PREFIX"],
            clock=now,
        ),
        replay=DynamoReplayGuard(
            client=cast("DynamoDbClient", client("dynamodb")), table=environ["REPLAY_TABLE"]
        ),
        sink=ChangeQueue(
            client=cast("SqsClient", client("sqs")), queue_url=environ["INGRESS_QUEUE_URL"]
        ),
        clock=now,
    )


@cache
def _handler() -> IngressHandler:
    """Build the handler once per Lambda environment.

    Returns:
        The handler.
    """
    boto3 = importlib.import_module("boto3")
    factory = cast("ClientFactory", boto3.client)
    return build(os.environ, factory)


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
