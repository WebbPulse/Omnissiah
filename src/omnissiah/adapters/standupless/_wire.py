"""Narrowing of untrusted Standupless JSON into precisely typed values.

Every response body crosses this boundary before the adapter reads it, so a field that
is missing or of the wrong type fails loudly as `StanduplessProtocolError` rather than
surfacing later as a confusing domain error.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Literal, TypeGuard

from omnissiah.core.models import ActivityKind, PlanStepStatus, SessionLink

if TYPE_CHECKING:
    from collections.abc import Sequence

    from omnissiah.core.models import AgentActivity, PlanStep

type JsonObject = dict[str, object]


class StanduplessError(Exception):
    """Base class for errors raised by the Standupless adapter."""


class StanduplessProtocolError(StanduplessError):
    """The API answered with a body that does not match the shape the adapter expects."""


class StanduplessAPIError(StanduplessError):
    """The API refused a request with a status other than not-found.

    Attributes:
        status_code: The HTTP status the API answered with.
        error_code: The `error_code` from the API's error envelope, if it sent one.
    """

    def __init__(self, status_code: int, error_code: str | None, message: str) -> None:
        """Describe a refused request.

        Args:
            status_code: The HTTP status the API answered with.
            error_code: The `error_code` from the API's error envelope, if any.
            message: A human-readable description of the failure.
        """
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


def _is_object(value: object) -> TypeGuard[JsonObject]:
    """Report whether a decoded JSON value is an object.

    JSON object keys are always strings, so a dict decoded from JSON is a `JsonObject`.

    Args:
        value: A value decoded from JSON.

    Returns:
        True if the value is a JSON object.
    """
    return isinstance(value, dict)


def _is_array(value: object) -> TypeGuard[list[object]]:
    """Report whether a decoded JSON value is an array.

    Args:
        value: A value decoded from JSON.

    Returns:
        True if the value is a JSON array.
    """
    return isinstance(value, list)


def as_object(value: object, what: str) -> JsonObject:
    """Narrow a decoded JSON value to an object.

    Args:
        value: A value decoded from JSON.
        what: What the value should be, for the error message.

    Returns:
        The value as a JSON object.

    Raises:
        StanduplessProtocolError: If the value is not a JSON object.
    """
    if not _is_object(value):
        msg = f"expected {what} to be a JSON object"
        raise StanduplessProtocolError(msg)
    return value


def objects(body: JsonObject, field: str) -> list[JsonObject]:
    """Read a field holding an array of objects.

    Args:
        body: The object to read from.
        field: The field's name.

    Returns:
        The array's objects.

    Raises:
        StanduplessProtocolError: If the field is missing or not an array of objects.
    """
    value = body.get(field)
    if not _is_array(value):
        msg = f"expected {field!r} to be an array"
        raise StanduplessProtocolError(msg)
    return [as_object(item, f"an item of {field!r}") for item in value]


def string(body: JsonObject, field: str) -> str:
    """Read a required string field.

    Args:
        body: The object to read from.
        field: The field's name.

    Returns:
        The field's value.

    Raises:
        StanduplessProtocolError: If the field is missing or not a string.
    """
    value = body.get(field)
    if not isinstance(value, str):
        msg = f"expected {field!r} to be a string"
        raise StanduplessProtocolError(msg)
    return value


def optional_string(body: JsonObject, field: str) -> str | None:
    """Read a string field that may be missing or null.

    Args:
        body: The object to read from.
        field: The field's name.

    Returns:
        The field's value, or None when it is missing or null.

    Raises:
        StanduplessProtocolError: If the field holds something other than a string.
    """
    value = body.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        msg = f"expected {field!r} to be a string or null"
        raise StanduplessProtocolError(msg)
    return value


def identifier(body: JsonObject, field: str) -> str:
    """Read a required identifier, which must hold more than whitespace.

    Args:
        body: The object to read from.
        field: The field's name.

    Returns:
        The identifier.

    Raises:
        StanduplessProtocolError: If the field is missing, not a string, or blank.
    """
    value = string(body, field)
    if not value.strip():
        msg = f"expected {field!r} to be a non-empty identifier"
        raise StanduplessProtocolError(msg)
    return value


def optional_identifier(body: JsonObject, field: str) -> str | None:
    """Read an identifier that may be missing or null, but never blank.

    Args:
        body: The object to read from.
        field: The field's name.

    Returns:
        The identifier, or None when it is missing or null.

    Raises:
        StanduplessProtocolError: If the field holds something other than a string, or is blank.
    """
    return None if body.get(field) is None else identifier(body, field)


def strings(body: JsonObject, field: str) -> tuple[str, ...]:
    """Read a field holding an array of strings, treating a missing field as empty.

    Args:
        body: The object to read from.
        field: The field's name.

    Returns:
        The array's strings.

    Raises:
        StanduplessProtocolError: If the field is present but not an array of strings.
    """
    value = body.get(field)
    if value is None:
        return ()
    if not _is_array(value):
        msg = f"expected {field!r} to be an array"
        raise StanduplessProtocolError(msg)
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            msg = f"expected {field!r} to hold strings"
            raise StanduplessProtocolError(msg)
        result.append(item)
    return tuple(result)


def flag(body: JsonObject, field: str) -> bool:
    """Read a boolean field, treating a missing field as false.

    Args:
        body: The object to read from.
        field: The field's name.

    Returns:
        The field's value.

    Raises:
        StanduplessProtocolError: If the field is present but not a boolean.
    """
    value = body.get(field, False)
    if not isinstance(value, bool):
        msg = f"expected {field!r} to be a boolean"
        raise StanduplessProtocolError(msg)
    return value


def integer(body: JsonObject, field: str) -> int:
    """Read a required integer field.

    Args:
        body: The object to read from.
        field: The field's name.

    Returns:
        The field's value.

    Raises:
        StanduplessProtocolError: If the field is missing or not an integer.
    """
    value = body.get(field)
    if not isinstance(value, int) or isinstance(value, bool):
        msg = f"expected {field!r} to be an integer"
        raise StanduplessProtocolError(msg)
    return value


def timestamp(body: JsonObject, field: str) -> datetime:
    """Read a required ISO 8601 timestamp field.

    Args:
        body: The object to read from.
        field: The field's name.

    Returns:
        The timestamp, timezone-aware when the API sent an offset.

    Raises:
        StanduplessProtocolError: If the field is missing, not an ISO 8601 timestamp or
            out of range in UTC.
    """
    raw = string(body, field)
    try:
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is not None:
            parsed.astimezone(UTC)
    except (ValueError, OverflowError) as error:
        msg = f"expected {field!r} to be an ISO 8601 timestamp UTC can represent"
        raise StanduplessProtocolError(msg) from error
    return parsed


def error_code(body: object) -> str | None:
    """Extract the `error_code` from a Standupless error envelope.

    The API answers `{"detail": {"error_code": ..., "message": ...}}`; a bare
    `{"error_code": ...}` is accepted too.

    Args:
        body: The decoded error response, of any shape.

    Returns:
        The error code, or None when the body carries none.
    """
    if not _is_object(body):
        return None
    detail = body.get("detail")
    envelope = detail if _is_object(detail) else body
    code = envelope.get("error_code")
    return code if isinstance(code, str) else None


type SessionState = Literal["pending", "active", "awaiting_input", "error", "complete"]

SESSION_STATES: Final[frozenset[str]] = frozenset(
    {"pending", "active", "awaiting_input", "error", "complete"}
)
EPHEMERAL_KINDS: Final = frozenset({ActivityKind.THOUGHT, ActivityKind.ACTION})
PLAN_STATUSES: Final[dict[PlanStepStatus, str]] = {
    PlanStepStatus.PENDING: "pending",
    PlanStepStatus.IN_PROGRESS: "in_progress",
    PlanStepStatus.COMPLETED: "completed",
    PlanStepStatus.CANCELED: "canceled",
}
EXTERNAL_URLS_MAX: Final = 20


@dataclass(frozen=True, slots=True)
class WireSession:
    """An agent session as the Standupless API returns it.

    Attributes:
        session_id: The session's identifier.
        issue_id: The stable identifier of the issue the session hangs off.
        agent_id: The agent user the session belongs to.
        state: Where the session stands, derived by Standupless from its activities.
        external_urls: The links the session shows, in order.
    """

    session_id: str
    issue_id: str
    agent_id: str
    state: SessionState
    external_urls: tuple[SessionLink, ...]


def _session_state(body: JsonObject) -> SessionState:
    """Read a session's state.

    Args:
        body: The session object.

    Returns:
        The state.

    Raises:
        StanduplessProtocolError: If the state is missing or not one Standupless defines.
    """
    match string(body, "state"):
        case "pending":
            return "pending"
        case "active":
            return "active"
        case "awaiting_input":
            return "awaiting_input"
        case "error":
            return "error"
        case "complete":
            return "complete"
        case other:
            msg = f"expected 'state' to be one of {sorted(SESSION_STATES)}, got {other!r}"
            raise StanduplessProtocolError(msg)


def session_from_wire(body: JsonObject) -> WireSession:
    """Narrow an agent session body.

    Args:
        body: The session as the API returns it.

    Returns:
        The session.

    Raises:
        StanduplessProtocolError: If the body does not have a session's shape.
    """
    links = tuple(
        SessionLink(url=string(link, "url"), label=string(link, "label"))
        for link in objects(body, "external_urls")
    )
    return WireSession(
        session_id=identifier(body, "id"),
        issue_id=identifier(body, "issue_id"),
        agent_id=identifier(body, "agent_id"),
        state=_session_state(body),
        external_urls=links,
    )


def activity_to_wire(activity: AgentActivity) -> JsonObject:
    """Build the body that records an activity in a session.

    Only thoughts and actions may be ephemeral on Standupless, so the flag is dropped for
    other kinds. An action built without structured fields is sent with its body as the
    action and an empty parameter, since Standupless requires both.

    Args:
        activity: The activity to record.

    Returns:
        The `POST /agent-sessions/{id}/activities` body.
    """
    content: JsonObject
    if activity.kind is ActivityKind.ACTION:
        content = {
            "type": "action",
            "action": activity.action if activity.action is not None else activity.body,
            "parameter": activity.parameter or "",
        }
        if activity.result is not None:
            content["result"] = activity.result
    else:
        content = {"type": activity.kind.value, "body": activity.body}
    return {
        "content": content,
        "ephemeral": activity.ephemeral and activity.kind in EPHEMERAL_KINDS,
    }


def plan_to_wire(plan: Sequence[PlanStep]) -> list[JsonObject]:
    """Encode a session plan.

    Args:
        plan: The steps, in order.

    Returns:
        The plan as `PATCH /agent-sessions/{id}` takes it.
    """
    return [{"content": step.content, "status": PLAN_STATUSES[step.status]} for step in plan]


def links_to_wire(current: Sequence[SessionLink], added: Sequence[SessionLink]) -> list[JsonObject]:
    """Merge added links into a session's links, as a whole replacement list.

    Standupless replaces a session's links whole, so links already shown are kept. A link
    to a URL already shown replaces it in place, and only the newest links are kept when
    the merged list is longer than Standupless allows.

    Args:
        current: The links the session shows now.
        added: The links to add.

    Returns:
        The merged links as `PATCH /agent-sessions/{id}` takes them.
    """
    merged: dict[str, SessionLink] = {link.url: link for link in current}
    for link in added:
        merged[link.url] = link
    kept = list(merged.values())[-EXTERNAL_URLS_MAX:]
    return [{"label": link.label, "url": link.url} for link in kept]
