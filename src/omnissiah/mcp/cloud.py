"""The operator controls over a cloud deployment, behind `omnissiah mcp --cloud <file>`.

A cloud deployment file is TOML naming the org and the resources its Terraform made.
It holds no secret: AWS access comes from the environment or a named profile.

Example:
    ```toml
    org_id = "<org id>"
    region = "us-east-1"
    profile = "Omnissiah-Staging/AgentToolkit"
    manifest = "manifest.yaml"
    registry_table = "omnissiah-registry"
    agent_queue_prefix = "omnissiah"
    agent_dead_letter_arn = "arn:aws:sqs:us-east-1:123456789012:omnissiah-agent-dlq.fifo"
    wake_queue_url = "https://sqs.us-east-1.amazonaws.com/123456789012/omnissiah-wakes"
    log_groups = ["/aws/lambda/omnissiah-router", "/ecs/omnissiah-turn"]
    log_window_hours = 24
    ```

`manifest` is read relative to the file. Status, pause, resume and autonomy work on the
DynamoDB registry; wake goes through the router's agent and wake queues; logs come from
CloudWatch Logs. `attach`, `plan` and scope opt-in have no cloud equivalent and say so.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path  # noqa: TC003
from typing import TYPE_CHECKING, Final

import boto3
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from omnissiah.cloud.control import LogTail, ManualWakes, QueueDepths
from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.registry_store import (
    CorruptRegistryItemError,
    DynamoRegistry,
    RegistryContentionError,
)
from omnissiah.cloud.router.aws import AgentQueues
from omnissiah.cloud.router.wakes import SqsWakeScheduler
from omnissiah.core.manifest import Autonomy, ManifestError, load_manifest
from omnissiah.core.models import AgentId
from omnissiah.core.registry import SmeStatus, effective_autonomy
from omnissiah.local import control
from omnissiah.mcp.backend import (
    MANIFEST_LEVEL,
    AskReport,
    AttachReport,
    AutonomyLevel,
    AutonomyReport,
    ConfigReport,
    ControlError,
    LogsReport,
    PauseReport,
    PlanReport,
    ScopeEnabledReport,
    SmeSummary,
    StatusReport,
    WakeReport,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from omnissiah.cloud.control import LogsClient, QueueDepthClient
    from omnissiah.cloud.registry_store import RegistryTableClient
    from omnissiah.cloud.router.aws import SqsClient
    from omnissiah.cloud.router.wakes import DelayQueueClient
    from omnissiah.core.manifest import Manifest

    type ClientFactory = Callable[[CloudConfig], CloudClients]

AUTH_MODE: Final = "aws"
ATTACH_UNAVAILABLE: Final = (
    "attach has no cloud equivalent: a cloud SME's sessions are sealed in S3 and cannot "
    "be resumed in a local Claude Code"
)
ASK_UNAVAILABLE: Final = (
    "ask has no cloud equivalent yet: a cloud SME's replies are not recorded where this "
    "server can read them, so use `wake` with a note and read the SME's tracker session"
)
PLAN_UNAVAILABLE: Final = (
    "plan has no cloud equivalent: a cloud deployment is applied by Terraform, so read "
    "its workspace's speculative plan instead"
)
SCOPE_ENABLED_UNAVAILABLE: Final = (
    "scope opt-in has no cloud operation: set the scope's `enabled` flag in the manifest "
    "the deployment names and republish the org's routing table, which leaves opted-out "
    "scopes out"
)
_AWS_FAILURES: Final = (StoreError, RegistryContentionError, CorruptRegistryItemError)


class CloudConfig(BaseModel):
    """A cloud deployment file, validated.

    Attributes:
        org_id: The org whose SMEs to operate.
        region: The deployment's AWS region.
        profile: The AWS profile to use, or None for the environment's credentials.
        manifest: The scope manifest, relative to the file until it is loaded.
        registry_table: The `registry_table_name` Terraform output.
        agent_queue_prefix: The name prefix of the agents' own queues.
        agent_dead_letter_arn: The dead-letter queue every agent queue redrives to.
        wake_queue_url: The router's wake queue.
        log_groups: The log groups holding the deployment's structured logs.
        log_window_hours: How far back `logs` looks.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    org_id: str = Field(min_length=1)
    region: str = Field(min_length=1)
    profile: str | None = None
    manifest: Path
    registry_table: str = Field(min_length=1)
    agent_queue_prefix: str = Field(min_length=1)
    agent_dead_letter_arn: str = Field(min_length=1)
    wake_queue_url: str = Field(min_length=1)
    log_groups: list[str] = Field(min_length=1)
    log_window_hours: int = Field(default=24, gt=0)


