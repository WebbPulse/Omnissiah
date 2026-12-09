"""Checked accessors that narrow Linear's untyped JSON responses to precise types."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import cast


class LinearResponseError(ValueError):
    """A Linear response did not have the shape the adapter expects."""


def as_object(value: object, what: str) -> Mapping[str, object]:
    """Narrow a JSON value to an object.

    Args:
        value: The decoded JSON value.
        what: A name for the value, for the error message.

    Returns:
        The value as a mapping.

    Raises:
        LinearResponseError: If the value is not an object.
    """
    if not isinstance(value, Mapping):
        msg = f"expected {what} to be an object"
        raise LinearResponseError(msg)
    return cast("Mapping[str, object]", value)


def as_list(value: object, what: str) -> Sequence[object]:
    """Narrow a JSON value to an array.

    Args:
        value: The decoded JSON value.
        what: A name for the value, for the error message.

    Returns:
        The value as a sequence.

    Raises:
        LinearResponseError: If the value is not an array.
    """
    if not isinstance(value, list):
        msg = f"expected {what} to be an array"
        raise LinearResponseError(msg)
    return cast("list[object]", value)


def field_object(parent: Mapping[str, object], key: str) -> Mapping[str, object]:
    """Read a required object field.

    Args:
        parent: The object to read from.
        key: The field's name.

    Returns:
        The field's value.

    Raises:
        LinearResponseError: If the field is missing or not an object.
    """
    return as_object(parent.get(key), key)


def field_optional_object(parent: Mapping[str, object], key: str) -> Mapping[str, object] | None:
    """Read a nullable object field.

    Args:
        parent: The object to read from.
        key: The field's name.

    Returns:
        The field's value, or None if it is null or missing.
    """
    value = parent.get(key)
    return None if value is None else as_object(value, key)


def field_str(parent: Mapping[str, object], key: str) -> str:
    """Read a required string field.

    Args:
        parent: The object to read from.
        key: The field's name.

    Returns:
        The field's value.

    Raises:
        LinearResponseError: If the field is missing or not a string.
    """
    value = parent.get(key)
    if not isinstance(value, str):
        msg = f"expected {key} to be a string"
        raise LinearResponseError(msg)
    return value


def field_optional_str(parent: Mapping[str, object], key: str) -> str | None:
    """Read a nullable string field.

    Args:
        parent: The object to read from.
        key: The field's name.

    Returns:
        The field's value, or None if it is null or missing.

    Raises:
        LinearResponseError: If the field is present but not a string.
    """
    value = parent.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        msg = f"expected {key} to be a string"
        raise LinearResponseError(msg)
    return value


def field_id(parent: Mapping[str, object], key: str) -> str:
    """Read a required identifier, which must hold more than whitespace.

    Args:
        parent: The object to read from.
        key: The field's name.

    Returns:
        The identifier.

    Raises:
        LinearResponseError: If the field is missing, not a string, or blank.
    """
    value = field_str(parent, key)
    if not value.strip():
        msg = f"expected {key} to be a non-empty identifier"
        raise LinearResponseError(msg)
    return value


def field_optional_id(parent: Mapping[str, object], key: str) -> str | None:
    """Read a nullable identifier, which must hold more than whitespace when present.

    Args:
        parent: The object to read from.
        key: The field's name.

    Returns:
        The identifier, or None if it is null or missing.

    Raises:
        LinearResponseError: If the field is present but not a string, or blank.
    """
    return None if parent.get(key) is None else field_id(parent, key)


def field_bool(parent: Mapping[str, object], key: str) -> bool:
    """Read a boolean field, treating null or missing as false.

    Args:
        parent: The object to read from.
        key: The field's name.

    Returns:
        The field's value.

    Raises:
        LinearResponseError: If the field is present but not a boolean.
    """
    value = parent.get(key)
    if value is None:
        return False
    if not isinstance(value, bool):
        msg = f"expected {key} to be a boolean"
        raise LinearResponseError(msg)
    return value


def field_float(parent: Mapping[str, object], key: str) -> float:
    """Read a required number field.

    Args:
        parent: The object to read from.
        key: The field's name.

    Returns:
        The field's value.

    Raises:
        LinearResponseError: If the field is missing or not a number.
    """
    value = parent.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        msg = f"expected {key} to be a number"
        raise LinearResponseError(msg)
    return float(value)


def field_datetime(parent: Mapping[str, object], key: str) -> datetime:
    """Read a required ISO 8601 timestamp field.

    Args:
        parent: The object to read from.
        key: The field's name.

    Returns:
        The field's value, timezone-aware.

    Raises:
        LinearResponseError: If the field is missing, not a timezone-aware timestamp or
            out of range in UTC.
    """
    raw = field_str(parent, key)
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as error:
        msg = f"expected {key} to be an ISO 8601 timestamp"
        raise LinearResponseError(msg) from error
    if parsed.tzinfo is None:
        msg = f"expected {key} to carry a timezone"
        raise LinearResponseError(msg)
    try:
        parsed.astimezone(UTC)
    except OverflowError as error:
        msg = f"expected {key} to be a time UTC can represent"
        raise LinearResponseError(msg) from error
    return parsed


def connection_nodes(parent: Mapping[str, object], key: str) -> list[Mapping[str, object]]:
    """Read the nodes of a connection field.

    Args:
        parent: The object holding the connection.
        key: The connection field's name.

    Returns:
        The connection's nodes.

    Raises:
        LinearResponseError: If the connection or its nodes are malformed.
    """
    connection = field_object(parent, key)
    return [as_object(node, f"{key} node") for node in as_list(connection.get("nodes"), key)]


def connection_next_cursor(parent: Mapping[str, object], key: str) -> str | None:
    """Read the cursor for a connection's next page.

    Args:
        parent: The object holding the connection.
        key: The connection field's name.

    Returns:
        The end cursor if there is a next page, else None.

    Raises:
        LinearResponseError: If the connection's page info is malformed.
    """
    page_info = field_optional_object(field_object(parent, key), "pageInfo")
    if page_info is None or not field_bool(page_info, "hasNextPage"):
        return None
    return field_optional_str(page_info, "endCursor")
