"""The unrouted change the ingress enqueues, and its strict JSON message codec.

An `IngressChange` is an `omnissiah.core.models.Event` before routing: it has no agent,
and carries what the router needs to find the agents, such as the repository, the issue or
the agent session's app user. Its `event_id` is the key the matching poller derives, so a
change seen by both a poll and a webhook wakes an agent once. Only an issue change an
older ingress queued, for an issue entering a scope, has no `event_id`; the router wakes
no one for it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Final, cast

from omnissiah.cloud.ingress.signatures import Provider
from omnissiah.core.models import Actor, ActorKind, WakeReason

if TYPE_CHECKING:
    from collections.abc import Mapping

MESSAGE_VERSION: Final = 1
MAX_BODY_CHARS: Final = 32_000

_ACTOR_FIELDS: Final = frozenset({"actor_id", "name", "kind"})
_ORIGIN_FIELDS: Final = frozenset({"org_id", "provider", "received_at", "delivery_id"})
_ENVELOPE_FIELDS: Final = frozenset({"version", "change"})


class ChangeKind(StrEnum):
    """What an ingress change is about, which decides how the router routes it."""

    PULL_REQUEST = "pull_request"
    SESSION = "session"
    PROMPT = "prompt"
    COMMENT = "comment"
    ISSUE = "issue"


class MessageError(ValueError):
    """An ingress message is not valid JSON of the expected shape and version."""


@dataclass(frozen=True, slots=True)
class Origin:
    """Where and when the ingress received a delivery.

    Attributes:
        org_id: The org whose webhook received it.
        provider: Who sent it.
        received_at: When the ingress accepted it.
        delivery_id: The provider's delivery ID, for logs only, or an empty string.
    """

    org_id: str
    provider: Provider
    received_at: datetime
    delivery_id: str = ""


@dataclass(frozen=True, slots=True)
class IngressChange:
    """One authenticated upstream change, not yet routed to agents.

    Attributes:
        origin: Where and when the ingress received the change.
        kind: What the change is about.
        reason: Why it would wake an agent. A comment is `comment` here; the router
            upgrades it to `mention` for the agent it mentions, which keeps the same key.
        source: The upstream stream, named as on `Event.source`.
        occurred_at: When the change happened upstream.
        event_id: The idempotency key, or None for an older ingress's issue change.
        subject: What the change is about, or an empty string.
        actor: Who made the change, if the payload says.
        repo: The repository's `owner/name`, for a pull request change.
        pull_request: The pull request number, for a pull request change.
        head_sha: The pull request's head commit, when the payload names it, which keys
            the router's cache of its changed files.
        issue: The issue's key, when the payload names it.
        upstream_issue_id: The tracker's own ID for the issue, when the payload has one.
        agent_session_id: The tracker agent session, for a session or prompt change.
        app_user_id: The app user that owns the agent session, which picks the agent.
        comment_id: The comment's ID, for a comment change.
        parent_id: The comment this one replies to, if any.
        body: The comment or prompt text, cut to `MAX_BODY_CHARS`.
        truncated: Whether `body` was cut, so the router reads the full text upstream.
        session_apps: App users whose agent session a comment belongs to.
    """

    origin: Origin
    kind: ChangeKind
    reason: WakeReason
    source: str
    occurred_at: datetime
    event_id: str | None = None
    subject: str = ""
    actor: Actor | None = None
    repo: str | None = None
    pull_request: int | None = None
    head_sha: str | None = None
    issue: str | None = None
    upstream_issue_id: str | None = None
    agent_session_id: str | None = None
    app_user_id: str | None = None
    comment_id: str | None = None
    parent_id: str | None = None
    body: str = ""
    truncated: bool = False
    session_apps: tuple[str, ...] = field(default_factory=tuple[str, ...])


def clip(text: str) -> tuple[str, bool]:
    """Cut a comment or prompt body to the size a message carries.

    Args:
        text: The full text.

    Returns:
        The text, at most `MAX_BODY_CHARS` characters, and whether it was cut.
    """
    return text[:MAX_BODY_CHARS], len(text) > MAX_BODY_CHARS


def encode_change(change: IngressChange) -> str:
    """Encode a change as a versioned JSON message.

    Args:
        change: The change.

    Returns:
        The message body.
    """
    body: dict[str, object] = {
        "origin": {
            "org_id": change.origin.org_id,
            "provider": change.origin.provider.value,
            "received_at": change.origin.received_at.isoformat(),
            "delivery_id": change.origin.delivery_id,
        },
        "kind": change.kind.value,
        "reason": change.reason.value,
        "source": change.source,
        "occurred_at": change.occurred_at.isoformat(),
        "event_id": change.event_id,
        "subject": change.subject,
        "actor": None
        if change.actor is None
        else {
            "actor_id": change.actor.actor_id,
            "name": change.actor.name,
            "kind": change.actor.kind.value,
        },
        "repo": change.repo,
        "pull_request": change.pull_request,
        "head_sha": change.head_sha,
        "issue": change.issue,
        "upstream_issue_id": change.upstream_issue_id,
        "agent_session_id": change.agent_session_id,
        "app_user_id": change.app_user_id,
        "comment_id": change.comment_id,
        "parent_id": change.parent_id,
        "body": change.body,
        "truncated": change.truncated,
        "session_apps": list(change.session_apps),
    }
    return json.dumps(
        {"version": MESSAGE_VERSION, "change": body}, ensure_ascii=False, separators=(",", ":")
    )


_CHANGE_FIELDS: Final = frozenset(
    {
        "origin",
        "kind",
        "reason",
        "source",
        "occurred_at",
        "event_id",
        "subject",
        "actor",
        "repo",
        "pull_request",
        "issue",
        "upstream_issue_id",
        "agent_session_id",
        "app_user_id",
        "comment_id",
        "parent_id",
        "body",
        "truncated",
        "session_apps",
    }
)
_OPTIONAL_CHANGE_FIELDS: Final = frozenset({"head_sha"})


def decode_change(data: str | bytes) -> IngressChange:
    """Decode a message that `encode_change` wrote.

    Args:
        data: The message body.

    Returns:
        The change.

    Raises:
        MessageError: If the message is not JSON, has another version, or any field is
            missing, extra or of the wrong type.
    """
    try:
        raw: object = json.loads(data)
    except (ValueError, RecursionError):
        msg = "the message is not JSON"
        raise MessageError(msg) from None
    envelope = _object(raw, "message")
    _fields(envelope, _ENVELOPE_FIELDS, "message")
    version = envelope["version"]
    if isinstance(version, bool) or version != MESSAGE_VERSION:
        msg = f"the message version is not {MESSAGE_VERSION}"
        raise MessageError(msg)
    body = _object(envelope["change"], "change")
    _fields(body, _CHANGE_FIELDS, "change", optional=_OPTIONAL_CHANGE_FIELDS)
    pull_request = body["pull_request"]
    if pull_request is not None and (
        isinstance(pull_request, bool) or not isinstance(pull_request, int)
    ):
        msg = "change.pull_request is not an integer"
        raise MessageError(msg)
    truncated = body["truncated"]
    if not isinstance(truncated, bool):
        msg = "change.truncated is not a boolean"
        raise MessageError(msg)
    return IngressChange(
        origin=_origin(body["origin"]),
        kind=_enum(ChangeKind, body, "kind"),
        reason=_enum(WakeReason, body, "reason"),
        source=_str(body, "source"),
        occurred_at=_time(body, "occurred_at"),
        event_id=_optional_str(body, "event_id"),
        subject=_str(body, "subject"),
        actor=_actor(body["actor"]),
        repo=_optional_str(body, "repo"),
        pull_request=pull_request,
        head_sha=_optional_str(body, "head_sha") if "head_sha" in body else None,
        issue=_optional_str(body, "issue"),
        upstream_issue_id=_optional_str(body, "upstream_issue_id"),
        agent_session_id=_optional_str(body, "agent_session_id"),
        app_user_id=_optional_str(body, "app_user_id"),
        comment_id=_optional_str(body, "comment_id"),
        parent_id=_optional_str(body, "parent_id"),
        body=_str(body, "body"),
        truncated=truncated,
        session_apps=_strings(body, "session_apps"),
    )


def _object(value: object, where: str) -> Mapping[str, object]:
    """Require a JSON object.

    Args:
        value: The decoded value.
        where: What the value is, for the error.

    Returns:
        The object.

    Raises:
        MessageError: If the value is not an object.
    """
    if not isinstance(value, dict):
        msg = f"{where} is not an object"
        raise MessageError(msg)
    return cast("dict[str, object]", value)


def _fields(
    body: Mapping[str, object],
    expected: frozenset[str],
    where: str,
    *,
    optional: frozenset[str] = frozenset(),
) -> None:
    """Require an object to have exactly the expected fields, and perhaps optional ones.

    Args:
        body: The object.
        expected: Its required field names.
        where: What the object is, for the error.
        optional: The field names it may also have.

    Raises:
        MessageError: If a field is missing or extra.
    """
    if not expected <= frozenset(body) <= expected | optional:
        msg = f"{where} does not have the expected fields"
        raise MessageError(msg)


def _str(body: Mapping[str, object], name: str) -> str:
    """Read a string field.

    Args:
        body: The object.
        name: The field.

    Returns:
        The value.

    Raises:
        MessageError: If the value is not a string.
    """
    value = body[name]
    if not isinstance(value, str):
        msg = f"change.{name} is not a string"
        raise MessageError(msg)
    return value


def _optional_str(body: Mapping[str, object], name: str) -> str | None:
    """Read a string field that may be null.

    Args:
        body: The object.
        name: The field.

    Returns:
        The value, or None.

    Raises:
        MessageError: If the value is neither a string nor null.
    """
    return None if body[name] is None else _str(body, name)


def _strings(body: Mapping[str, object], name: str) -> tuple[str, ...]:
    """Read a list of strings.

    Args:
        body: The object.
        name: The field.

    Returns:
        The strings.

    Raises:
        MessageError: If the value is not a list of strings.
    """
    value = body[name]
    if not isinstance(value, list):
        msg = f"change.{name} is not a list"
        raise MessageError(msg)
    items = cast("list[object]", value)
    if not all(isinstance(item, str) for item in items):
        msg = f"change.{name} holds a non-string"
        raise MessageError(msg)
    return tuple(cast("list[str]", items))


def _enum[E: (Provider, ChangeKind, WakeReason, ActorKind)](
    kind: type[E], body: Mapping[str, object], name: str
) -> E:
    """Read an enum field by value.

    Args:
        kind: The enum.
        body: The object.
        name: The field.

    Returns:
        The member.

    Raises:
        MessageError: If the value is not one of the enum's values.
    """
    raw = _str(body, name)
    try:
        return kind(raw)
    except ValueError:
        msg = f"change.{name} is not a known value"
        raise MessageError(msg) from None


def _time(body: Mapping[str, object], name: str) -> datetime:
    """Read a timezone-aware ISO 8601 field.

    Args:
        body: The object.
        name: The field.

    Returns:
        The time.

    Raises:
        MessageError: If the value is not a timezone-aware ISO 8601 time.
    """
    try:
        parsed = datetime.fromisoformat(_str(body, name))
    except ValueError:
        msg = f"change.{name} is not an ISO 8601 time"
        raise MessageError(msg) from None
    if parsed.tzinfo is None:
        msg = f"change.{name} has no timezone"
        raise MessageError(msg)
    return parsed


def _actor(value: object) -> Actor | None:
    """Read the actor field.

    Args:
        value: The decoded field.

    Returns:
        The actor, or None.

    Raises:
        MessageError: If the value is neither null nor an actor object.
    """
    if value is None:
        return None
    body = _object(value, "change.actor")
    _fields(body, _ACTOR_FIELDS, "change.actor")
    return Actor(
        actor_id=_str(body, "actor_id"),
        name=_str(body, "name"),
        kind=_enum(ActorKind, body, "kind"),
    )


def _origin(value: object) -> Origin:
    """Read the origin field.

    Args:
        value: The decoded field.

    Returns:
        The origin.

    Raises:
        MessageError: If the value is not an origin object.
    """
    body = _object(value, "change.origin")
    _fields(body, _ORIGIN_FIELDS, "change.origin")
    return Origin(
        org_id=_str(body, "org_id"),
        provider=_enum(Provider, body, "provider"),
        received_at=_time(body, "received_at"),
        delivery_id=_str(body, "delivery_id"),
    )
