"""The turn task's model-client gate.

When model invocation is off, every client the runtime opens refuses to connect with a
`ClaudeSDKError`, which the runtime records on the turn's result. The turn ends without
starting the CLI, so it spends no model tokens.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NoReturn

from claude_agent_sdk import ClaudeSDKError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from claude_agent_sdk import ClaudeAgentOptions, ContextUsageResponse, Message

    from omnissiah.runtime.agent_sdk import ClientFactory, SdkClient


class ModelInvocationDisabledError(ClaudeSDKError):
    """A turn tried to call a model in an environment where invocation is off."""

    def __init__(self) -> None:
        """Explain which switch keeps the model off."""
        super().__init__("model invocation is disabled; set OMNISSIAH_MODEL_INVOCATION_ENABLED")


def _refuse() -> NoReturn:
    """Refuse a model call.

    Raises:
        ModelInvocationDisabledError: Always.
    """
    raise ModelInvocationDisabledError


class DisabledClient:
    """An SDK client that never starts the CLI."""

    async def connect(self) -> None:
        """Refuse to start the CLI."""
        _refuse()

    async def query(self, prompt: str) -> None:
        """Refuse to send a message.

        Args:
            prompt: The message text, unused.
        """
        del prompt
        _refuse()

    def receive_response(self) -> AsyncIterator[Message]:
        """Refuse to read a response.

        Returns:
            Never.
        """
        _refuse()

    async def get_context_usage(self) -> ContextUsageResponse:
        """Refuse to report context usage.

        Returns:
            Never.
        """
        _refuse()

    async def disconnect(self) -> None:
        """Do nothing: no CLI was started."""


def disabled_client(options: ClaudeAgentOptions) -> SdkClient:
    """Create a client that refuses every model call.

    Args:
        options: The options a real client would get, unused.

    Returns:
        The client.
    """
    del options
    return DisabledClient()


def gate_client_factory(factory: ClientFactory, *, enabled: bool) -> ClientFactory:
    """Open real clients only when model invocation is enabled.

    Args:
        factory: Creates the clients to use when invocation is enabled.
        enabled: Whether this environment may call a model.

    Returns:
        The factory, or one whose clients refuse every model call.
    """
    return factory if enabled else disabled_client
