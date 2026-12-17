"""Signing helpers, webhook payloads and in-memory AWS clients for the ingress tests."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from omnissiah.cloud.ingress.signatures import Provider
from tests.adapters.test_normalizer_fuzz import (
    GITHUB_PULL,
    HUMAN_USER,
    LINEAR_COMMENT,
    LINEAR_ISSUE,
    LINEAR_PROMPT,
    LINEAR_SESSION,
    STANDUPLESS_COMMENT,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.cloud.telemetry import MessageAttributeValue
    from tests.adapters.test_normalizer_fuzz import Json

ORG: Final = "acme"
SECRET: Final = b"s" * 32
NOW: Final = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
NOW_MS: Final = int(NOW.timestamp() * 1000)
REPOSITORY: Final[dict[str, Json]] = {"full_name": "WebbPulse/omnissiah"}
HUMAN_LINEAR: Final[dict[str, Json]] = {"id": "user-1", "name": "Ada"}


CONDITION_FAILED: Final = "ConditionalCheckFailedException"
UNAVAILABLE: Final = "ServiceUnavailable"
NOT_FOUND: Final = "ParameterNotFound"


class AwsError(Exception):
    """A stand-in for botocore's `ClientError`, carrying an AWS error code."""

    def __init__(self, code: str) -> None:
        """Carry the code where botocore puts it.

        Args:
            code: The AWS error code.
        """
        super().__init__(code)
        self.response: dict[str, object] = {"Error": {"Code": code, "Message": "boom"}}


def digest(secret: bytes, message: bytes) -> str:
    """Compute a hex HMAC-SHA256.

    Args:
        secret: The key.
        message: The signed bytes.

    Returns:
        The hex digest.
    """
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def encode(payload: Mapping[str, object]) -> bytes:
    """Serialize a payload as a provider would.

    Args:
        payload: The body.

    Returns:
        The JSON bytes.
    """
    return json.dumps(payload).encode()


def signed_headers(
    provider: Provider,
    body: bytes,
    *,
    secret: bytes = SECRET,
    at: datetime = NOW,
    event: str = "",
) -> dict[str, str]:
    """Sign a body the way a provider does.

    Args:
        provider: The provider.
        body: The raw body.
        secret: The signing secret.
        at: The signing time, for a provider that signs one.
        event: GitHub's event name.

    Returns:
        The headers, names lowercased.
    """
    match provider:
        case Provider.GITHUB:
            return {
                "x-hub-signature-256": f"sha256={digest(secret, body)}",
                "x-github-event": event,
                "x-github-delivery": "d-1",
            }
        case Provider.LINEAR:
            return {"linear-signature": digest(secret, body), "linear-delivery": "d-1"}
        case Provider.STANDUPLESS:
            stamp = str(int(at.timestamp()))
            return {
                "x-webhook-signature": f"sha256={digest(secret, f'{stamp}.'.encode() + body)}",
                "x-webhook-timestamp": stamp,
                "x-webhook-delivery": "d-1",
            }


SIGNATURE_HEADERS: Final[Mapping[Provider, str]] = {
    Provider.GITHUB: "x-hub-signature-256",
    Provider.LINEAR: "linear-signature",
    Provider.STANDUPLESS: "x-webhook-signature",
}


def github_payload(event: str) -> dict[str, Json]:
    """Build a GitHub webhook body around the fuzz harness's REST seeds.

    Args:
        event: The `X-GitHub-Event`.

    Returns:
        The body.
    """
    review_seed: dict[str, Json] = {
        "id": 11,
        "user": HUMAN_USER,
        "author_association": "MEMBER",
        "state": "CHANGES_REQUESTED",
        "body": "Please fix",
        "submitted_at": "2026-01-01T00:01:00Z",
    }
    bodies: dict[str, dict[str, Json]] = {
        "pull_request_review": {
            "action": "submitted",
            "review": review_seed,
            "pull_request": GITHUB_PULL,
        },
        "pull_request_review_comment": {
            "action": "created",
            "comment": {
                "id": 900,
                "pull_request_review_id": 11,
                "user": HUMAN_USER,
                "author_association": "MEMBER",
                "body": "nit",
                "created_at": "2026-01-01T00:01:00Z",
            },
            "pull_request": GITHUB_PULL,
        },
        "issue_comment": {
            "action": "created",
            "issue": {"number": 5, "pull_request": {"url": "https://example.test/pr/5"}},
            "comment": {
                "id": 21,
                "user": HUMAN_USER,
                "author_association": "MEMBER",
                "body": "hi",
                "created_at": "2026-01-01T00:04:00Z",
            },
        },
        "check_run": {
            "action": "completed",
            "check_run": {
                "id": 31,
                "name": "ci",
                "status": "completed",
                "conclusion": "failure",
                "completed_at": "2026-01-01T00:03:00Z",
                "head_sha": "a" * 40,
                "app": {"id": 1, "slug": "github-actions"},
                "pull_requests": [{"number": 5}, {"number": 6}],
            },
        },
        "pull_request": {"action": "synchronize", "pull_request": GITHUB_PULL},
        "pull_request_closed": {
            "action": "closed",
            "pull_request": {
                **GITHUB_PULL,
                "state": "closed",
                "merged_at": "2026-01-01T01:00:00Z",
                "closed_at": "2026-01-01T01:00:00Z",
                "merged_by": HUMAN_USER,
            },
        },
    }
    return {**bodies[event], "repository": REPOSITORY}


