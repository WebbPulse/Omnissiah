"""SDK clients that record a live turn into a cassette, or replay a cassette without a model.

Both plug into `AgentSdkRuntime` through its `client_factory`, so the turn runs through the
real runtime either way: the options, the rendered wake and the result handling are the
production ones.

`Recorder` wraps a real client, passes every message through and keeps the assistant's
top-level text and tool calls. `Replayer` stands in for the client: it yields the recorded
messages, and runs each recorded Omnissiah tool call against the current tool surface,
after checking the tool still exists and the arguments still satisfy its schema. A tool
that was renamed or removed, or a schema the recorded call no longer fits, is a surface
error. What the model would now be shown is fingerprinted and compared with the
recording, so a changed prompt or tool description shows up as drift.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from jsonschema import Draft202012Validator

from omnissiah.evals.cassette import (
    Cassette,
    CassetteError,
    Fingerprint,
    Step,
    TextStep,
    ToolCall,
    TurnEnd,
    fingerprint,
)
from omnissiah.runtime.agent_sdk import default_client

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping, Sequence

    from claude_agent_sdk import ClaudeAgentOptions, ContextUsageResponse, Message, SdkMcpTool
    from jsonschema import ValidationError

    from omnissiah.runtime.agent_sdk import ClientFactory, SdkClient

type ToolSurface = Sequence[SdkMcpTool[dict[str, object]]]


@dataclass(frozen=True, slots=True)
class Observation:
    """What an SME did in one turn, recorded live or replayed.

    Attributes:
        calls: Every tool call the assistant made, in order.
        end: How the turn ended, or None if it reached no result.
        surface_errors: Recorded calls the current tool surface no longer accepts.
        drift: What the model would now be shown differently from the recording.
    """

    calls: tuple[ToolCall, ...]
    end: TurnEnd | None
    surface_errors: tuple[str, ...] = ()
    drift: tuple[str, ...] = ()


def _model(options: ClaudeAgentOptions) -> str:
    """Read the model a turn's options name.

    Args:
        options: The options.

    Returns:
        The model, or an empty string if the options leave it to the CLI.
    """
    return options.model or ""


def _steps(message: Message) -> list[Step]:
    """Extract the top-level text and tool calls from one SDK message.

    Args:
        message: The message.

    Returns:
        The steps, empty for anything but a top-level assistant message.
    """
    if not isinstance(message, AssistantMessage) or message.parent_tool_use_id is not None:
        return []
    steps: list[Step] = []
    for block in message.content:
        if isinstance(block, TextBlock):
            steps.append(TextStep(block.text))
        elif isinstance(block, ToolUseBlock):
            steps.append(ToolCall(block.name, dict(block.input)))
    return steps


def _end(message: ResultMessage) -> TurnEnd:
    """Keep what the scorer needs of a result message.

    Args:
        message: The result.

    Returns:
        How the turn ended.
    """
    return TurnEnd(
        subtype=message.subtype,
        is_error=message.is_error,
        num_turns=message.num_turns,
        result=message.result,
        cost_usd=message.total_cost_usd,
    )


class _RecordingClient:
    """A client that passes a real client's messages through and keeps what they hold."""

    def __init__(self, inner: SdkClient, recorder: Recorder) -> None:
        """Wrap a client.

        Args:
            inner: The real client.
            recorder: Where the prompt and the steps are kept.
        """
        self._inner = inner
        self._recorder = recorder

    async def connect(self) -> None:
        """Start the real client."""
        await self._inner.connect()

    async def query(self, prompt: str) -> None:
        """Keep the prompt and send it.

        Args:
            prompt: The message text.
        """
        self._recorder.prompt = prompt
        await self._inner.query(prompt)

    async def receive_response(self) -> AsyncIterator[Message]:
        """Yield the real client's messages, keeping each one's steps and the result.

        Yields:
            Each message, unchanged.
        """
        async for message in self._inner.receive_response():
            self._recorder.steps.extend(_steps(message))
            if isinstance(message, ResultMessage):
                self._recorder.end = _end(message)
            yield message

    async def get_context_usage(self) -> ContextUsageResponse:
        """Ask the real client.

        Returns:
            Its context usage.
        """
        return await self._inner.get_context_usage()

    async def disconnect(self) -> None:
        """Stop the real client."""
        await self._inner.disconnect()


