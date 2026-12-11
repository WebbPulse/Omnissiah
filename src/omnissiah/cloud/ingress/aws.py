"""The ingress's AWS stores: the replay table, the change queue and the signing secrets.

Each talks to a boto3-shaped client through a Protocol that names only the calls it
makes, so tests use in-memory fakes and the package needs no AWS SDK of its own.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol, cast

from opentelemetry.trace import SpanKind

from omnissiah.cloud.ingress.changes import encode_change
from omnissiah.cloud.telemetry import change_fields, trace_attributes
from omnissiah.observability import SpanName, traced

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from omnissiah.cloud.ingress.changes import IngressChange
    from omnissiah.cloud.ingress.signatures import Provider
    from omnissiah.cloud.telemetry import MessageAttributeValue
    from omnissiah.observability import Redactor

REPLAY_TTL: Final = timedelta(hours=25)
SECRET_TTL: Final = timedelta(minutes=5)

_CONDITION_FAILED: Final = "ConditionalCheckFailedException"
_PARAMETER_NOT_FOUND: Final = "ParameterNotFound"
_GROUP_ID: Final = re.compile(r"[A-Za-z0-9!-/:-@\[-`{-~]{1,128}")


class StoreError(Exception):
    """An AWS call the ingress depends on failed.

    The message names the call and the error's type, never its text or a secret.
    """


def error_code(error: Exception) -> str:
    """Read the AWS error code off a botocore `ClientError`, without importing botocore.

    Args:
        error: The raised error.

    Returns:
        The code, or an empty string for an error that carries none.
    """
    response: object = getattr(error, "response", None)
    if not isinstance(response, dict):
        return ""
    details = cast("dict[str, object]", response).get("Error")
    if not isinstance(details, dict):
        return ""
    code = cast("dict[str, object]", details).get("Code")
    return code if isinstance(code, str) else ""


class DynamoDbClient(Protocol):
    """The slice of a boto3 DynamoDB client the replay guard uses."""

    def put_item(
        self,
        *,
        TableName: str,  # noqa: N803
        Item: Mapping[str, Mapping[str, str]],  # noqa: N803
        ConditionExpression: str,  # noqa: N803
    ) -> Mapping[str, object]:
        """Write an item if the condition holds.

        Args:
            TableName: The table.
            Item: The item, in DynamoDB's typed attribute form.
            ConditionExpression: The condition the write requires.

        Returns:
            The response.
        """
        ...

    def delete_item(
        self,
        *,
        TableName: str,  # noqa: N803
        Key: Mapping[str, Mapping[str, str]],  # noqa: N803
    ) -> Mapping[str, object]:
        """Delete an item.

        Args:
            TableName: The table.
            Key: The item's key, in DynamoDB's typed attribute form.

        Returns:
            The response.
        """
        ...


@dataclass(frozen=True, slots=True)
class DynamoReplayGuard:
    """Records each accepted signature once, so a replayed request is refused.

    The item expires through the table's TTL on `expires_at` after `ttl`, which must
    outlast every freshness window the handler applies.

    Attributes:
        client: A DynamoDB client.
        table: The replay table's name.
        ttl: How long a claim is kept.
    """

    client: DynamoDbClient
    table: str
    ttl: timedelta = REPLAY_TTL

    def claim(self, org_id: str, provider: Provider, signature: str, now: datetime) -> bool:
        """Claim a signature for an org and provider.

        Args:
            org_id: The org.
            provider: The provider.
            signature: The verified signature, as hex.
            now: The current time.

        Returns:
            True when this is the first claim, False when the signature was seen before.

        Raises:
            StoreError: If the write fails for any other reason.
        """
        try:
            self.client.put_item(
                TableName=self.table,
                Item={
                    "pk": {"S": replay_key(org_id, provider, signature)},
                    "expires_at": {"N": str(int((now + self.ttl).timestamp()))},
                },
                ConditionExpression="attribute_not_exists(pk)",
            )
        except Exception as error:  # noqa: BLE001
            if error_code(error) == _CONDITION_FAILED:
                return False
            msg = f"claiming a replay record failed with {type(error).__name__}"
            raise StoreError(msg) from None
        return True

    def release(self, org_id: str, provider: Provider, signature: str) -> None:
        """Drop a claim, so the sender's retry of an unqueued delivery is accepted.

        Args:
            org_id: The org.
            provider: The provider.
            signature: The claimed signature.

        Raises:
            StoreError: If the delete fails.
        """
        try:
            self.client.delete_item(
                TableName=self.table,
                Key={"pk": {"S": replay_key(org_id, provider, signature)}},
            )
        except Exception as error:  # noqa: BLE001
            msg = f"releasing a replay record failed with {type(error).__name__}"
            raise StoreError(msg) from None


def replay_key(org_id: str, provider: Provider, signature: str) -> str:
    """Name a replay record.

    Args:
        org_id: The org.
        provider: The provider.
        signature: The signature, as hex.

    Returns:
        `<org_id>#<provider>#<signature>`.
    """
    return f"{org_id}#{provider.value}#{signature}"


class SqsClient(Protocol):
    """The slice of a boto3 SQS client the queue uses."""

    def send_message(
        self,
        *,
        QueueUrl: str,  # noqa: N803
        MessageBody: str,  # noqa: N803
        MessageGroupId: str,  # noqa: N803
        MessageDeduplicationId: str,  # noqa: N803
        MessageAttributes: Mapping[str, MessageAttributeValue],  # noqa: N803
    ) -> Mapping[str, object]:
        """Send a message to a FIFO queue.

        Args:
            QueueUrl: The queue.
            MessageBody: The body.
            MessageGroupId: The ordering group.
            MessageDeduplicationId: The deduplication ID.
            MessageAttributes: The message attributes, which carry the trace context.

        Returns:
            The response.
        """
        ...


@dataclass(frozen=True, slots=True)
class ChangeQueue:
    """Sends ingress changes to the FIFO queue the router reads.

    Attributes:
        client: An SQS client.
        queue_url: The FIFO queue's URL.
    """

    client: SqsClient
    queue_url: str

    def send(self, change: IngressChange) -> None:
        """Send one change inside a PRODUCER span whose context the message carries.

        Args:
            change: The change.

        Raises:
            StoreError: If the send fails.
        """
        with traced(SpanName.ENQUEUE, kind=SpanKind.PRODUCER, **change_fields(change)):
            try:
                self.client.send_message(
                    QueueUrl=self.queue_url,
                    MessageBody=encode_change(change),
                    MessageGroupId=group_id(change),
                    MessageDeduplicationId=deduplication_id(change),
                    MessageAttributes=trace_attributes(),
                )
            except Exception as error:  # noqa: BLE001
                msg = f"queueing a change failed with {type(error).__name__}"
                raise StoreError(msg) from None


def group_id(change: IngressChange) -> str:
    """Pick a change's FIFO group, which orders changes from one org's upstream stream.

    Args:
        change: The change.

    Returns:
        `<org_id>#<source>`, or its SHA-256 when that is too long or holds a character
        SQS does not allow in a group ID.
    """
    group = f"{change.origin.org_id}#{change.source}"
    if _GROUP_ID.fullmatch(group):
        return group
    return hashlib.sha256(group.encode()).hexdigest()


def deduplication_id(change: IngressChange) -> str:
    """Derive a change's FIFO deduplication ID from its org and idempotency key.

    Args:
        change: The change.

    Returns:
        A SHA-256 hex digest of the org and the event ID, or for an older ingress's
        issue change, which has none, of the org, source, issue and update time.
    """
    if change.event_id is not None:
        material = ["event", change.origin.org_id, change.event_id]
    else:
        material = [
            "issue",
            change.origin.org_id,
            change.source,
            change.issue or "",
            change.upstream_issue_id or "",
            change.occurred_at.isoformat(),
        ]
    return hashlib.sha256("\x1f".join(material).encode()).hexdigest()


class SsmClient(Protocol):
    """The slice of a boto3 SSM client the secret source uses."""

    def get_parameter(self, *, Name: str, WithDecryption: bool) -> Mapping[str, object]:  # noqa: N803
        """Read a parameter.

        Args:
            Name: The parameter's name.
            WithDecryption: Whether to decrypt a SecureString.

        Returns:
            The response, holding the value under `Parameter.Value`.
        """
        ...


@dataclass(slots=True)
class SsmSecrets:
    """Reads each org's webhook signing secrets from SSM Parameter Store, with a cache.

    A secret lives at `<prefix>/<org_id>/<provider>` as a SecureString. A missing
    parameter reads as no secret, which the handler treats as unsigned. Each secret read
    is registered on `redactor`, so no log line can carry it.

    Attributes:
        client: An SSM client.
        prefix: The parameter path prefix, such as `/omnissiah/webhooks`.
        clock: The current time, for the cache.
        ttl: How long a read is cached.
        redactor: Where each secret read is registered for masking, if anywhere.
    """

    client: SsmClient
    prefix: str
    clock: Callable[[], datetime]
    ttl: timedelta = SECRET_TTL
    redactor: Redactor | None = None
    _cache: dict[tuple[str, Provider], tuple[datetime, bytes | None]] = field(
        default_factory=dict[tuple[str, "Provider"], tuple[datetime, bytes | None]]
    )

    def secret(self, org_id: str, provider: Provider) -> bytes | None:
        """Read an org's signing secret for a provider.

        Args:
            org_id: The org.
            provider: The provider.

        Returns:
            The secret, or None when no parameter holds one.

        Raises:
            StoreError: If the read fails for any reason but a missing parameter.
        """
        now = self.clock()
        cached = self._cache.get((org_id, provider))
        if cached is not None and now - cached[0] < self.ttl:
            return cached[1]
        name = f"{self.prefix.rstrip('/')}/{org_id}/{provider.value}"
        try:
            response = self.client.get_parameter(Name=name, WithDecryption=True)
        except Exception as error:  # noqa: BLE001
            if error_code(error) != _PARAMETER_NOT_FOUND:
                msg = f"reading parameter {name} failed with {type(error).__name__}"
                raise StoreError(msg) from None
            value = None
        else:
            value = _parameter_value(response)
            if value is not None and self.redactor is not None:
                self.redactor.add(value.decode())
        self._cache[org_id, provider] = (now, value)
        return value


def _parameter_value(response: Mapping[str, object]) -> bytes | None:
    """Pull the value out of a `GetParameter` response.

    Args:
        response: The response.

    Returns:
        The value as UTF-8 bytes, or None when the response holds no string.
    """
    parameter = response.get("Parameter")
    if not isinstance(parameter, dict):
        return None
    value = cast("dict[str, object]", parameter).get("Value")
    return value.encode() if isinstance(value, str) and value else None
