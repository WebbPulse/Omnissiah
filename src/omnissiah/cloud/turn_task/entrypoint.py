"""Wiring for the turn task, `python -m omnissiah.cloud.turn_task.entrypoint`.

The task reads its wiring from the environment:

- `ORG_ID` and `AGENT_ID`: the org and agent, set by the router's launcher per task.
- `SESSIONS_BUCKET`: the bucket holding `orgs/<org_id>/sessions/`.
- `LEASE_TABLE`: the agents' turn leases, and the session manifests and fences.
- `AGENT_QUEUE_PREFIX`: the name prefix of the agents' own queues.
- `BEDROCK_OPUS_MODEL` and `BEDROCK_FABLE_MODEL`: the Bedrock inference profiles each
  registry model runs on.
- `AWS_REGION`: the region, which Fargate sets.
- `CONFIG_BUCKET`: the config bucket holding the org's scope manifest at
  `orgs/<org_id>/manifest.yaml`.
- `REGISTRY_TABLE`: the registry table holding the org's SME registry.
- `OMNISSIAH_MODEL_INVOCATION_ENABLED`, optional: `true` lets turns call Bedrock. Unset or
  anything else, every turn ends without opening a model client.
- `OMNISSIAH_REPAIR_MAX_ATTEMPTS`, optional: how many wakes may ask an SME to fix the
  checks of, or rebase, one pull request before its tools refuse and it escalates; 3 unless
  set. The attempts are counted in the lease table.
- `MODEL_ROLE_ARN`: the Bedrock-only role the Agent SDK CLI signs with. The task serves its
  sessions to the CLI from a loopback endpoint, so the CLI never holds the task role.

`main` builds the boto3 clients, reads the org's manifest and registry, and runs the task
with the first check sandbox that works here, bubblewrap or else the user-switch fallback,
exiting nonzero when the task fails.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Protocol

import boto3

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.model_invocation import model_invocation_enabled
from omnissiah.cloud.registry_store import DynamoRegistry
from omnissiah.cloud.repair_store import DynamoRepairLedger
from omnissiah.cloud.router.aws import Body
from omnissiah.cloud.session_store import S3SessionStore
from omnissiah.cloud.telemetry import start_telemetry
from omnissiah.cloud.turn_task.inbox import AgentInbox
from omnissiah.cloud.turn_task.invocation import gate_client_factory
from omnissiah.cloud.turn_task.leases import DynamoLeases
from omnissiah.cloud.turn_task.model_credentials import (
    CredentialEndpoint,
    ModelRoleCredentials,
    cli_environment,
)
from omnissiah.cloud.turn_task.repairs import RepairCappedTools
from omnissiah.cloud.turn_task.task import TaskOutcome, TurnTask
from omnissiah.core.fencing import LeaseFencedSessionStore, TurnFence
from omnissiah.core.manifest import Model, parse_manifest
from omnissiah.core.models import AgentId, AuthMode, RuntimeConfig
from omnissiah.core.repair import DEFAULT_MAX_ATTEMPTS, RepairPolicy
from omnissiah.core.turn import registry_profiles, run_sme_turn
from omnissiah.runtime.agent_sdk import AgentSdkRuntime, default_client
from omnissiah.verification.sandbox import SandboxPolicy, linux_sandboxes, select_sandbox

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from omnissiah.cloud.router.aws import S3Client as ConfigClient
    from omnissiah.cloud.session_store import S3Client, SessionTableClient
    from omnissiah.cloud.turn_task.inbox import InboxClient
    from omnissiah.cloud.turn_task.repairs import CappedToolsetFactory
    from omnissiah.core.interfaces import KillSwitch, RegistryStore
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import Lease, Secret, TurnResult, Wake
    from omnissiah.core.repair import RepairLedger
    from omnissiah.core.turn import ProfileResolver, TurnProfile
    from omnissiah.runtime.agent_sdk import ClientFactory
    from omnissiah.verification.sandbox import Sandbox

logger = logging.getLogger(__name__)

SERVICE_NAME: Final = "omnissiah-turn"
REPAIR_MAX_ATTEMPTS_VARIABLE: Final = "OMNISSIAH_REPAIR_MAX_ATTEMPTS"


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
        config_bucket: The config bucket holding the org's manifest.
        registry_table: The registry table.
        model_invocation: Whether turns may call a model; off unless the environment
            turns it on.
        repair_max_attempts: How many wakes may ask an SME to fix the checks of, or
            rebase, one pull request before it must escalate instead.
    """

    org_id: str
    agent_id: AgentId
    sessions_bucket: str
    lease_table: str
    queue_prefix: str
    region: str
    models: Mapping[Model, str]
    config_bucket: str
    registry_table: str
    model_invocation: bool = False
    repair_max_attempts: int = DEFAULT_MAX_ATTEMPTS

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> TurnTaskSettings:
        """Read the settings from the task's environment.

        Args:
            environ: The process environment.

        Returns:
            The settings.

        Raises:
            KeyError: If a required variable is unset.
            ValueError: If the repair attempt cap is not a positive whole number.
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
            config_bucket=environ["CONFIG_BUCKET"],
            registry_table=environ["REGISTRY_TABLE"],
            model_invocation=model_invocation_enabled(environ),
            repair_max_attempts=repair_max_attempts(environ),
        )


def repair_max_attempts(environ: Mapping[str, str]) -> int:
    """Read the repair attempt cap from the environment.

    Args:
        environ: The process environment.

    Returns:
        The cap, or the default when the variable is unset or empty.

    Raises:
        ValueError: If the variable is set to anything but a positive whole number.
    """
    raw = environ.get(REPAIR_MAX_ATTEMPTS_VARIABLE, "").strip()
    if not raw:
        return DEFAULT_MAX_ATTEMPTS
    if not raw.isdecimal() or int(raw) < 1:
        msg = f"{REPAIR_MAX_ATTEMPTS_VARIABLE} must be a positive whole number"
        raise ValueError(msg)
    return int(raw)


@dataclass(frozen=True, slots=True)
class BedrockCredentials:
    """The credential provider for Bedrock, which signs with the model role's credentials."""

    @property
    def auth_mode(self) -> AuthMode:
        """Authenticate through Bedrock."""
        return AuthMode.BEDROCK

    async def resolve(self) -> Secret | None:
        """Resolve nothing: the AWS credential chain supplies the model role.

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


def manifest_key(org_id: str) -> str:
    """Name the S3 object that holds an org's scope manifest.

    Args:
        org_id: The org.

    Returns:
        `orgs/<org_id>/manifest.yaml`.
    """
    return f"orgs/{org_id}/manifest.yaml"


def org_manifest(client: ConfigClient, bucket: str, org_id: str) -> Manifest:
    """Read an org's scope manifest from the config bucket.

    Args:
        client: An S3 client.
        bucket: The config bucket.
        org_id: The org.

    Returns:
        The manifest.

    Raises:
        StoreError: If the object cannot be read.
        ManifestError: If it is not a valid manifest.
    """
    key = manifest_key(org_id)
    try:
        body = client.get_object(Bucket=bucket, Key=key).get("Body")
        data = body.read() if isinstance(body, Body) else b""
    except Exception as error:  # noqa: BLE001
        msg = f"reading {key} failed with {type(error).__name__}"
        raise StoreError(msg) from None
    return parse_manifest(data.decode(), source=key)


def model_client_factory() -> ClientFactory:
    """Choose what creates the turn's Agent SDK clients, the one place a model is reached.

    Returns:
        The factory that creates each turn's model client.
    """
    return default_client


def build(  # noqa: PLR0913
    settings: TurnTaskSettings,
    *,
    s3: S3Client,
    sqs: InboxClient,
    dynamodb: SessionTableClient,
    registry: RegistryStore,
    kill_switch: KillSwitch,
    manifest: Manifest,
    tools: CappedToolsetFactory | None = None,
    repairs: RepairLedger | None = None,
    client_factory: ClientFactory = default_client,
    clock: Callable[[], datetime] = now,
    holder: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> TurnTask:
    """Wire one turn task.

    Args:
        settings: What the task runs for.
        s3: An S3 client for the sessions bucket.
        sqs: An SQS client for the agent's queue.
        dynamodb: A DynamoDB client for the lease table, which also holds the session
            manifests.
        registry: The SME registry, read before each turn for the SME's status.
        kill_switch: The global kill switch, read before each turn.
        manifest: The scope manifest.
        tools: Builds each turn's toolset within the turn's repair limits, or None to run
            turns without tools.
        repairs: Counts each SME's capped repair attempts across tasks, or None to cap
            none. Each turn's wake is counted before its toolset is built, under the cap
            `settings.repair_max_attempts` sets.
        client_factory: Creates Agent SDK clients. Unless `settings.model_invocation` is
            set, every client refuses to call a model instead.
        clock: The current time.
        holder: Who the lease is held as. Defaults to a fresh random ID.
        environ: The environment the Agent SDK CLI inherits. Defaults to the process's.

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
    capped = (
        None
        if tools is None
        else RepairCappedTools(
            tools, repairs, RepairPolicy(max_attempts=settings.repair_max_attempts)
        )
    )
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
        environ=environ,
        tools=capped,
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
        if capped is not None:
            capped.expect(wake)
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
        kill_switch=kill_switch,
        smes=registry,
    )