@dataclass(slots=True)
class Recorder:
    """Records one live turn. Pass `client` as the runtime's `client_factory`.

    Attributes:
        tools: The Omnissiah tool surface the turn runs with.
        inner: Creates the real client.
        options: The options of the turn, once its client is created.
        prompt: The wake prompt, once it is sent.
        steps: The assistant's top-level text and tool calls so far.
        end: How the turn ended, once it does.
    """

    tools: ToolSurface
    inner: ClientFactory = default_client
    options: ClaudeAgentOptions | None = None
    prompt: str | None = None
    steps: list[Step] = field(default_factory=list[Step])
    end: TurnEnd | None = None

    def client(self, options: ClaudeAgentOptions) -> SdkClient:
        """Create the real client, wrapped to record it.

        Args:
            options: The options the runtime built.

        Returns:
            The recording client.
        """
        self.options = options
        return _RecordingClient(self.inner(options), self)

    def observation(self) -> Observation:
        """Report what the recorded turn did.

        Returns:
            The calls and the end, with no surface errors or drift.
        """
        calls = tuple(step for step in self.steps if isinstance(step, ToolCall))
        return Observation(calls=calls, end=self.end)

    def cassette(self, case_id: str) -> Cassette:
        """Build the cassette of the recorded turn.

        Args:
            case_id: The golden ticket the turn ran on.

        Returns:
            The cassette.

        Raises:
            CassetteError: If no turn was sent, or it reached no result.
        """
        if self.options is None or self.prompt is None:
            msg = f"{case_id}: no turn was recorded"
            raise CassetteError(msg)
        if self.end is None:
            msg = f"{case_id}: the turn reached no result"
            raise CassetteError(msg)
        return Cassette(
            case_id=case_id,
            fingerprint=fingerprint(
                _model(self.options), self.options.system_prompt, self.prompt, self.tools
            ),
            steps=tuple(self.steps),
            end=self.end,
        )


def _result_text(result: Mapping[str, object]) -> str:
    """Join the text of a tool result.

    Args:
        result: The handler's result, as an MCP `CallToolResult` dict.

    Returns:
        The text parts, joined by newlines.
    """
    content = result.get("content")
    parts = cast("list[object]", content) if isinstance(content, list) else []
    texts: list[str] = []
    for part in parts:
        if isinstance(part, dict):
            text = cast("dict[str, object]", part).get("text")
            if isinstance(text, str):
                texts.append(text)
    return "\n".join(texts)


