"""Reading tool arguments and rendering tool results as text for the model."""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from enum import StrEnum

type Arguments = Mapping[str, object]

_DURATION = re.compile(r"(?:(?P<days>\d+)d)?(?:(?P<hours>\d+)h)?(?:(?P<minutes>\d+)m)?")


def text(arguments: Arguments, name: str) -> str:
    """Read a required, non-empty string argument.

    Args:
        arguments: The tool's arguments.
        name: The argument's name.

    Returns:
        The value.

    Raises:
        ValueError: If the argument is missing, not a string or empty.
    """
    value = arguments.get(name)
    if not isinstance(value, str) or not value:
        msg = f"{name} must be a non-empty string"
        raise ValueError(msg)
    return value


def optional_text(arguments: Arguments, name: str) -> str | None:
    """Read an optional string argument.

    Args:
        arguments: The tool's arguments.
        name: The argument's name.

    Returns:
        The value, or None if it is absent or empty.

    Raises:
        TypeError: If the argument is present but not a string.
    """
    value = arguments.get(name)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        msg = f"{name} must be a string"
        raise TypeError(msg)
    return value


def integer(arguments: Arguments, name: str) -> int:
    """Read a required positive integer argument.

    Args:
        arguments: The tool's arguments.
        name: The argument's name.

    Returns:
        The value.

    Raises:
        ValueError: If the argument is missing, not an integer or not positive.
    """
    value = arguments.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        msg = f"{name} must be a positive integer"
        raise ValueError(msg)
    return value


def integers(arguments: Arguments, name: str) -> tuple[int, ...]:
    """Read a required, non-empty list of positive integers.

    Args:
        arguments: The tool's arguments.
        name: The argument's name.

    Returns:
        Each value once, in the order first given.

    Raises:
        ValueError: If the argument is not a non-empty list of positive integers.
    """
    value = arguments.get(name)
    if not isinstance(value, list) or not value:
        msg = f"{name} must be a non-empty list of positive integers"
        raise ValueError(msg)
    items: dict[int, None] = {}
    for item in value:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            msg = f"{name} must be a non-empty list of positive integers"
            raise ValueError(msg)
        items[item] = None
    return tuple(items)


def flag(arguments: Arguments, name: str, *, default: bool) -> bool:
    """Read an optional boolean argument.

    Args:
        arguments: The tool's arguments.
        name: The argument's name.
        default: The value when the argument is absent.

    Returns:
        The value.

    Raises:
        TypeError: If the argument is present but not a boolean.
    """
    value = arguments.get(name, default)
    if not isinstance(value, bool):
        msg = f"{name} must be true or false"
        raise TypeError(msg)
    return value


def strings(arguments: Arguments, name: str) -> tuple[str, ...]:
    """Read a required, non-empty list of non-empty strings.

    Args:
        arguments: The tool's arguments.
        name: The argument's name.

    Returns:
        The values, in order.

    Raises:
        ValueError: If the argument is not a non-empty list of non-empty strings.
    """
    value = arguments.get(name)
    if not isinstance(value, list) or not value:
        msg = f"{name} must be a non-empty list of strings"
        raise ValueError(msg)
    items: list[str] = []
    for item in value:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(item, str) or not item:
            msg = f"{name} must be a non-empty list of strings"
            raise ValueError(msg)
        items.append(item)
    return tuple(items)


def choice[E: StrEnum](arguments: Arguments, name: str, kind: type[E]) -> E:
    """Read a required argument that must be one of an enumeration's values.

    Args:
        arguments: The tool's arguments.
        name: The argument's name.
        kind: The enumeration.

    Returns:
        The member.

    Raises:
        ValueError: If the argument is not one of the values.
    """
    value = text(arguments, name)
    try:
        return kind(value)
    except ValueError:
        allowed = ", ".join(member.value for member in kind)
        msg = f"{name} must be one of: {allowed}"
        raise ValueError(msg) from None


def parse_duration(value: str) -> timedelta:
    """Parse a duration such as `30m`, `2h`, `1d` or `1h30m`.

    Args:
        value: Days, hours and minutes, each optional but in that order, with no spaces.

    Returns:
        The duration.

    Raises:
        ValueError: If the text is not such a duration.
    """
    match = _DURATION.fullmatch(value.strip().lower())
    if match is None or not any(match.groupdict().values()):
        msg = f"{value!r} is not a duration such as 30m, 2h, 1d or 1h30m"
        raise ValueError(msg)
    parts = {unit: int(amount) for unit, amount in match.groupdict().items() if amount}
    return timedelta(**parts)


def _plain(value: object) -> object:
    """Convert domain models into JSON-ready values.

    Args:
        value: A dataclass, mapping, sequence or scalar.

    Returns:
        Dataclasses as dictionaries and tuples as lists, recursively.
    """
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        mapping = cast("Mapping[object, object]", value)
        return {str(k): _plain(v) for k, v in mapping.items()}
    if isinstance(value, Sequence) and not isinstance(value, str):
        return [_plain(item) for item in cast("Sequence[object]", value)]
    return value


def render(value: object) -> str:
    """Render a tool result as JSON text for the model.

    Args:
        value: Domain models, or sequences and mappings of them.

    Returns:
        Compact JSON. Datetimes and other non-JSON scalars become strings.
    """
    return json.dumps(_plain(value), default=str, ensure_ascii=False)
