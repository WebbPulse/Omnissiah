"""Tests that the suite cannot spend model tokens, and that cloud invocation is off by default."""

from __future__ import annotations

import boto3
import pytest
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, query

from omnissiah.cloud.model_invocation import gate_turns, model_invocation_enabled
from omnissiah.cloud.router.turns import UndeployedRuntime, WakeOutcome, WakeResult
from omnissiah.cloud.turn_task.invocation import (
    ModelInvocationDisabledError,
    disabled_client,
    gate_client_factory,
)
from omnissiah.core.models import AgentId
from omnissiah.runtime.agent_sdk import default_client
from tests.model_guard import RealModelClientError

pytestmark = [pytest.mark.anyio, pytest.mark.unit]

AGENT = AgentId("project-OMNI")


class StartingStarter:
    """A turn starter that always starts the turn."""

    async def wake(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Start the turn.

        Args:
            org_id: The org, unused.
            agent_id: The agent, unused.

        Returns:
            `STARTED`.
        """
        del org_id, agent_id
        return WakeResult(WakeOutcome.STARTED)

    async def due(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Start the turn.

        Args:
            org_id: The org, unused.
            agent_id: The agent, unused.

        Returns:
            `STARTED`.
        """
        del org_id, agent_id
        return WakeResult(WakeOutcome.STARTED)


async def test_a_real_sdk_client_fails_the_test() -> None:
    """Connecting a real Agent SDK client raises instead of starting the CLI."""
    client = ClaudeSDKClient(options=ClaudeAgentOptions())
    with pytest.raises(RealModelClientError):
        await client.connect()


async def test_the_runtime_default_client_fails_the_test() -> None:
    """The runtime's real client factory cannot reach a model from a test."""
    client = default_client(ClaudeAgentOptions())
    with pytest.raises(RealModelClientError):
        await client.connect()


async def test_a_one_shot_sdk_query_fails_the_test() -> None:
    """The SDK's one-shot `query` raises before it starts the CLI."""
    with pytest.raises(RealModelClientError):
        async for _ in query(prompt="hello"):
            pass


@pytest.mark.parametrize("service", ["bedrock-runtime", "bedrock-agent-runtime"])
def test_a_bedrock_runtime_client_fails_the_test(service: str) -> None:
    """Creating a Bedrock runtime client raises."""
    with pytest.raises(RealModelClientError):
        boto3.client(service, region_name="us-west-2")  # pyright: ignore[reportUnknownMemberType]


def test_other_aws_clients_still_work() -> None:
    """The guard blocks only the model services."""
    assert boto3.client("s3", region_name="us-west-2").meta.service_model.service_name == "s3"  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.parametrize(
    ("value", "enabled"),
    [(None, False), ("", False), ("false", False), ("1", False), ("true", True), (" TRUE ", True)],
)
def test_model_invocation_is_on_only_when_set_to_true(value: str | None, enabled: bool) -> None:  # noqa: FBT001
    """Only an explicit true turns model invocation on."""
    environ = {} if value is None else {"OMNISSIAH_MODEL_INVOCATION_ENABLED": value}
    assert model_invocation_enabled(environ) is enabled


async def test_router_starts_no_turn_while_invocation_is_off() -> None:
    """With invocation off the router leaves events on the agent's queue."""
    starter = gate_turns(StartingStarter(), {})
    assert isinstance(starter, UndeployedRuntime)
    assert (await starter.wake("org", AGENT)).outcome is WakeOutcome.NOT_DEPLOYED


async def test_router_starts_turns_once_invocation_is_on() -> None:
    """With invocation on the router uses its real turn starter."""
    starter = gate_turns(StartingStarter(), {"OMNISSIAH_MODEL_INVOCATION_ENABLED": "true"})
    assert (await starter.due("org", AGENT)).outcome is WakeOutcome.STARTED


async def test_turn_task_clients_refuse_while_invocation_is_off() -> None:
    """With invocation off the turn task's clients never connect to a model."""
    factory = gate_client_factory(default_client, enabled=False)
    client = factory(ClaudeAgentOptions())
    with pytest.raises(ModelInvocationDisabledError):
        await client.connect()
    with pytest.raises(ModelInvocationDisabledError):
        await client.query("wake")
    await client.disconnect()


def test_turn_task_uses_its_real_factory_once_invocation_is_on() -> None:
    """With invocation on the turn task keeps its configured client factory."""
    assert gate_client_factory(disabled_client, enabled=True) is disabled_client
    assert gate_client_factory(default_client, enabled=True) is default_client