def load_cloud_config(path: Path) -> CloudConfig:
    """Read and validate a cloud deployment file.

    Args:
        path: The file.

    Returns:
        The config, with its manifest path resolved against the file's directory.

    Raises:
        ControlError: If the file cannot be read or is invalid, naming every problem.
    """
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        msg = f"cannot read cloud deployment file {path}: {error.strerror or type(error).__name__}"
        raise ControlError(msg) from None
    except tomllib.TOMLDecodeError as error:
        msg = f"cloud deployment file {path} is not valid TOML: {error}"
        raise ControlError(msg) from None
    try:
        config = CloudConfig.model_validate(raw)
    except ValidationError as error:
        problems = [
            f"{'.'.join(str(part) for part in issue['loc']) or 'file'}: {issue['msg']}"
            for issue in error.errors()
        ]
        raise ControlError("; ".join(problems)) from None
    return config.model_copy(update={"manifest": path.parent / config.manifest})


@dataclass(frozen=True, slots=True)
class CloudClients:
    """The AWS clients a cloud backend calls.

    In production one SQS client serves every queue role; tests pass fakes for each.

    Attributes:
        dynamodb: The registry table's client.
        agent_sqs: The agents' own FIFO queues' client.
        wake_sqs: The wake queue's client.
        depth_sqs: The client that reads agent queue depths.
        logs: The CloudWatch Logs client.
    """

    dynamodb: RegistryTableClient
    agent_sqs: SqsClient
    wake_sqs: DelayQueueClient
    depth_sqs: QueueDepthClient
    logs: LogsClient


def aws_clients(config: CloudConfig) -> CloudClients:
    """Build boto3 clients for a deployment's region and profile.

    Args:
        config: The deployment.

    Returns:
        The clients.
    """
    session = boto3.Session(profile_name=config.profile, region_name=config.region)
    sqs = session.client("sqs")
    return CloudClients(
        dynamodb=session.client("dynamodb"),
        agent_sqs=sqs,
        wake_sqs=sqs,
        depth_sqs=sqs,
        logs=session.client("logs"),
    )


