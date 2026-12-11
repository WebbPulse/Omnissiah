"""A guard that makes every real model client fail inside the test suite.

Omnissiah's tests, CI and smoke runs spend no model tokens (OMNI-223). `block_real_models`
patches each way the code can reach a real model so that reaching it raises
`RealModelClientError` before any process starts or request is sent:

- the Claude Agent SDK's CLI transport, which both `ClaudeSDKClient` and `query` use;
- botocore client creation for the Bedrock runtime services;
- the Anthropic SDK's clients, when that package is installed.

Tests use the fakes in `tests/fakes.py` or recorded cassettes instead.
"""

from __future__ import annotations

import importlib.util
from typing import TYPE_CHECKING, Final, NoReturn

import botocore.session
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

if TYPE_CHECKING:
    import pytest

BLOCKED_AWS_SERVICES: Final = frozenset({"bedrock-runtime", "bedrock-agent-runtime"})
ANTHROPIC_CLIENTS: Final = (
    "Anthropic",
    "AsyncAnthropic",
    "AnthropicBedrock",
    "AsyncAnthropicBedrock",
)


class RealModelClientError(AssertionError):
    """A test reached a real model client, which would spend model tokens."""


def _refuse(what: str) -> NoReturn:
    """Fail the test that reached a real model client.

    Args:
        what: The client it reached.

    Raises:
        RealModelClientError: Always.
    """
    msg = f"{what} would spend model tokens; use a fake or recorded model client (OMNI-223)"
    raise RealModelClientError(msg)


def block_real_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch every real model client so that reaching one fails the test.

    Args:
        monkeypatch: The test's monkeypatch, which undoes the patches afterwards.
    """

    async def refuse_cli(self: SubprocessCLITransport) -> None:
        """Refuse to start the Claude CLI.

        Args:
            self: The transport, unused.
        """
        del self
        _refuse("The Claude Agent SDK CLI transport")

    monkeypatch.setattr(SubprocessCLITransport, "connect", refuse_cli)

    create_client = botocore.session.Session.create_client

    def guarded_create_client(
        self: botocore.session.Session, service_name: str, *args: object, **kwargs: object
    ) -> object:
        """Create a botocore client for any service but the Bedrock runtimes.

        Args:
            self: The botocore session.
            service_name: The AWS service.
            *args: The remaining positional arguments.
            **kwargs: The remaining keyword arguments.

        Returns:
            The client.
        """
        if service_name in BLOCKED_AWS_SERVICES:
            _refuse(f"A {service_name} client")
        return create_client(self, service_name, *args, **kwargs)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(botocore.session.Session, "create_client", guarded_create_client)

    if importlib.util.find_spec("anthropic") is not None:
        for name in ANTHROPIC_CLIENTS:

            def refuse_anthropic(*args: object, _name: str = name, **kwargs: object) -> None:
                """Refuse to create an Anthropic SDK client.

                Args:
                    *args: The client's arguments, unused.
                    _name: The client class.
                    **kwargs: The client's keyword arguments, unused.
                """
                del args, kwargs
                _refuse(f"anthropic.{_name}")

            monkeypatch.setattr(f"anthropic.{name}.__init__", refuse_anthropic, raising=False)