def linear_payload(kind: str) -> dict[str, Json]:
    """Build a Linear webhook body from the fuzz harness's node seeds.

    Args:
        kind: `session`, `prompt`, `comment` or `issue`.

    Returns:
        The body, stamped with `NOW` as its `webhookTimestamp`.
    """
    session: dict[str, Json] = {key: LINEAR_SESSION[key] for key in ("id", "createdAt")}
    session |= {"issue": LINEAR_ISSUE, "comment": {"id": "comment-0"}, "creator": HUMAN_LINEAR}
    bodies: dict[str, dict[str, Json]] = {
        "session": {
            "type": "AgentSessionEvent",
            "action": "created",
            "appUserId": "app-1",
            "agentSession": session,
        },
        "prompt": {
            "type": "AgentSessionEvent",
            "action": "prompted",
            "appUserId": "app-1",
            "agentSession": session,
            "agentActivity": {
                "id": LINEAR_PROMPT["id"],
                "createdAt": LINEAR_PROMPT["createdAt"],
                "content": {"type": "prompt", "body": "Please look"},
                "signal": None,
                "user": HUMAN_LINEAR,
            },
        },
        "comment": {
            "type": "Comment",
            "action": "create",
            "data": {
                "id": LINEAR_COMMENT["id"],
                "body": LINEAR_COMMENT["body"],
                "createdAt": LINEAR_COMMENT["createdAt"],
                "issueId": LINEAR_ISSUE["id"],
                "parentId": "root",
                "user": HUMAN_LINEAR,
                "issue": {
                    "id": LINEAR_ISSUE["id"],
                    "identifier": LINEAR_ISSUE["identifier"],
                    "title": LINEAR_ISSUE["title"],
                },
            },
        },
        "issue": {
            "type": "Issue",
            "action": "update",
            "data": {
                "id": LINEAR_ISSUE["id"],
                "identifier": LINEAR_ISSUE["identifier"],
                "title": LINEAR_ISSUE["title"],
                "updatedAt": LINEAR_ISSUE["updatedAt"],
            },
        },
    }
    return {**bodies[kind], "webhookTimestamp": NOW_MS}


def standupless_payload(kind: str) -> dict[str, Json]:
    """Build a Standupless webhook body.

    Args:
        kind: `comment`, `issue`, `session` or `prompt`.

    Returns:
        The body.
    """
    bodies: dict[str, dict[str, Json]] = {
        "comment": {
            "type": "Comment",
            "action": "create",
            "data": {
                "id": STANDUPLESS_COMMENT["comment_id"],
                "issueId": "issue-uuid",
                "issueIdentifier": "OMNI-1",
                "teamId": "team-1",
                "parentId": None,
                "userId": "u-ada",
                "body": STANDUPLESS_COMMENT["body"],
                "createdAt": STANDUPLESS_COMMENT["created_at"],
            },
        },
        "issue": {
            "type": "Issue",
            "action": "create",
            "data": {
                "id": "issue-uuid",
                "identifier": "OMNI-1",
                "title": "Ship it",
                "updatedAt": "2026-01-01T00:00:00Z",
                "delegateId": "app-user-1",
            },
        },
        "session": {
            "type": "AgentSessionEvent",
            "action": "created",
            "appUserId": "app-user-1",
            "actor": {"id": "u-ada", "name": "Ada", "kind": "user"},
            "agentSession": {
                "id": "session-1",
                "issueId": "issue-uuid",
                "agentId": "app-user-1",
                "issue": {"id": "issue-uuid", "identifier": "OMNI-1", "title": "Ship it"},
                "comment": None,
                "createdAt": "2026-01-01T00:00:00Z",
            },
        },
        "prompt": {
            "type": "AgentSessionEvent",
            "action": "prompted",
            "appUserId": "app-user-1",
            "actor": {"id": "u-ada", "name": "Ada", "kind": "user"},
            "agentSession": {
                "id": "session-1",
                "issueId": "issue-uuid",
                "agentId": "app-user-1",
                "issue": {"id": "issue-uuid", "identifier": "OMNI-1", "title": "Ship it"},
                "createdAt": "2026-01-01T00:00:00Z",
            },
            "agentActivity": {
                "id": "activity-1",
                "sourceCommentId": None,
                "signal": None,
                "content": {"type": "prompt", "body": "Please look"},
                "createdAt": "2026-01-01T00:01:00Z",
            },
        },
    }
    return {**bodies[kind], "webhookTimestamp": NOW_MS, "workspaceId": "ws1"}


