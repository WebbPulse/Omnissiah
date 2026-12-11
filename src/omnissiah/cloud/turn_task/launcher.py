"""The router's turn launcher: one Fargate task per SME turn."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol

from omnissiah.cloud.ingress.aws import StoreError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from omnissiah.core.models import AgentId

ORG_ROLE_DIGITS: Final = 20
ORG_TAG: Final = "omnissiah:org_id"
AGENT_TAG: Final = "omnissiah:agent_id"


class EcsClient(Protocol):
    """The slice of a boto3 ECS client the launcher uses."""

    def run_task(  # noqa: PLR0913
        self,
        *,
        cluster: str,
        taskDefinition: str,  # noqa: N803
        launchType: str,  # noqa: N803
        count: int,
        networkConfiguration: Mapping[str, object],  # noqa: N803
        overrides: Mapping[str, object],
        tags: Sequence[Mapping[str, str]],
        propagateTags: str,  # noqa: N803
    ) -> Mapping[str, object]:
        """Run a task.

        Args:
            cluster: The cluster.
            taskDefinition: The task definition family or ARN.
            launchType: `FARGATE`.
            count: How many tasks.
            networkConfiguration: The awsvpc subnets, security groups and public IP.
            overrides: The task role and container environment.
            tags: The task's tags.
            propagateTags: Where the task's tags come from.

        Returns:
            The response, holding `tasks` and `failures`.
        """
        ...


def turn_role_arn(prefix: str, org_id: str) -> str:
    """Name the task role an org's turns run as.

    Terraform names each org's role with the same digest, because org IDs may hold
    characters a role name cannot.

    Args:
        prefix: The role ARN up to the digest, such as `arn:aws:iam::1:role/omnissiah-turn-org-`.
        org_id: The org.

    Returns:
        The prefix followed by the first 20 hex digits of the SHA-256 of the org ID.
    """
    return prefix + hashlib.sha256(org_id.encode()).hexdigest()[:ORG_ROLE_DIGITS]


@dataclass(frozen=True, slots=True)
class TurnTaskTarget:
    """Where and how turn tasks run.

    Attributes:
        cluster: The ECS cluster.
        family: The task definition family; ECS runs its latest active revision.
        container: The container whose environment carries the turn's context.
        role_prefix: The ARN prefix of the per-org task roles.
        subnets: The subnets the task's network interface may land in.
        security_group: The security group the task runs in.
    """

    cluster: str
    family: str
    container: str
    role_prefix: str
    subnets: tuple[str, ...]
    security_group: str

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> TurnTaskTarget:
        """Read the target from the router's environment.

        Args:
            environ: The environment, holding `TURN_CLUSTER`, `TURN_TASK_FAMILY`,
                `TURN_CONTAINER`, `TURN_ROLE_PREFIX`, `TURN_SUBNETS` (comma separated)
                and `TURN_SECURITY_GROUP`.

        Returns:
            The target.

        Raises:
            KeyError: If a variable is unset.
            ValueError: If no subnet is listed.
        """
        subnets = tuple(s for s in environ["TURN_SUBNETS"].split(",") if s)
        if not subnets:
            msg = "TURN_SUBNETS lists no subnet"
            raise ValueError(msg)
        return cls(
            cluster=environ["TURN_CLUSTER"],
            family=environ["TURN_TASK_FAMILY"],
            container=environ["TURN_CONTAINER"],
            role_prefix=environ["TURN_ROLE_PREFIX"],
            subnets=subnets,
            security_group=environ["TURN_SECURITY_GROUP"],
        )


@dataclass(frozen=True, slots=True)
class FargateLauncher:
    """A `TurnLauncher` that runs each turn as one Fargate task.

    The task runs as its org's own role, so it can reach only that org's sessions,
    leases and queues, and learns its org and agent from its environment.

    Attributes:
        client: An ECS client.
        target: Where the task runs.
    """

    client: EcsClient
    target: TurnTaskTarget

    async def launch(self, org_id: str, agent_id: AgentId) -> None:
        """Run one turn task for an agent.

        Args:
            org_id: The org.
            agent_id: The agent.

        Raises:
            StoreError: If ECS refuses the request or starts no task.
        """
        try:
            response = await asyncio.to_thread(
                self.client.run_task,
                cluster=self.target.cluster,
                taskDefinition=self.target.family,
                launchType="FARGATE",
                count=1,
                networkConfiguration={
                    "awsvpcConfiguration": {
                        "subnets": list(self.target.subnets),
                        "securityGroups": [self.target.security_group],
                        "assignPublicIp": "ENABLED",
                    }
                },
                overrides={
                    "taskRoleArn": turn_role_arn(self.target.role_prefix, org_id),
                    "containerOverrides": [
                        {
                            "name": self.target.container,
                            "environment": [
                                {"name": "ORG_ID", "value": org_id},
                                {"name": "AGENT_ID", "value": str(agent_id)},
                            ],
                        }
                    ],
                },
                tags=[{"key": ORG_TAG, "value": org_id}, {"key": AGENT_TAG, "value": agent_id}],
                propagateTags="NONE",
            )
        except Exception as error:  # noqa: BLE001
            msg = f"launching a turn for {agent_id} failed with {type(error).__name__}"
            raise StoreError(msg) from None
        tasks = response.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            msg = f"ECS started no turn task for {agent_id}: {_reasons(response)}"
            raise StoreError(msg)


def _reasons(response: Mapping[str, object]) -> str:
    """Summarize why ECS started no task.

    Args:
        response: The `RunTask` response.

    Returns:
        The failure reasons, or `no reason given`.
    """
    failures = response.get("failures")
    if not isinstance(failures, list):
        return "no reason given"
    reasons = [
        str(failure.get("reason"))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        for failure in failures  # pyright: ignore[reportUnknownVariableType]
        if isinstance(failure, dict)
    ]
    return ", ".join(reasons) or "no reason given"
