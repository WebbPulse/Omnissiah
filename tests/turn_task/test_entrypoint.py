"""Tests for the turn task's wiring: settings, Bedrock models and the sandbox probe."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from omnissiah.cloud.router.aws import queue_name
from omnissiah.cloud.turn_task.entrypoint import (
    BedrockCredentials,
    TurnTaskSettings,
    bedrock_profiles,
    build,
    run,
)
from omnissiah.cloud.turn_task.task import TaskOutcome, TurnTask
from omnissiah.core.manifest import Model, TrackerScope, TrackerScopeKind, parse_manifest
from omnissiah.core.models import AgentId, AuthMode
from omnissiah.core.registry import DEFAULT_AUTONOMY, Sme, SmeStatus
from omnissiah.core.turn import TurnProfile
from tests.dynamodb_fakes import FakeDynamoDB
from tests.fakes import InMemoryRegistryStore, ManualClock
from tests.s3_fakes import FakeS3
from tests.turn_task.support import BUILDER, NOW, ORG, FakeQueue

pytestmark = [pytest.mark.anyio, pytest.mark.unit]

OPUS = "us.anthropic.claude-opus-5-5"
FABLE = "us.anthropic.claude-fable-5-2"
ENVIRON = {
    "ORG_ID": ORG,
    "AGENT_ID": BUILDER,
    "SESSIONS_BUCKET": "omnissiah-sessions",
    "LEASE_TABLE": "omnissiah-leases",
    "AGENT_QUEUE_PREFIX": "omnissiah",
    "AWS_REGION": "us-west-2",
    "BEDROCK_OPUS_MODEL": OPUS,
    "BEDROCK_FABLE_MODEL": FABLE,
}
MANIFEST = """\
version: 1
scopes:
  - id: builder
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/omnissiah
        paths: ["src/**"]
    checks: [ruff]
    autonomy: propose
    model: claude-opus-5-5
"""


@dataclass(frozen=True)
class ProbedSandbox:
    """A sandbox whose probe answers as scripted.

    Attributes:
        reason: Why it is unavailable, or None if it works.
    """

    reason: str | None

    @property
    def name(self) -> str:
        """Name the mechanism."""
        return "probe"

    async def unavailable(self) -> str | None:
        """Answer the probe.

        Returns:
            The scripted reason.
        """
        return self.reason


def settings() -> TurnTaskSettings:
    """Read the test settings.

    Returns:
        The settings.
    """
    return TurnTaskSettings.from_environ(ENVIRON)


def test_settings_map_each_registry_model_to_its_inference_profile() -> None:
    """The task's environment names the org, agent, stores and Bedrock profiles."""
    read = settings()

    assert (read.org_id, read.agent_id, read.region) == (ORG, BUILDER, "us-west-2")
    assert (read.sessions_bucket, read.lease_table, read.queue_prefix) == (
        "omnissiah-sessions",
        "omnissiah-leases",
        "omnissiah",
    )
    assert read.models == {Model.OPUS: OPUS, Model.FABLE: FABLE}
    assert read.model_invocation is False


def test_settings_turn_model_invocation_on_only_when_asked() -> None:
    """The task calls a model only when its environment turns invocation on."""
    read = TurnTaskSettings.from_environ({**ENVIRON, "OMNISSIAH_MODEL_INVOCATION_ENABLED": "true"})
    assert read.model_invocation is True


def test_settings_need_every_variable() -> None:
    """A task launched without its context refuses to start."""
    with pytest.raises(KeyError):
        TurnTaskSettings.from_environ({k: v for k, v in ENVIRON.items() if k != "AGENT_ID"})


async def test_bedrock_profiles_swap_in_the_configured_inference_profile() -> None:
    """Each SME runs its registry model on the configured Bedrock profile."""

    async def fable(agent_id: AgentId) -> TurnProfile:
        """Resolve a Fable profile.

        Args:
            agent_id: The agent.

        Returns:
            The profile.
        """
        assert agent_id == BUILDER
        return TurnProfile(model=Model.FABLE.value, system_prompt="sp")

    resolve = bedrock_profiles(fable, settings().models)

    assert await resolve(BUILDER) == TurnProfile(model=FABLE, system_prompt="sp")


async def test_bedrock_credentials_resolve_to_the_task_role() -> None:
    """Bedrock signs with the task role, so no secret is resolved."""
    credentials = BedrockCredentials()

    assert credentials.auth_mode is AuthMode.BEDROCK
    assert await credentials.resolve() is None


def built(queue: FakeQueue) -> TurnTask:
    """Wire a task over fakes.

    Args:
        queue: The agent's queue.

    Returns:
        The task.
    """
    registry = InMemoryRegistryStore()
    registry.smes[BUILDER] = Sme(
        agent_id=BUILDER,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
        name="Builder",
        status=SmeStatus.DORMANT,
        autonomy=DEFAULT_AUTONOMY,
        model=Model.OPUS,
        scope_ids=("builder",),
    )
    return build(
        settings(),
        s3=FakeS3(),
        sqs=queue,
        dynamodb=FakeDynamoDB(),
        registry=registry,
        manifest=parse_manifest(MANIFEST),
        clock=ManualClock(NOW),
        holder="task-a",
    )


async def test_build_wires_the_agents_task() -> None:
    """The wired task runs for the configured agent under the given holder."""
    task = built(FakeQueue(name=queue_name("omnissiah", ORG, BUILDER)))

    assert (task.agent_id, task.holder) == (AgentId(BUILDER), "task-a")


async def test_run_reports_an_unavailable_sandbox_and_still_runs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A sandbox that cannot run checks is logged, and the turn task still runs."""
    task = built(FakeQueue(name=queue_name("omnissiah", ORG, BUILDER)))

    outcome = await run(task, ProbedSandbox("no user namespaces"), {})

    assert outcome is TaskOutcome.IDLE
    assert "check sandbox unavailable" in capsys.readouterr().err


async def test_run_is_quiet_when_the_sandbox_works(capsys: pytest.CaptureFixture[str]) -> None:
    """A working sandbox logs no warning."""
    task = built(FakeQueue(name=queue_name("omnissiah", ORG, BUILDER)))

    await run(task, ProbedSandbox(None), {})

    assert "sandbox" not in capsys.readouterr().err
