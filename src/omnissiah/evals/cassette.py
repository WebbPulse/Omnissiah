"""Cassettes: one recorded SME turn, stored as JSON so it can be replayed without a model.

A cassette keeps what the scorer and the replay need, not the raw SDK stream: the
assistant's top-level text and tool calls in order, and how the turn ended. Its
`Fingerprint` hashes what the model was shown, the model, the system prompt, the wake
prompt and the tool surface, so a replay can say which of them changed since the
recording.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Final, cast

from omnissiah.tools import tool_name

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from claude_agent_sdk import SdkMcpTool

CASSETTE_VERSION: Final = 1
SERVER_PREFIX: Final = tool_name("")


class CassetteError(Exception):
    """A cassette is missing, malformed, or cannot be built from what was recorded."""


@dataclass(frozen=True, slots=True)
class TextStep:
    """Text the assistant wrote during the turn.

    Attributes:
        text: The text.
    """

    text: str


@dataclass(frozen=True, slots=True)
class ToolCall:
    """A tool the assistant called during the turn.

    Attributes:
        name: The tool's name as the SDK reports it, such as
            `mcp__omnissiah__open_pull_request` or `Read`.
        arguments: The arguments, as JSON-ready data.
    """

    name: str
    arguments: Mapping[str, object]

    @property
    def server_tool(self) -> str | None:
        """The tool's short name on the Omnissiah server, or None for any other tool."""
        if self.name.startswith(SERVER_PREFIX):
            return self.name.removeprefix(SERVER_PREFIX)
        return None


type Step = TextStep | ToolCall


@dataclass(frozen=True, slots=True)
class TurnEnd:
    """How a turn ended, from the SDK's result message.

    Attributes:
        subtype: The result's subtype, such as `success`.
        is_error: Whether the turn ended in an error.
        num_turns: The agentic turns the SDK ran.
        result: The model's final text, if any.
        cost_usd: What the turn cost, if the SDK reported it.
    """

    subtype: str
    is_error: bool
    num_turns: int
    result: str | None = None
    cost_usd: float | None = None


@dataclass(frozen=True, slots=True)
class Fingerprint:
    """What the model was shown on a turn, as the model's name and SHA-256 digests.

    Attributes:
        model: The model the turn ran on.
        system_prompt: The digest of the system prompt.
        prompt: The digest of the wake prompt.
        tools: The digest of the Omnissiah tool surface: names, descriptions and schemas.
    """

    model: str
    system_prompt: str
    prompt: str
    tools: str

    def drift(self, current: Fingerprint) -> tuple[str, ...]:
        """Name what differs from another fingerprint.

        Args:
            current: The fingerprint of what the model would be shown now.

        Returns:
            The names of the differing fields, in declaration order.
        """
        return tuple(
            field.name
            for field in fields(self)
            if getattr(self, field.name) != getattr(current, field.name)
        )


def _digest(text: str) -> str:
    """Hash text.

    Args:
        text: The text.

    Returns:
        The SHA-256 hex digest of its UTF-8 bytes.
    """
    return hashlib.sha256(text.encode()).hexdigest()


