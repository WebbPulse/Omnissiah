"""Tests for the turn task's wiring: settings, Bedrock models and the sandbox probe."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.router.aws import queue_name
from omnissiah.cloud.turn_task.entrypoint import (
    BedrockCredentials,
    TurnTaskSettings,
    bedrock_profiles,
    build,
    exit_code,
    manifest_key,
    model_client_factory,
    org_manifest,
    run,
)
from omnissiah.cloud.turn_task.task import TaskOutcome, TurnTask
from omnissiah.core.manifest import (
    ManifestError,
    Model,
    TrackerScope,
    TrackerScopeKind,
    parse_manifest,
)
from omnissiah.core.models import AgentId, AuthMode
from omnissiah.core.registry import DEFAULT_AUTONOMY, Sme, SmeStatus
from omnissiah.core.turn import TurnProfile
from omnissiah.runtime.agent_sdk import default_client
from tests.dynamodb_fakes import FakeDynamoDB
from tests.fakes import InMemoryKillSwitch, InMemoryRegistryStore, ManualClock
from tests.s3_fakes import FakeS3
from tests.turn_task.support import BUILDER, NOW, ORG, FakeQueue, event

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
    "CONFIG_BUCKET": "omnissiah-config",
    "REGISTRY_TABLE": "omnissiah-registry",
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


def built(queue: FakeQueue, kill_switch: InMemoryKillSwitch | None = None) -> TurnTask:
    """Wire a task over fakes.

    Args:
        queue: The agent's queue.
        kill_switch: The kill switch, or None for a released one.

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
        kill_switch=kill_switch or InMemoryKillSwitch(),
        manifest=parse_manifest(MANIFEST),
        clock=ManualClock(NOW),
        holder="task-a",
    )


async def test_build_wires_the_agents_task() -> None:
    """The wired task runs for the configured agent under the given holder."""
    task = built(FakeQueue(name=queue_name("omnissiah", ORG, BUILDER)))

    assert (task.agent_id, task.holder) == (AgentId(BUILDER), "task-a")


async def test_the_wired_task_honors_the_kill_switch() -> None:
    """The task the entrypoint wires reads the kill switch before taking a turn."""
    queue = FakeQueue(name=queue_name("omnissiah", ORG, BUILDER))
    queue.put(event("e1"))
    kill_switch = InMemoryKillSwitch()
    await kill_switch.engage_kill_switch("stop", NOW)

    assert await built(queue, kill_switch).run() is TaskOutcome.KILLED
    assert queue.deleted == []


async def test_run_reports_an_unavailable_sandbox_and_still_runs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A sandbox that cannot run checks is logged, and the turn task still runs."""
    task = built(FakeQueue(name=queue_name("omnissiah", ORG, BUILDER)))

    outcome = await run(task, ProbedSandbox("no user namespaces"), {})

    assert outcome is TaskOutcome.IDLE
    assert "check sandbox unavailable" in capsys.readouterr().err


async def test_run_logs_the_active_sandbox_mode(capsys: pytest.CaptureFixture[str]) -> None:
    """A working sandbox is logged as the active mode, with no warning."""
    task = built(FakeQueue(name=queue_name("omnissiah", ORG, BUILDER)))

    await run(task, ProbedSandbox(None), {})

    err = capsys.readouterr().err
    assert "check sandbox active" in err
    assert "probe" in err
    assert "unavailable" not in err


def test_settings_name_the_manifest_bucket_and_registry_table() -> None:
    """The task reads its org's manifest and registry from where Terraform says."""
    assert (settings().config_bucket, settings().registry_table) == (
        "omnissiah-config",
        "omnissiah-registry",
    )


def test_the_org_manifest_is_read_from_the_config_bucket() -> None:
    """The manifest lives beside the org's routing table, under its own prefix."""
    s3 = FakeS3()
    s3.objects[manifest_key(ORG)] = (MANIFEST.encode(), NOW)

    manifest = org_manifest(s3, "omnissiah-config", ORG)

    assert manifest_key(ORG) == f"orgs/{ORG}/manifest.yaml"
    assert manifest == parse_manifest(MANIFEST, source=manifest_key(ORG))


def test_a_missing_org_manifest_is_a_store_error() -> None:
    """A task for an org with no manifest fails rather than guessing its scopes."""
    with pytest.raises(StoreError, match=manifest_key(ORG)):
        org_manifest(FakeS3(), "omnissiah-config", ORG)


def test_an_invalid_org_manifest_is_refused() -> None:
    """A manifest that does not parse fails the task."""
    s3 = FakeS3()
    s3.objects[manifest_key(ORG)] = (b"version: 99", NOW)

    with pytest.raises(ManifestError):
        org_manifest(s3, "omnissiah-config", ORG)


def test_the_model_client_factory_is_the_agent_sdks() -> None:
    """Every turn's model client comes from the one factory `main` passes to `build`."""
    assert model_client_factory() is default_client


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        (TaskOutcome.ANSWERED, 0),
        (TaskOutcome.BUSY, 0),
        (TaskOutcome.IDLE, 0),
        (TaskOutcome.KILLED, 0),
        (TaskOutcome.UNAVAILABLE, 0),
        (TaskOutcome.FAILED, 1),
    ],
)
def test_only_a_failed_task_exits_nonzero(outcome: TaskOutcome, code: int) -> None:
    """ECS marks a task failed only when its turn failed."""
    assert exit_code(outcome) == code
