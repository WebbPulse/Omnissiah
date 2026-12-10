"""Tests for the launcher that runs one Fargate task per SME turn."""

from __future__ import annotations

import hashlib

import pytest

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.turn_task.launcher import FargateLauncher, TurnTaskTarget, turn_role_arn
from tests.ingress.support import AwsError
from tests.turn_task.support import BUILDER, ORG, FakeEcs

pytestmark = [pytest.mark.anyio, pytest.mark.unit]

ROLE_PREFIX = "arn:aws:iam::123456789012:role/omnissiah-turn-org-"
ENVIRON = {
    "TURN_CLUSTER": "omnissiah-turn",
    "TURN_TASK_FAMILY": "omnissiah-turn",
    "TURN_CONTAINER": "turn",
    "TURN_ROLE_PREFIX": ROLE_PREFIX,
    "TURN_SUBNETS": "subnet-a,subnet-b",
    "TURN_SECURITY_GROUP": "sg-1",
}


def test_the_target_reads_the_router_environment() -> None:
    """The router's Terraform-set environment names where turns run."""
    target = TurnTaskTarget.from_environ(ENVIRON)

    assert target == TurnTaskTarget(
        cluster="omnissiah-turn",
        family="omnissiah-turn",
        container="turn",
        role_prefix=ROLE_PREFIX,
        subnets=("subnet-a", "subnet-b"),
        security_group="sg-1",
    )


def test_a_target_needs_a_subnet() -> None:
    """A task with nowhere to put its network interface cannot run."""
    with pytest.raises(ValueError, match="TURN_SUBNETS"):
        TurnTaskTarget.from_environ({**ENVIRON, "TURN_SUBNETS": ""})


def test_each_org_has_its_own_role() -> None:
    """The role name ends in the org ID's digest, as Terraform names it."""
    digest = hashlib.sha256(ORG.encode()).hexdigest()[:20]

    assert turn_role_arn(ROLE_PREFIX, ORG) == ROLE_PREFIX + digest
    assert turn_role_arn(ROLE_PREFIX, "other") != turn_role_arn(ROLE_PREFIX, ORG)


async def test_launch_runs_one_task_as_the_orgs_role() -> None:
    """A launch runs one task with the org's role and the turn's context."""
    ecs = FakeEcs()

    await FargateLauncher(ecs, TurnTaskTarget.from_environ(ENVIRON)).launch(ORG, BUILDER)

    (call,) = ecs.calls
    assert (call["cluster"], call["taskDefinition"], call["launchType"], call["count"]) == (
        "omnissiah-turn",
        "omnissiah-turn",
        "FARGATE",
        1,
    )
    assert call["overrides"] == {
        "taskRoleArn": turn_role_arn(ROLE_PREFIX, ORG),
        "containerOverrides": [
            {
                "name": "turn",
                "environment": [
                    {"name": "ORG_ID", "value": ORG},
                    {"name": "AGENT_ID", "value": BUILDER},
                ],
            }
        ],
    }
    assert call["networkConfiguration"] == {
        "awsvpcConfiguration": {
            "subnets": ["subnet-a", "subnet-b"],
            "securityGroups": ["sg-1"],
            "assignPublicIp": "ENABLED",
        }
    }
    assert call["tags"] == [
        {"key": "omnissiah:org_id", "value": ORG},
        {"key": "omnissiah:agent_id", "value": BUILDER},
    ]


async def test_a_launch_that_starts_no_task_fails_with_the_reason() -> None:
    """ECS answering with failures instead of a task is an error the router retries."""
    ecs = FakeEcs(response={"tasks": [], "failures": [{"reason": "RESOURCE:ENI"}]})
    launcher = FargateLauncher(ecs, TurnTaskTarget.from_environ(ENVIRON))

    with pytest.raises(StoreError, match="RESOURCE:ENI"):
        await launcher.launch(ORG, BUILDER)


async def test_a_refused_launch_is_a_store_error() -> None:
    """An ECS error surfaces as a `StoreError`."""
    ecs = FakeEcs(fail=AwsError("AccessDeniedException"))
    launcher = FargateLauncher(ecs, TurnTaskTarget.from_environ(ENVIRON))

    with pytest.raises(StoreError):
        await launcher.launch(ORG, BUILDER)