def _canonical(value: object) -> str:
    """Render a value as canonical JSON, so equal values hash equally.

    Args:
        value: The value; anything JSON cannot hold is rendered with `str`.

    Returns:
        Sorted, compact JSON.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def fingerprint(
    model: str,
    system_prompt: object,
    prompt: str,
    tools: Sequence[SdkMcpTool[dict[str, object]]],
) -> Fingerprint:
    """Fingerprint what a turn shows the model.

    Args:
        model: The model.
        system_prompt: The system prompt as the SDK options hold it: text, a preset, or
            None.
        prompt: The wake prompt.
        tools: The Omnissiah tool surface.

    Returns:
        The fingerprint. The tool digest ignores the order the tools are listed in.
    """
    surface = sorted(
        (
            {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
            for tool in tools
        ),
        key=lambda entry: str(entry["name"]),
    )
    system = system_prompt if isinstance(system_prompt, str) else _canonical(system_prompt)
    return Fingerprint(
        model=model,
        system_prompt=_digest(system),
        prompt=_digest(prompt),
        tools=_digest(_canonical(surface)),
    )


@dataclass(frozen=True, slots=True)
class Cassette:
    """One recorded turn of an SME on a golden ticket.

    Attributes:
        case_id: The golden ticket's id.
        fingerprint: What the model was shown, including the model.
        steps: The assistant's top-level text and tool calls, in order.
        end: How the turn ended.
    """

    case_id: str
    fingerprint: Fingerprint
    steps: tuple[Step, ...]
    end: TurnEnd

    @property
    def model(self) -> str:
        """The model the turn was recorded on."""
        return self.fingerprint.model

    @property
    def calls(self) -> tuple[ToolCall, ...]:
        """The tool calls, in order."""
        return tuple(step for step in self.steps if isinstance(step, ToolCall))

    def to_json(self) -> str:
        """Serialize the cassette.

        Returns:
            Indented JSON with sorted keys and a trailing newline, so diffs stay small.
        """
        steps = [
            {"text": step.text}
            if isinstance(step, TextStep)
            else {"tool": step.name, "arguments": dict(step.arguments)}
            for step in self.steps
        ]
        document = {
            "version": CASSETTE_VERSION,
            "case_id": self.case_id,
            "fingerprint": {
                field.name: getattr(self.fingerprint, field.name) for field in fields(Fingerprint)
            },
            "steps": steps,
            "end": {field.name: getattr(self.end, field.name) for field in fields(TurnEnd)},
        }
        return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"

    @classmethod
    def from_json(cls, text: str) -> Cassette:
        """Parse a cassette.

        Args:
            text: The JSON `to_json` wrote.

        Returns:
            The cassette.

        Raises:
            CassetteError: If the JSON is malformed, of another version, or misses a field.
        """
        try:
            document = _mapping(json.loads(text), "cassette")
            version = document.get("version")
            if version != CASSETTE_VERSION:
                msg = f"cassette version {version!r} is not {CASSETTE_VERSION}"
                raise CassetteError(msg)
            prints = _mapping(document["fingerprint"], "fingerprint")
            end = _mapping(document["end"], "end")
            return cls(
                case_id=_string(document["case_id"], "case_id"),
                fingerprint=Fingerprint(
                    model=_string(prints["model"], "model"),
                    system_prompt=_string(prints["system_prompt"], "system_prompt"),
                    prompt=_string(prints["prompt"], "prompt"),
                    tools=_string(prints["tools"], "tools"),
                ),
                steps=tuple(_step(item) for item in _list(document["steps"], "steps")),
                end=TurnEnd(
                    subtype=_string(end["subtype"], "subtype"),
                    is_error=_boolean(end["is_error"], "is_error"),
                    num_turns=_integer(end["num_turns"], "num_turns"),
                    result=None if end.get("result") is None else _string(end["result"], "result"),
                    cost_usd=_cost(end.get("cost_usd")),
                ),
            )
        except json.JSONDecodeError as error:
            msg = f"cassette is not JSON: {error}"
            raise CassetteError(msg) from error
        except KeyError as error:
            msg = f"cassette is missing {error}"
            raise CassetteError(msg) from error


def _mapping(value: object, where: str) -> dict[str, object]:
    """Narrow a JSON value to an object.

    Args:
        value: The value.
        where: What it is, for the error.

    Returns:
        The object.

    Raises:
        CassetteError: If it is not an object.
    """
    if not isinstance(value, dict):
        msg = f"{where} must be an object"
        raise CassetteError(msg)
    return cast("dict[str, object]", value)


def _list(value: object, where: str) -> list[object]:
    """Narrow a JSON value to an array.

    Args:
        value: The value.
        where: What it is, for the error.

    Returns:
        The array.

    Raises:
        CassetteError: If it is not an array.
    """
    if not isinstance(value, list):
        msg = f"{where} must be an array"
        raise CassetteError(msg)
    return cast("list[object]", value)


def _string(value: object, where: str) -> str:
    """Narrow a JSON value to a string.

    Args:
        value: The value.
        where: What it is, for the error.

    Returns:
        The string.

    Raises:
        CassetteError: If it is not a string.
    """
    if not isinstance(value, str):
        msg = f"{where} must be a string"
        raise CassetteError(msg)
    return value


def _boolean(value: object, where: str) -> bool:
    """Narrow a JSON value to a boolean.

    Args:
        value: The value.
        where: What it is, for the error.

    Returns:
        The boolean.

    Raises:
        CassetteError: If it is not a boolean.
    """
    if not isinstance(value, bool):
        msg = f"{where} must be a boolean"
        raise CassetteError(msg)
    return value


def _integer(value: object, where: str) -> int:
    """Narrow a JSON value to an integer.

    Args:
        value: The value.
        where: What it is, for the error.

    Returns:
        The integer.

    Raises:
        CassetteError: If it is not an integer.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"{where} must be an integer"
        raise CassetteError(msg)
    return value


def _cost(value: object) -> float | None:
    """Narrow a JSON value to an optional cost.

    Args:
        value: The value.

    Returns:
        The cost in US dollars, or None.

    Raises:
        CassetteError: If it is neither a number nor null.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        msg = "cost_usd must be a number or null"
        raise CassetteError(msg)
    return float(value)


def _step(value: object) -> Step:
    """Parse one step.

    Args:
        value: The step's JSON.

    Returns:
        A text step for `{"text": ...}`, a tool call for `{"tool": ..., "arguments": ...}`.

    Raises:
        CassetteError: If it is neither.
    """
    step = _mapping(value, "step")
    if "text" in step:
        return TextStep(_string(step["text"], "text"))
    if "tool" in step:
        arguments = _mapping(step.get("arguments", {}), "arguments")
        return ToolCall(_string(step["tool"], "tool"), arguments)
    msg = "step must hold text or tool"
    raise CassetteError(msg)


def cassette_path(directory: Path, case_id: str, model: str) -> Path:
    """Name the file a case's cassette for a model lives in.

    Args:
        directory: The cassette directory.
        case_id: The golden ticket's id.
        model: The model.

    Returns:
        `<directory>/<case_id>.<model>.json`.
    """
    return directory / f"{case_id}.{model}.json"


def load_cassette(path: Path) -> Cassette:
    """Read a cassette file.

    Args:
        path: The file.

    Returns:
        The cassette.

    Raises:
        CassetteError: If the file is missing or malformed.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as error:
        msg = f"no cassette at {path}"
        raise CassetteError(msg) from error
    return Cassette.from_json(text)


def save_cassette(directory: Path, cassette: Cassette) -> Path:
    """Write a cassette into a directory, replacing any earlier recording.

    Args:
        directory: The cassette directory, created if missing.
        cassette: The cassette.

    Returns:
        The file written.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = cassette_path(directory, cassette.case_id, cassette.model)
    path.write_text(cassette.to_json(), encoding="utf-8")
    return path