class _ReplayClient:
    """A client that yields a cassette's messages and runs its tool calls for real."""

    def __init__(self, replayer: Replayer, options: ClaudeAgentOptions) -> None:
        """Create the client.

        Args:
            replayer: The cassette, the tool surface, and where findings are kept.
            options: The options the runtime built.
        """
        self._replayer = replayer
        self._options = options
        self._prompt = ""

    async def connect(self) -> None:
        """Do nothing; there is no CLI to start."""

    async def query(self, prompt: str) -> None:
        """Keep the prompt, to fingerprint it.

        Args:
            prompt: The message text.
        """
        self._prompt = prompt

    async def receive_response(self) -> AsyncIterator[Message]:
        """Replay the cassette.

        Yields:
            An assistant message per step, a tool result after each Omnissiah tool call,
            and the result message.
        """
        replayer = self._replayer
        cassette = replayer.cassette
        model = _model(self._options)
        current = fingerprint(model, self._options.system_prompt, self._prompt, replayer.tools)
        replayer.current = current
        for index, step in enumerate(cassette.steps):
            if isinstance(step, TextStep):
                yield AssistantMessage(content=[TextBlock(step.text)], model=model)
                continue
            use_id = f"replay-{index}"
            yield AssistantMessage(
                content=[ToolUseBlock(use_id, step.name, dict(step.arguments))], model=model
            )
            if step.server_tool is not None:
                text, is_error = await replayer.run(step.server_tool, step.arguments)
                yield UserMessage(content=[ToolResultBlock(use_id, text, is_error)])
        end = cassette.end
        yield ResultMessage(
            subtype=end.subtype,
            duration_ms=0,
            duration_api_ms=0,
            is_error=end.is_error,
            num_turns=end.num_turns,
            session_id=f"replay-{cassette.case_id}",
            total_cost_usd=end.cost_usd,
            result=end.result,
        )

    async def get_context_usage(self) -> ContextUsageResponse:
        """Refuse: a replay has no CLI to report a context window.

        Raises:
            CassetteError: Always.
        """
        msg = "a replay has no context window to report"
        raise CassetteError(msg)

    async def disconnect(self) -> None:
        """Do nothing; there is no CLI to stop."""


@dataclass(slots=True)
class Replayer:
    """Replays one cassette. Pass `client` as the runtime's `client_factory`.

    Attributes:
        cassette: The recorded turn.
        tools: The current Omnissiah tool surface.
        current: The fingerprint of what the model would now be shown, once replayed.
        surface_errors: Recorded calls the current surface rejected, in order.
        results: Each Omnissiah tool call's result text and whether it was an error.
    """

    cassette: Cassette
    tools: ToolSurface
    current: Fingerprint | None = None
    surface_errors: list[str] = field(default_factory=list[str])
    results: list[tuple[str, bool]] = field(default_factory=list[tuple[str, bool]])

    def client(self, options: ClaudeAgentOptions) -> SdkClient:
        """Create a replaying client.

        Args:
            options: The options the runtime built.

        Returns:
            The client.
        """
        return _ReplayClient(self, options)

    async def run(self, name: str, arguments: Mapping[str, object]) -> tuple[str, bool]:
        """Run one recorded call against the current tool surface.

        Args:
            name: The tool's short name.
            arguments: The recorded arguments.

        Returns:
            The result's text, and whether it is an error. A tool that no longer exists,
            or arguments its schema rejects, are an error and a surface error.
        """
        matches = [tool for tool in self.tools if tool.name == name]
        if not matches:
            return self._reject(f"{name}: no such tool on the current surface")
        tool = matches[0]
        schema = tool.input_schema
        if isinstance(schema, dict):
            validator = Draft202012Validator(schema)
            errors: list[ValidationError] = list(
                validator.iter_errors(json.loads(json.dumps(dict(arguments))))  # pyright: ignore[reportUnknownMemberType]
            )
            problems = sorted(error.message for error in errors)
            if problems:
                return self._reject(f"{name}: {'; '.join(problems)}")
        result: Mapping[str, object] = await tool.handler(dict(arguments))
        outcome = (_result_text(result), result.get("is_error") is True)
        self.results.append(outcome)
        return outcome

    def _reject(self, error: str) -> tuple[str, bool]:
        """Record a surface error.

        Args:
            error: What the surface rejected.

        Returns:
            The error as the tool result the model would see.
        """
        self.surface_errors.append(error)
        outcome = (f"surface error: {error}", True)
        self.results.append(outcome)
        return outcome

    def observation(self) -> Observation:
        """Report what the replayed turn did.

        Returns:
            The recorded calls and end, the surface errors, and the drift from the
            recording; every field drifts if the turn never queried.
        """
        current = self.current or Fingerprint("", "", "", "")
        return Observation(
            calls=self.cassette.calls,
            end=self.cassette.end,
            surface_errors=tuple(self.surface_errors),
            drift=self.cassette.fingerprint.drift(current),
        )
