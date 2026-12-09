"""Typed readers for GitHub REST API JSON, which is untrusted until checked."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Mapping


class GitHubApiError(Exception):
    """GitHub answered with an error status or a payload of an unexpected shape.

    Attributes:
        status_code: The HTTP status, or None when the payload, not the status, was wrong.
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        """Describe the failure.

        Args:
            message: What went wrong. Never includes a credential.
            status_code: The HTTP status, or None when the payload was malformed.
        """
        super().__init__(message)
        self.status_code = status_code


def as_object(value: object, what: str) -> Mapping[str, object]:
    """Narrow a JSON value to an object.

    Args:
        value: The decoded JSON value.
        what: A name for the value, used in the error message.

    Returns:
        The value as a mapping of string keys.

    Raises:
        GitHubApiError: If the value is not a JSON object.
    """
    if not isinstance(value, dict):
        msg = f"expected {what} to be a JSON object"
        raise GitHubApiError(msg)
    return cast("dict[str, object]", value)


def as_list(value: object, what: str) -> list[object]:
    """Narrow a JSON value to an array.

    Args:
        value: The decoded JSON value.
        what: A name for the value, used in the error message.

    Returns:
        The value as a list.

    Raises:
        GitHubApiError: If the value is not a JSON array.
    """
    if not isinstance(value, list):
        msg = f"expected {what} to be a JSON array"
        raise GitHubApiError(msg)
    return cast("list[object]", value)


def get_object(payload: Mapping[str, object], key: str) -> Mapping[str, object]:
    """Read a required object field.

    Args:
        payload: The object to read from.
        key: The field name.

    Returns:
        The field's value.

    Raises:
        GitHubApiError: If the field is missing or not an object.
    """
    return as_object(payload.get(key), key)


def get_optional_object(payload: Mapping[str, object], key: str) -> Mapping[str, object] | None:
    """Read an object field that may be null or missing.

    Args:
        payload: The object to read from.
        key: The field name.

    Returns:
        The field's value, or None.

    Raises:
        GitHubApiError: If the field is present but not an object.
    """
    value = payload.get(key)
    return None if value is None else as_object(value, key)


def get_str(payload: Mapping[str, object], key: str) -> str:
    """Read a required string field.

    Args:
        payload: The object to read from.
        key: The field name.

    Returns:
        The field's value.

    Raises:
        GitHubApiError: If the field is missing or not a string.
    """
    value = payload.get(key)
    if not isinstance(value, str):
        msg = f"expected {key} to be a string"
        raise GitHubApiError(msg)
    return value


def get_optional_str(payload: Mapping[str, object], key: str) -> str | None:
    """Read a string field that may be null or missing.

    Args:
        payload: The object to read from.
        key: The field name.

    Returns:
        The field's value, or None.

    Raises:
        GitHubApiError: If the field is present but not a string.
    """
    return None if payload.get(key) is None else get_str(payload, key)


def get_id(payload: Mapping[str, object], key: str) -> str:
    """Read a required string identifier, which must hold more than whitespace.

    Args:
        payload: The object to read from.
        key: The field name.

    Returns:
        The identifier.

    Raises:
        GitHubApiError: If the field is missing, not a string, or blank.
    """
    value = get_str(payload, key)
    if not value.strip():
        msg = f"expected {key} to be a non-empty identifier"
        raise GitHubApiError(msg)
    return value


def get_int(payload: Mapping[str, object], key: str) -> int:
    """Read a required integer field.

    Args:
        payload: The object to read from.
        key: The field name.

    Returns:
        The field's value.

    Raises:
        GitHubApiError: If the field is missing or not an integer.
    """
    value = payload.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        msg = f"expected {key} to be an integer"
        raise GitHubApiError(msg)
    return value


def get_bool(payload: Mapping[str, object], key: str, *, default: bool) -> bool:
    """Read a boolean field, with a default for when it is missing or null.

    Args:
        payload: The object to read from.
        key: The field name.
        default: The value when the field is missing or null.

    Returns:
        The field's value.

    Raises:
        GitHubApiError: If the field is present but not a boolean.
    """
    value = payload.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        msg = f"expected {key} to be a boolean"
        raise GitHubApiError(msg)
    return value


def get_datetime(payload: Mapping[str, object], key: str) -> datetime:
    """Read a required ISO 8601 timestamp field that carries a time zone.

    Args:
        payload: The object to read from.
        key: The field name.

    Returns:
        The field's value, time zone aware.

    Raises:
        GitHubApiError: If the field is missing, malformed, has no time zone or is out of
            range in UTC.
    """
    raw = get_str(payload, key)
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        msg = f"expected {key} to be an ISO 8601 timestamp"
        raise GitHubApiError(msg) from None
    if parsed.tzinfo is None:
        msg = f"expected {key} to carry a time zone"
        raise GitHubApiError(msg)
    try:
        parsed.astimezone(UTC)
    except OverflowError:
        msg = f"expected {key} to be a time UTC can represent"
        raise GitHubApiError(msg) from None
    return parsed