def _now() -> datetime:
    """Read the clock.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


async def _aws[T](call: Awaitable[T]) -> T:
    """Await an AWS-backed call, turning its failure into an operator error.

    Args:
        call: The call.

    Returns:
        Its result.

    Raises:
        ControlError: If an AWS call failed or the registry holds a corrupt item.
    """
    try:
        return await call
    except _AWS_FAILURES as error:
        raise ControlError(str(error)) from None


class CloudBackend:
    """The controls over one org of a cloud deployment.

    The deployment file is read afresh on every call, so edits to it apply without a
    restart, as they do for the local backend.
    """

    def __init__(
        self,
        deployment: Path,
        *,
        clients: ClientFactory = aws_clients,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        """Bind the backend to a deployment file.

        Args:
            deployment: The cloud deployment file.
            clients: Builds the AWS clients for the deployment; tests pass fakes.
            clock: Returns the current time.
        """
        self._deployment = deployment
        self._clients = clients
        self._clock = clock

    @property
    def deployment(self) -> Path:
        """The cloud deployment file the backend reads."""
        return self._deployment

    def _open(self) -> tuple[CloudConfig, CloudClients, DynamoRegistry]:
        """Load the deployment and open its registry.

        Returns:
            The config, its clients and its registry.

        Raises:
            ControlError: If the file is invalid or the clients cannot be built.
        """
        config = load_cloud_config(self._deployment)
        try:
            clients = self._clients(config)
        except Exception as error:  # noqa: BLE001
            msg = f"cannot reach AWS for {config.org_id}: {type(error).__name__}"
            raise ControlError(msg) from None
        return (
            config,
            clients,
            DynamoRegistry(clients.dynamodb, config.registry_table, org_id=config.org_id),
        )

    @staticmethod
    def _manifest(config: CloudConfig) -> Manifest:
        """Load the manifest the deployment names.

        Args:
            config: The deployment.

        Returns:
            The manifest.

        Raises:
            ControlError: If the manifest is invalid.
        """
        try:
            return load_manifest(config.manifest)
        except ManifestError as error:
            raise ControlError(str(error)) from None

    async def status(self) -> StatusReport:
        """List every SME of the org and the kill switch.

        Returns:
            The status.
        """
        config, clients, registry = self._open()
        manifest = self._manifest(config)
        depths = QueueDepths(clients.depth_sqs, config.agent_queue_prefix, config.org_id)
        levels = await _aws(registry.levels())
        killed = await _aws(registry.kill_switch())
        smes: list[SmeSummary] = []
        for sme in await _aws(registry.list_smes()):
            pending = (
                0 if sme.status is SmeStatus.RETIRED else await _aws(depths.pending(sme.agent_id))
            )
            smes.append(
                SmeSummary(
                    agent_id=sme.agent_id,
                    name=sme.name,
                    status=sme.status.value,
                    paused_by=None if sme.paused_by is None else sme.paused_by.value,
                    autonomy=effective_autonomy(sme, manifest, levels).value,
                    overridden=any(scope_id in levels for scope_id in sme.scope_ids),
                    last_wake=sme.last_wake,
                    pending_events=pending,
                    not_before=None,
                    lease_holder=None,
                    lease_expires_at=None,
                    last_capped=None,
                )
            )
        return StatusReport(kill_switch=control.kill_switch_line(killed, self._clock()), smes=smes)

    async def wake(self, sme: str, note: str) -> WakeReport:
        """Queue a manual wake for an SME through the router.

        Args:
            sme: The SME's agent ID.
            note: Why, as the SME will see it.

        Returns:
            The wake queued.

        Raises:
            ControlError: If the SME is unknown or retired, or a queue cannot be reached.
        """
        config, clients, registry = self._open()
        try:
            found = await _aws(registry.get(AgentId(sme)))
        except KeyError:
            raise ControlError(str(control.UnknownSmeError(sme))) from None
        if found.status is SmeStatus.RETIRED:
            msg = f"{sme} is retired and takes no turns"
            raise ControlError(msg)
        wakes = ManualWakes(
            agents=AgentQueues(
                client=clients.agent_sqs,
                prefix=config.agent_queue_prefix,
                dead_letter_arn=config.agent_dead_letter_arn,
            ),
            scheduler=SqsWakeScheduler(
                client=clients.wake_sqs, queue_url=config.wake_queue_url, clock=self._clock
            ),
            org_id=config.org_id,
            clock=self._clock,
        )
        event = await _aws(wakes.wake(found.agent_id, note))
        return WakeReport(agent_id=sme, note=note, queued_at=event.occurred_at)

    async def set_paused(self, target: str, *, paused: bool) -> PauseReport:
        """Pause or resume one SME or all of them.

        Args:
            target: An agent ID, or `all`.
            paused: True to pause, False to resume.

        Returns:
            The SMEs that changed.

        Raises:
            ControlError: If the target is unknown or retired.
        """
        _, _, registry = self._open()
        try:
            changed = await _aws(control.set_paused(registry, target, paused=paused))
        except (control.UnknownSmeError, ValueError) as error:
            raise ControlError(str(error)) from None
        return PauseReport(paused=paused, changed=[sme.agent_id for sme in changed])

    async def set_autonomy(self, scope: str, level: AutonomyLevel) -> AutonomyReport:
        """Override a scope's autonomy, or clear the override with `manifest`.

        Args:
            scope: The manifest scope id.
            level: The autonomy, or `manifest`.

        Returns:
            The level the scope now runs at.

        Raises:
            ControlError: If the manifest has no such scope.
        """
        config, _, registry = self._open()
        override = None if level == MANIFEST_LEVEL else Autonomy(level)
        try:
            now = await _aws(
                control.set_autonomy(registry, self._manifest(config), scope, override)
            )
        except control.UnknownScopeError as error:
            raise ControlError(str(error)) from None
        return AutonomyReport(scope_id=scope, autonomy=now.value, overridden=override is not None)

    async def set_scope_enabled(self, scope: str, *, enabled: bool) -> ScopeEnabledReport:
        """Refuse: a cloud deployment's manifest is published with its routing table.

        Args:
            scope: The manifest scope id.
            enabled: True to opt it in, False to opt it out.

        Raises:
            ControlError: Always.
        """
        del scope, enabled
        raise ControlError(SCOPE_ENABLED_UNAVAILABLE)

    async def logs(self, sme: str | None, lines: int) -> LogsReport:
        """Read the newest structured log lines from CloudWatch Logs.

        Args:
            sme: Keep only this SME's lines, if given.
            lines: The most lines to return.

        Returns:
            The lines.
        """
        config, clients, _ = self._open()
        tail = LogTail(
            client=clients.logs,
            groups=config.log_groups,
            window=timedelta(hours=config.log_window_hours),
            clock=self._clock,
        )
        return LogsReport(lines=await _aws(tail.tail(lines, sme)))

    async def ask(
        self, sme: str, message: str, timeout_seconds: int, thread_id: str | None = None
    ) -> AskReport:
        """Refuse: a cloud deployment does not record operator replies.

        Args:
            sme: The SME's agent ID.
            message: What to ask.
            timeout_seconds: How long to wait for the reply.
            thread_id: The conversation thread to continue.

        Raises:
            ControlError: Always.
        """
        del sme, message, timeout_seconds, thread_id
        raise ControlError(ASK_UNAVAILABLE)

    async def attach(self, sme: str) -> AttachReport:
        """Refuse: a cloud session cannot be resumed locally.

        Args:
            sme: The SME's agent ID.

        Raises:
            ControlError: Always.
        """
        del sme
        raise ControlError(ATTACH_UNAVAILABLE)

    async def config_check(self) -> ConfigReport:
        """Check the deployment file, the manifest and access to the registry.

        Returns:
            The result, with every problem found.
        """
        try:
            config, _, registry = self._open()
        except ControlError as error:
            return ConfigReport(ok=False, problems=[str(error)], auth=AUTH_MODE)
        problems: list[str] = []
        try:
            self._manifest(config)
        except ControlError as error:
            problems.append(str(error))
        try:
            await _aws(registry.kill_switch())
        except ControlError as error:
            problems.append(str(error))
        return ConfigReport(
            ok=not problems,
            problems=problems,
            source=str(self._deployment),
            auth=AUTH_MODE,
            manifest=str(config.manifest),
        )

    async def plan(self) -> PlanReport:
        """Refuse: a cloud deployment has no `omnissiah up` to rehearse.

        Raises:
            ControlError: Always.
        """
        raise ControlError(PLAN_UNAVAILABLE)