async def check_sandbox(environ: Mapping[str, str]) -> Sandbox:
    """Choose the sandbox the task's verification checks run in.

    Bubblewrap confines only where the task may create user namespaces and mount /proc,
    which Fargate does not allow, so the task falls back to running checks as the image's
    unprivileged check user.

    Args:
        environ: The process environment, which locates the operator's HOME.

    Returns:
        The first sandbox that works here, or one that refuses every check.
    """
    return await select_sandbox(linux_sandboxes(SandboxPolicy.from_environment(environ)))


async def run(task: TurnTask, sandbox: SandboxProbe, environ: Mapping[str, str]) -> TaskOutcome:
    """Run the task with logging and tracing, after probing the check sandbox.

    The log names the sandbox mode the checks run in. A task whose sandbox does not work
    still runs, because the verifier refuses every check on its own when the sandbox is
    unavailable; the probe only reports it.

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
        else:
            logger.info("check sandbox active", extra={"sandbox": sandbox.name})
        outcome = await task.run()
        logger.info("turn task finished", extra={"outcome": outcome.value})
        return outcome
    finally:
        telemetry.flush()


def exit_code(outcome: TaskOutcome) -> int:
    """Map how the task ended to the process's exit status.

    Args:
        outcome: How it ended.

    Returns:
        1 for a failed task, so ECS records it as failed, and 0 otherwise.
    """
    return 1 if outcome is TaskOutcome.FAILED else 0


def main() -> int:
    """Run one turn task with AWS clients from the default credential chain.

    Returns:
        The process's exit status.
    """
    environ = os.environ
    settings = TurnTaskSettings.from_environ(environ)
    s3 = boto3.client("s3")
    dynamodb = boto3.client("dynamodb")
    registry = DynamoRegistry(dynamodb, settings.registry_table, org_id=settings.org_id)
    model_endpoint = CredentialEndpoint.bind()
    model_role = ModelRoleCredentials(boto3.client("sts"), environ["MODEL_ROLE_ARN"])
    task = build(
        settings,
        s3=s3,
        sqs=boto3.client("sqs"),
        dynamodb=dynamodb,
        registry=registry,
        kill_switch=registry,
        manifest=org_manifest(s3, settings.config_bucket, settings.org_id),
        repairs=DynamoRepairLedger(dynamodb, settings.lease_table, settings.org_id, now),
        client_factory=model_client_factory(),
        environ=cli_environment(environ, model_endpoint),
    )

    async def start() -> TaskOutcome:
        """Choose the check sandbox, then run the task with it.

        Returns:
            How the task ended.
        """
        async with model_endpoint.serve(model_role):
            return await run(task, await check_sandbox(environ), environ)

    return exit_code(asyncio.run(start()))


if __name__ == "__main__":
    sys.exit(main())
