"""Wiring for the turn task, `python -m omnissiah.cloud.turn_task.entrypoint`.

The task reads its wiring from the environment:

- `ORG_ID` and `AGENT_ID`: the org and agent, set by the router's launcher per task.
- `SESSIONS_BUCKET`: the bucket holding `orgs/<org_id>/sessions/`.
- `LEASE_TABLE`: the agents' turn leases, and the session manifests and fences.
- `AGENT_QUEUE_PREFIX`: the name prefix of the agents' own queues.
- `BEDROCK_OPUS_MODEL` and `BEDROCK_FABLE_MODEL`: the Bedrock inference profiles each
  registry model runs on.
- `AWS_REGION`: the region, which Fargate sets.
- `OMNISSIAH_MODEL_INVOCATION_ENABLED`, optional: `true` lets turns call Bedrock. Unset or
  anything else, every turn ends without opening a model client.

The SME registry and scope manifest have no cloud store yet (OMNI-50), so `build` takes
them from its caller.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Protocol

from omnissiah.cloud.model_invocation import model_invocation_enabled
from omnissiah.cloud.session_store import S3SessionStore
from omnissiah.cloud.telemetry import start_telemetry
from omnissiah.cloud.turn_task.inbox import AgentInbox
from omnissiah.cloud.turn_task.invocation import gate_client_factory
from omnissiah.cloud.turn_task.leases import DynamoLeases
from omnissiah.cloud.turn_task.task import TaskOutcome, TurnTask
from omnissiah.core.fencing import LeaseFencedSessionStore, TurnFence
from omnissiah.core.manifest import Model
from omnissiah.core.models import AgentId, AuthMode, RuntimeConfig
from omnissiah.core.turn import registry_profiles, run_sme_turn
from omnissiah.runtime.agent_sdk import AgentSdkRuntime, default_client

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from omnissiah.cloud.session_store import S3Client, SessionTableClient
    from omnissiah.cloud.turn_task.inbox import InboxClient
    from omnissiah.core.interfaces import RegistryStore
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import Lease, Secret, TurnResult, Wake
    from omnissiah.core.turn import ProfileResolver, TurnProfile
    from omnissiah.runtime.agent_sdk import ClientFactory, ToolsetFactory

logger = logging.getLogger(__name__)

SERVICE_NAME: Final = "omnissiah-turn"


class SandboxProbe(Protocol):
    """The part of a check sandbox the task probes at start."""

    @property
    def name(self) -> str:
        """A short name for the mechanism."""
        ...

    async def unavailable(self) -> str | None:
        """Find out whether the sandbox works on this host.

        Returns:
            None if it works, otherwise why it cannot be used.
        """
        ...


def now() -> datetime:
    """Read the clock.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class TurnTaskSettings:
    """What one turn task runs for and where its state lives.

    Attributes:
        org_id: The org.
        agent_id: The agent.
        sessions_bucket: The sessions bucket.
        lease_table: The lease table.
        queue_prefix: The name prefix of the agents' queues.
        region: The AWS region Bedrock is called in.
        models: The Bedrock inference profile each registry model runs on.
        model_invocation: Whether turns may call a model; off unless the environment
            turns it on.
    """

    org_id: str
    agent_id: AgentId
    sessions_bucket: str
    lease_table: str
    queue_prefix: str
    region: str
    models: Mapping[Model, str]
    model_invocation: bool = False

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> TurnTaskSettings:
        """Read the settings from the task's environment.

        Args:
            environ: The process environment.

        Returns:
            The settings.

        Raises:
            KeyError: If a required variable is unset.
        """
        return cls(
            org_id=environ["ORG_ID"],
            agent_id=AgentId(environ["AGENT_ID"]),
            sessions_bucket=environ["SESSIONS_BUCKET"],
            lease_table=environ["LEASE_TABLE"],
            queue_prefix=environ["AGENT_QUEUE_PREFIX"],
            region=environ["AWS_REGION"],
            models={
                Model.OPUS: environ["BEDROCK_OPUS_MODEL"],
                Model.FABLE: environ["BEDROCK_FABLE_MODEL"],
            },
            model_invocation=model_invocation_enabled(environ),
        )


@dataclass(frozen=True, slots=True)
class BedrockCredentials:
    """The credential provider for Bedrock, which signs with the task role's credentials."""

    @property
    def auth_mode(self) -> AuthMode:
        """Authenticate through Bedrock."""
        return AuthMode.BEDROCK

    async def resolve(self) -> Secret | None:
        """Resolve nothing: the AWS credential chain supplies the task role.

        Returns:
            None.
        """
        return None


