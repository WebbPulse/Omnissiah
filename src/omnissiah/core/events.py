"""Normalized events: idempotency keys and a versioned JSON envelope.

Pollers and webhook ingress both turn upstream changes into `Event`s. Two rules make the
event they produce identical whichever path saw the change:

- The `event_id` is an idempotency key from `event_key`, built only from upstream
  identifiers: the source, the kind of change, the upstream object and its revision.
  Nothing about the delivery, such as a webhook delivery ID or poll time, goes into it.
- `occurred_at` is the upstream timestamp of the change, not the time it was observed.

The key recipe for each reason, as the parts passed to `event_key`:

| Reason | Parts |
|---|---|
| `issue_entered_scope` | issue key, scope ID, the issue's `updated_at` at the transition |
| `comment`, `mention` | comment ID |
| `delegation` | agent session ID |
| `pr_review` | repository, review ID |
| `ci_failed`, `ci_passed` | repository, check run ID |
| `merge_conflict` | repository, pull request number, head SHA, base SHA |
| `pr_merged`, `pr_closed` | repository, pull request number |
| `signoff_requested` | the request's upstream ID, such as its comment or activity ID |
| `advice_requested` | the request's upstream ID, such as its comment or activity ID |
| `timed_rewake` | agent ID, the due time in ISO 8601 UTC |
| `manual` | agent ID, the request time in ISO 8601 UTC |
| `subagent_finished` | agent ID, repository, subagent name, the finish time in ISO 8601 UTC |

A comment can be seen once as a comment and once as a mention, for example by an issue
poller and by a notifications feed, so mentions share the comment key family and
`coalesce` keeps the mention. A check run concludes once and a pull request closes once
per number, so `ci_failed` and `ci_passed`, and `pr_merged` and `pr_closed`, stay separate
families: the reason is part of the key.

Every tracker poller classifies a new comment the same way, through `comment_reason`: a
comment Omnissiah wrote itself is dropped, a comment mentioning its actor is a `mention`,
and anything else is a `comment`. When the tracker identity is an app, its authorship is
enough to tell Omnissiah's comments apart. When it resolves to a human member, as a
personal key does, that person's own comments must still wake the SME, so only a comment
by that actor that ends in `OWN_COMMENT_MARKER` counts as Omnissiah's. Every tracker
adapter appends the marker, through `mark_own`, to each comment it posts. Comment text never makes a
`signoff_requested` or `advice_requested`, since anyone who can comment could write it;
the SME tools deliver those requests to the owning SME as events of their own.

Events and wakes cross process boundaries through SQLite rows and SQS messages as a JSON
envelope, `{"version": 1, "type": "event" | "wake", "body": {...}}`. Decoding is strict:
an unknown version, type or field is an `EnvelopeError`, so a change to the body shape
must bump `ENVELOPE_VERSION`.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from omnissiah.core.models import Actor, ActorKind, AgentId, Event, IssueKey, Wake, WakeReason

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from omnissiah.core.models import Comment

KEY_VERSION = 1
ENVELOPE_VERSION = 1

OWN_COMMENT_MARKER = "\u2063\u200b\u2063\u200c\u2063"

KEY_FAMILY: Mapping[WakeReason, WakeReason] = {WakeReason.MENTION: WakeReason.COMMENT}
PREFERENCE: Mapping[WakeReason, int] = {WakeReason.MENTION: 1}

_EVENT_FIELDS = frozenset(
    {
        "event_id",
        "agent_id",
        "reason",
        "occurred_at",
        "subject",
        "actor",
        "issue",
        "pull_request",
        "agent_session_id",
        "source",
    }
)
_ACTOR_FIELDS = frozenset({"actor_id", "name", "kind"})
_WAKE_FIELDS = frozenset({"agent_id", "events"})
_ENVELOPE_FIELDS = frozenset({"version", "type", "body"})


class EnvelopeError(ValueError):
    """Raised when an event or wake cannot be encoded or decoded."""


def key_family(reason: WakeReason) -> WakeReason:
    """Map a reason to the reason its idempotency keys are derived under.

    Args:
        reason: The event's reason.

    Returns:
        `WakeReason.COMMENT` for a mention, otherwise the reason itself.
    """
    return KEY_FAMILY.get(reason, reason)


def event_key(reason: WakeReason, source: str, *parts: str | int) -> str:
    """Derive an event's idempotency key from the upstream change it describes.

    Parts are compared as strings, so a webhook that reports an ID as a number and a
    poller that reports it as a string still agree.

    Args:
        reason: The event's reason. Reasons in one key family share keys.
        source: The upstream stream, named as on `Event.source`.
        *parts: The upstream identifiers of the change, in the order the module
            docstring gives for the reason.

    Returns:
        A key of the form `<family>:<sha256 hex>`, at most 100 characters, which fits an
        SQS deduplication ID.

    Raises:
        ValueError: If the source is empty or no parts are given.
    """
    if not source:
        msg = "an event key needs a source"
        raise ValueError(msg)
    if not parts:
        msg = "an event key needs at least one upstream identifier"
        raise ValueError(msg)
    family = key_family(reason)
    material = json.dumps(
        [KEY_VERSION, family.value, source, *(str(part) for part in parts)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(material.encode()).hexdigest()
    return f"{family.value}:{digest}"


def prefer(kept: Event, incoming: Event) -> Event:
    """Choose between two events with the same agent and idempotency key.

    Args:
        kept: The event seen first.
        incoming: The duplicate seen later.

    Returns:
        `incoming` if its reason is more specific than `kept`'s, such as a mention over
        a comment, otherwise `kept`.
    """
    if PREFERENCE.get(incoming.reason, 0) > PREFERENCE.get(kept.reason, 0):
        return incoming
    return kept


def encode_event(event: Event) -> str:
    """Serialize an event into a versioned JSON envelope.

    Args:
        event: The event to serialize.

    Returns:
        Compact JSON with sorted keys, so equal events encode to equal strings.

    Raises:
        EnvelopeError: If the event's time is not timezone-aware.
    """
    return _dump("event", _event_body(event))


def decode_event(data: str | bytes) -> Event:
    """Parse an event from a versioned JSON envelope.

    Args:
        data: The envelope, as `encode_event` produced it.

    Returns:
        The event.

    Raises:
        EnvelopeError: If the data is not a valid version 1 event envelope.
    """
    return _event_from(_load(data, "event"), "body")


def encode_wake(wake: Wake) -> str:
    """Serialize a wake and its events into a versioned JSON envelope.

    Args:
        wake: The wake to serialize.

    Returns:
        Compact JSON with sorted keys, so equal wakes encode to equal strings.

    Raises:
        EnvelopeError: If an event's time is not timezone-aware.
    """
    body = {"agent_id": wake.agent_id, "events": [_event_body(e) for e in wake.events]}
    return _dump("wake", body)


def decode_wake(data: str | bytes) -> Wake:
    """Parse a wake from a versioned JSON envelope.

    Args:
        data: The envelope, as `encode_wake` produced it.

    Returns:
        The wake, with its events in the encoded order.

    Raises:
        EnvelopeError: If the data is not a valid version 1 wake envelope.
    """
    body = _load(data, "wake")
    _check_fields(body, _WAKE_FIELDS, "body")
    raw_events = body["events"]
    if not isinstance(raw_events, list):
        msg = "body.events must be a list"
        raise EnvelopeError(msg)
    items = cast("list[object]", raw_events)
    events = tuple(
        _event_from(_object(item, f"body.events[{i}]"), f"body.events[{i}]")
        for i, item in enumerate(items)
    )
    return Wake(agent_id=AgentId(_str(body, "agent_id", "body")), events=events)


def _dump(kind: str, body: Mapping[str, object]) -> str:
    """Wrap a body in the envelope and serialize it.

    Args:
        kind: The envelope type.
        body: The body to wrap.

    Returns:
        The envelope as compact JSON with sorted keys.
    """
    envelope = {"version": ENVELOPE_VERSION, "type": kind, "body": body}
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _load(data: str | bytes, kind: str) -> dict[str, object]:
    """Parse an envelope and return its body after checking its version and type.

    Args:
        data: The envelope.
        kind: The envelope type expected.

    Returns:
        The body.

    Raises:
        EnvelopeError: If the data is not JSON, or the envelope is malformed, of another
            version or of another type.
    """
    try:
        parsed: object = json.loads(data)
    except (ValueError, UnicodeDecodeError) as error:
        msg = "envelope is not valid JSON"
        raise EnvelopeError(msg) from error
    envelope = _object(parsed, "envelope")
    _check_fields(envelope, _ENVELOPE_FIELDS, "envelope")
    version = envelope["version"]
    if type(version) is not int or version != ENVELOPE_VERSION:
        msg = f"unsupported envelope version {version!r}"
        raise EnvelopeError(msg)
    if envelope["type"] != kind:
        msg = f"expected a {kind} envelope, got {envelope['type']!r}"
        raise EnvelopeError(msg)
    return _object(envelope["body"], "body")


def _event_body(event: Event) -> dict[str, object]:
    """Convert an event into its JSON body.

    Args:
        event: The event to convert.

    Returns:
        The body, with the time in ISO 8601 UTC.

    Raises:
        EnvelopeError: If the event's time is not timezone-aware.
    """
    if event.occurred_at.tzinfo is None:
        msg = "occurred_at must be timezone-aware"
        raise EnvelopeError(msg)
    actor = event.actor
    return {
        "event_id": event.event_id,
        "agent_id": event.agent_id,
        "reason": event.reason.value,
        "occurred_at": event.occurred_at.astimezone(UTC).isoformat(),
        "subject": event.subject,
        "actor": None
        if actor is None
        else {"actor_id": actor.actor_id, "name": actor.name, "kind": actor.kind.value},
        "issue": event.issue,
        "pull_request": event.pull_request,
        "agent_session_id": event.agent_session_id,
        "source": event.source,
    }


def _event_from(body: Mapping[str, object], where: str) -> Event:
    """Build an event from its JSON body.

    Args:
        body: The body.
        where: The body's path in the envelope, for error messages.

    Returns:
        The event.

    Raises:
        EnvelopeError: If the body is malformed.
    """
    _check_fields(body, _EVENT_FIELDS, where)
    raw_actor = body["actor"]
    actor = None
    if raw_actor is not None:
        actor_body = _object(raw_actor, f"{where}.actor")
        _check_fields(actor_body, _ACTOR_FIELDS, f"{where}.actor")
        actor = Actor(
            actor_id=_str(actor_body, "actor_id", f"{where}.actor"),
            name=_str(actor_body, "name", f"{where}.actor"),
            kind=_enum(ActorKind, actor_body, "kind", f"{where}.actor"),
        )
    issue = _optional_str(body, "issue", where)
    return Event(
        event_id=_str(body, "event_id", where),
        agent_id=AgentId(_str(body, "agent_id", where)),
        reason=_enum(WakeReason, body, "reason", where),
        occurred_at=_time(body, "occurred_at", where),
        subject=_str(body, "subject", where),
        actor=actor,
        issue=None if issue is None else IssueKey(issue),
        pull_request=_optional_int(body, "pull_request", where),
        agent_session_id=_optional_str(body, "agent_session_id", where),
        source=_str(body, "source", where),
    )


def _object(value: object, where: str) -> dict[str, object]:
    """Check that a JSON value is an object.

    Args:
        value: The value.
        where: The value's path, for error messages.

    Returns:
        The value as a dictionary.

    Raises:
        EnvelopeError: If the value is not an object.
    """
    if not isinstance(value, dict):
        msg = f"{where} must be an object"
        raise EnvelopeError(msg)
    return cast("dict[str, object]", value)


def _check_fields(body: Mapping[str, object], expected: frozenset[str], where: str) -> None:
    """Check that an object has exactly the expected fields.

    Args:
        body: The object.
        expected: The fields it must have.
        where: The object's path, for error messages.

    Raises:
        EnvelopeError: If a field is missing or unknown.
    """
    keys = set(body)
    if missing := sorted(expected - keys):
        msg = f"{where} is missing {', '.join(missing)}"
        raise EnvelopeError(msg)
    if unknown := sorted(keys - expected):
        msg = f"{where} has unknown fields {', '.join(unknown)}"
        raise EnvelopeError(msg)


def _str(body: Mapping[str, object], name: str, where: str) -> str:
    """Read a string field.

    Args:
        body: The object.
        name: The field.
        where: The object's path, for error messages.

    Returns:
        The string.

    Raises:
        EnvelopeError: If the field is not a string.
    """
    value = body[name]
    if not isinstance(value, str):
        msg = f"{where}.{name} must be a string"
        raise EnvelopeError(msg)
    return value


def _optional_str(body: Mapping[str, object], name: str, where: str) -> str | None:
    """Read a string field that may be null.

    Args:
        body: The object.
        name: The field.
        where: The object's path, for error messages.

    Returns:
        The string, or None.

    Raises:
        EnvelopeError: If the field is neither a string nor null.
    """
    return None if body[name] is None else _str(body, name, where)


def _optional_int(body: Mapping[str, object], name: str, where: str) -> int | None:
    """Read an integer field that may be null.

    Args:
        body: The object.
        name: The field.
        where: The object's path, for error messages.

    Returns:
        The integer, or None.

    Raises:
        EnvelopeError: If the field is neither an integer nor null. Booleans are rejected.
    """
    value = body[name]
    if value is None:
        return None
    if type(value) is not int:
        msg = f"{where}.{name} must be an integer"
        raise EnvelopeError(msg)
    return value


def _enum[E: (WakeReason, ActorKind)](
    kind: type[E], body: Mapping[str, object], name: str, where: str
) -> E:
    """Read a string field that must be a member of an enum.

    Args:
        kind: The enum.
        body: The object.
        name: The field.
        where: The object's path, for error messages.

    Returns:
        The enum member.

    Raises:
        EnvelopeError: If the field is not one of the enum's values.
    """
    value = _str(body, name, where)
    try:
        return kind(value)
    except ValueError as error:
        msg = f"{where}.{name} has unknown value {value!r}"
        raise EnvelopeError(msg) from error


def _time(body: Mapping[str, object], name: str, where: str) -> datetime:
    """Read a timezone-aware ISO 8601 time field.

    Args:
        body: The object.
        name: The field.
        where: The object's path, for error messages.

    Returns:
        The time, in UTC.

    Raises:
        EnvelopeError: If the field is not an ISO 8601 time with a UTC offset.
    """
    value = _str(body, name, where)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        msg = f"{where}.{name} is not an ISO 8601 time"
        raise EnvelopeError(msg) from error
    if parsed.tzinfo is None:
        msg = f"{where}.{name} must carry a UTC offset"
        raise EnvelopeError(msg)
    return parsed.astimezone(UTC)


def mark_own(body: str) -> str:
    """Append the invisible marker that identifies a comment Omnissiah wrote.

    Args:
        body: The comment's text.

    Returns:
        The text ending in `OWN_COMMENT_MARKER`, unchanged if it already does.
    """
    if body.endswith(OWN_COMMENT_MARKER):
        return body
    return f"{body}{OWN_COMMENT_MARKER}"


def is_own_comment(comment: Comment, me: Actor) -> bool:
    """Decide whether Omnissiah wrote a comment.

    Args:
        comment: The comment.
        me: The actor Omnissiah acts as on the comment's tracker.

    Returns:
        True if `me` wrote it and is an app, or if `me` is a human member and the
        comment also ends in `OWN_COMMENT_MARKER`.
    """
    if comment.author.actor_id != me.actor_id:
        return False
    if me.kind is ActorKind.APP:
        return True
    return comment.body.rstrip().endswith(OWN_COMMENT_MARKER)


def human_identity_warning(me: Actor, tracker: str) -> str | None:
    """Explain the risk of a tracker identity that resolves to a human member.

    Args:
        me: The actor Omnissiah acts as on the tracker.
        tracker: The tracker's name, such as "standupless".

    Returns:
        The warning to show, or None when the identity is an app.
    """
    if me.kind is ActorKind.APP:
        return None
    return (
        f"the {tracker} credential acts as {me.name!r} ({me.actor_id}), a human member: "
        "Omnissiah's comments will be attributed to that person. Use an app or agent "
        "credential so its actions can be told apart."
    )


def comment_reason(comment: Comment, mentions: Collection[str], me: Actor) -> WakeReason | None:
    """Classify a new comment on an issue inside an agent's scope.

    Args:
        comment: The comment.
        mentions: The actor IDs the comment mentions.
        me: The actor Omnissiah acts as on the comment's tracker.

    Returns:
        A `mention` or a `comment`, whatever the comment's text says, or None for
        Omnissiah's own comment, as `is_own_comment` decides.
    """
    if is_own_comment(comment, me):
        return None
    if me.actor_id in mentions:
        return WakeReason.MENTION
    return WakeReason.COMMENT