@dataclass
class FakeDynamo:
    """An in-memory DynamoDB table keyed on `pk`, honoring `attribute_not_exists(pk)`.

    Attributes:
        items: The stored items by key.
        fail: An error every call raises instead, if set.
    """

    items: dict[str, Mapping[str, Mapping[str, str]]] = field(
        default_factory=dict[str, "Mapping[str, Mapping[str, str]]"]
    )
    fail: Exception | None = None

    def put_item(
        self,
        *,
        TableName: str,  # noqa: N803
        Item: Mapping[str, Mapping[str, str]],  # noqa: N803
        ConditionExpression: str,  # noqa: N803
    ) -> Mapping[str, object]:
        """Write an item unless its key exists.

        Args:
            TableName: The table, unused.
            Item: The item.
            ConditionExpression: The condition, which must be the key's absence.

        Returns:
            An empty response.

        Raises:
            AwsError: When the key exists.
        """
        del TableName
        if self.fail is not None:
            raise self.fail
        assert ConditionExpression == "attribute_not_exists(pk)"
        key = Item["pk"]["S"]
        if key in self.items:
            raise AwsError(CONDITION_FAILED)
        self.items[key] = Item
        return {}

    def delete_item(
        self,
        *,
        TableName: str,  # noqa: N803
        Key: Mapping[str, Mapping[str, str]],  # noqa: N803
    ) -> Mapping[str, object]:
        """Delete an item.

        Args:
            TableName: The table, unused.
            Key: The item's key.

        Returns:
            An empty response.
        """
        del TableName
        if self.fail is not None:
            raise self.fail
        self.items.pop(Key["pk"]["S"], None)
        return {}


@dataclass
class FakeSqs:
    """An in-memory FIFO queue.

    Attributes:
        sent: Each message's body, group ID and deduplication ID.
        attributes: Each message's attributes, in send order.
        fail_after: How many sends succeed before every later send fails, if set.
    """

    sent: list[tuple[str, str, str]] = field(default_factory=list[tuple[str, str, str]])
    attributes: list[Mapping[str, MessageAttributeValue]] = field(
        default_factory=list["Mapping[str, MessageAttributeValue]"]
    )
    fail_after: int | None = None

    def send_message(
        self,
        *,
        QueueUrl: str,  # noqa: N803
        MessageBody: str,  # noqa: N803
        MessageGroupId: str,  # noqa: N803
        MessageDeduplicationId: str,  # noqa: N803
        MessageAttributes: Mapping[str, MessageAttributeValue],  # noqa: N803
    ) -> Mapping[str, object]:
        """Record a message.

        Args:
            QueueUrl: The queue, unused.
            MessageBody: The body.
            MessageGroupId: The group.
            MessageDeduplicationId: The deduplication ID.
            MessageAttributes: The attributes.

        Returns:
            An empty response.

        Raises:
            AwsError: Once `fail_after` sends have succeeded.
        """
        del QueueUrl
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise AwsError(UNAVAILABLE)
        self.sent.append((MessageBody, MessageGroupId, MessageDeduplicationId))
        self.attributes.append(MessageAttributes)
        return {}


@dataclass
class FakeSsm:
    """An in-memory Parameter Store.

    Attributes:
        values: Each parameter's value by name.
        reads: How many reads were made.
        fail: An error every read raises instead, if set.
    """

    values: dict[str, str] = field(default_factory=dict[str, str])
    reads: int = 0
    fail: Exception | None = None

    def get_parameter(self, *, Name: str, WithDecryption: bool) -> Mapping[str, object]:  # noqa: N803
        """Read a parameter.

        Args:
            Name: The parameter.
            WithDecryption: Must be True.

        Returns:
            The response.

        Raises:
            AwsError: When the parameter is missing.
        """
        assert WithDecryption
        self.reads += 1
        if self.fail is not None:
            raise self.fail
        if Name not in self.values:
            raise AwsError(NOT_FOUND)
        return {"Parameter": {"Name": Name, "Value": self.values[Name]}}