def bedrock_profiles(profiles: ProfileResolver, models: Mapping[Model, str]) -> ProfileResolver:
    """Run each SME's registry model on its configured Bedrock inference profile.

    Args:
        profiles: Resolves each SME's profile with its registry model name.
        models: The inference profile for each model.

    Returns:
        A resolver whose profiles name the inference profile instead.
    """

    async def resolve(agent_id: AgentId) -> TurnProfile:
        """Resolve one SME's profile and swap in its inference profile.

        Args:
            agent_id: The SME's agent ID.

        Returns:
            The profile.
        """
        profile = await profiles(agent_id)
        return replace(profile, model=models[Model(profile.model)])

    return resolve


def build(  # noqa: PLR0913
    settings: TurnTaskSettings,
    *,
    s3: S3Client,
    sqs: InboxClient,
    dynamodb: SessionTableClient,
    registry: RegistryStore,
    manifest: Manifest,
    tools: ToolsetFactory | None = None,
    client_factory: ClientFactory = default_client,
    clock: Callable[[], datetime] = now,
    holder: str | None = None,
) -> TurnTask:
    """Wire one turn task.

    Args:
        settings: What the task runs for.
        s3: An S3 client for the sessions bucket.
        sqs: An SQS client for the agent's queue.
        dynamodb: A DynamoDB client for the lease table, which also holds the session
            manifests.
        registry: The SME registry.
        manifest: The scope manifest.
        tools: Builds each turn's toolset, or None to run turns without tools.
        client_factory: Creates Agent SDK clients. Unless `settings.model_invocation` is
            set, every client refuses to call a model instead.
        clock: The current time.
        holder: Who the lease is held as. Defaults to a fresh random ID.

    Returns:
        The task.
    """
    store = S3SessionStore(
        s3,
        settings.sessions_bucket,
        settings.org_id,
        table_client=dynamodb,
        table=settings.lease_table,
        clock=clock,
    )
    sessions = LeaseFencedSessionStore(store, clock)
    inbox = AgentInbox(
        client=sqs, prefix=settings.queue_prefix, org_id=settings.org_id, agent_id=settings.agent_id
    )
    runtime = AgentSdkRuntime(
        RuntimeConfig(
            model=settings.models[Model.OPUS],
            auth_mode=AuthMode.BEDROCK,
            aws_region=settings.region,
        ),
        BedrockCredentials(),
        sessions,
        bedrock_profiles(registry_profiles(registry, manifest), settings.models),
        client_factory=gate_client_factory(client_factory, enabled=settings.model_invocation),
        tools=tools,
        inbox=inbox,
    )

    async def turn(wake: Wake, lease: Callable[[], Lease]) -> TurnResult:
        """Run one SME turn, fenced by the task's lease.

        Args:
            wake: The wake.
            lease: Returns the task's current lease.

        Returns:
            The turn's result.
        """
        return await run_sme_turn(
            wake,
            registry=registry,
            sessions=sessions,
            runtime=runtime,
            project_key=runtime.project_key,
            clock=clock,
            fence=TurnFence(store, lease),
        )

    return TurnTask(
        agent_id=settings.agent_id,
        holder=holder or f"turn-{uuid.uuid4()}",
        leases=DynamoLeases(
            client=dynamodb, table=settings.lease_table, org_id=settings.org_id, clock=clock
        ),
        inbox=inbox,
        turn=turn,
    )


async def run(task: TurnTask, sandbox: SandboxProbe, environ: Mapping[str, str]) -> TaskOutcome:
    """Run the task with logging and tracing, after probing the check sandbox.

    A task whose sandbox does not work still runs, because the verifier refuses every
    check on its own when the sandbox is unavailable; the probe only reports it.

    Args:
        task: The task.
        sandbox: The sandbox verification checks run in.
        environ: The process environment, for logging and tracing.

    Returns:
        How the task ended.
    """
    telemetry = start_telemetry(SERVICE_NAME, environ)
    try:
        reason = await sandbox.unavailable()
        if reason is not None:
            logger.warning(
                "check sandbox unavailable; every verification check will be refused",
                extra={"sandbox": sandbox.name, "reason": reason},
            )
        outcome = await task.run()
        logger.info("turn task finished", extra={"outcome": outcome.value})
        return outcome
    finally:
        telemetry.flush()
