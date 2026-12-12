"""Tests for how a cloud turn task counts an SME's repair attempts and caps them."""

from __future__ import annotations

from datetime import timedelta

import pytest

from omnissiah.cloud.repair_store import DynamoRepairLedger
from omnissiah.cloud.router.aws import queue_name
from omnissiah.cloud.turn_task.entrypoint import (
    REPAIR_MAX_ATTEMPTS_VARIABLE,
    TurnTaskSettings,
    build,
)
from omnissiah.cloud.turn_task.repairs import RepairCappedTools
from omnissiah.core.manifest import Manifest, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import Actor, ActorKind, AgentId, Event, Wake, WakeReason
from omnissiah.core.registry import DEFAULT_AUTONOMY, Sme, SmeStatus
from omnissiah.core.repair import RepairLimits, RepairPolicy
from omnissiah.tools import SmeToolset, ToolContext
from tests.dynamodb_fakes import FakeDynamoDB
from tests.fakes import (
    InMemoryAuditSink,
    InMemoryKillSwitch,
    InMemoryRegistryStore,
    InMemoryTracker,
    ManualClock,
)
from tests.s3_fakes import FakeS3
from tests.turn_task.support import BUILDER, NOW, ORG, FakeQueue

pytestmark = [pytest.mark.anyio, pytest.mark.component]

REPO = "WebbPulse/Omnissiah"
KEY = (REPO.casefold(), 7)
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
MANIFEST = Manifest(version=1, scopes=())
ENVIRON = {
    "ORG_ID": ORG,
    "AGENT_ID": BUILDER,
    "SESSIONS_BUCKET": "omnissiah-sessions",
    "LEASE_TABLE": "omnissiah-leases",
    "AGENT_QUEUE_PREFIX": "omnissiah",
    "AWS_REGION": "us-west-2",
    "BEDROCK_OPUS_MODEL": "opus",
    "BEDROCK_FABLE_MODEL": "fable",
    "CONFIG_BUCKET": "omnissiah-config",
    "REGISTRY_TABLE": "omnissiah-registry",
}


def red_ci(event_id: str, reason: WakeReason = WakeReason.CI_FAILED) -> Event:
    """Build a forge event on the builder's pull request.

    Args:
        event_id: The event's id.
        reason: Why it wakes the SME.

    Returns:
        The event.
    """
    return Event(
        event_id=event_id,
        agent_id=BUILDER,
        reason=reason,
        occurred_at=NOW,
        pull_request=7,
        source=f"github:{REPO}",
    )


class RecordingTools:
    """A capped toolset factory that keeps the limits each turn was built within.

    Attributes:
        limits: The limits of each toolset built, in order.
    """

    def __init__(self) -> None:
        """Start with no toolsets built."""
        self.limits: list[RepairLimits] = []

    async def __call__(self, agent_id: AgentId, limits: RepairLimits) -> SmeToolset:
        """Build a toolset within the limits, and keep them.

        Args:
            agent_id: The SME.
            limits: The turn's repair limits.

        Returns:
            The toolset.
        """
        self.limits.append(limits)
        context = ToolContext(
            agent_id=agent_id,
            autonomy=DEFAULT_AUTONOMY,
            tracker=InMemoryTracker(BOT, clock=ManualClock(NOW)),
            manifest=MANIFEST,
            exhausted_repairs=limits.exhausted,
            escalated_repairs=limits.escalated,
        )
        return SmeToolset(context, InMemoryAuditSink())


async def test_the_wake_past_the_cap_closes_the_pull_request() -> None:
    """With a cap of two, the third red CI wake closes the pull request, then it stays closed."""
    tools = RecordingTools()
    ledger = DynamoRepairLedger(FakeDynamoDB(), "locks", ORG, ManualClock(NOW))
    capped = RepairCappedTools(tools, ledger, RepairPolicy(max_attempts=2))

    for attempt in range(3):
        capped.expect(Wake(agent_id=BUILDER, events=(red_ci(str(attempt)),)))
        await capped(BUILDER)
    toolset = await capped(BUILDER)

    assert [dict(limits.exhausted) for limits in tools.limits] == [{}, {}, {KEY: 3}, {KEY: 3}]
    assert [limits.escalated for limits in tools.limits] == [
        frozenset(),
        frozenset(),
        frozenset(),
        frozenset({KEY}),
    ]
    assert toolset.context.exhausted_repairs == {KEY: 3}


async def test_a_green_check_reopens_the_pull_request() -> None:
    """A passing check clears the count, so the next red CI starts again at one."""
    tools = RecordingTools()
    ledger = DynamoRepairLedger(FakeDynamoDB(), "locks", ORG, ManualClock(NOW))
    capped = RepairCappedTools(tools, ledger, RepairPolicy(max_attempts=1))
    for attempt in range(2):
        capped.expect(Wake(agent_id=BUILDER, events=(red_ci(str(attempt)),)))
        await capped(BUILDER)

    capped.expect(Wake(agent_id=BUILDER, events=(red_ci("green", WakeReason.CI_PASSED),)))
    await capped(BUILDER)

    assert dict(tools.limits[1].exhausted) == {KEY: 2}
    assert dict(tools.limits[2].exhausted) == {}
    assert await ledger.attempts(BUILDER) == {}


async def test_without_a_ledger_nothing_is_capped() -> None:
    """A factory with no ledger builds every toolset with no limits."""
    tools = RecordingTools()
    capped = RepairCappedTools(tools, None, RepairPolicy(max_attempts=1))
    for attempt in range(3):
        capped.expect(Wake(agent_id=BUILDER, events=(red_ci(str(attempt)),)))
        await capped(BUILDER)

    assert all(not limits.exhausted for limits in tools.limits)


async def test_the_wired_task_counts_attempts_across_tasks_in_the_table() -> None:
    """Each turn task counts its wake in the shared table, so the cap holds across tasks."""
    table = FakeDynamoDB()
    tools = RecordingTools()
    registry = InMemoryRegistryStore()
    registry.smes[BUILDER] = Sme(
        agent_id=BUILDER,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
        name="Builder",
        status=SmeStatus.DORMANT,
        autonomy=DEFAULT_AUTONOMY,
        model=Model.OPUS,
        scope_ids=(),
    )
    settings = TurnTaskSettings.from_environ({**ENVIRON, REPAIR_MAX_ATTEMPTS_VARIABLE: "1"})
    clock = ManualClock(NOW)
    for attempt in range(2):
        queue = FakeQueue(name=queue_name("omnissiah", ORG, BUILDER))
        queue.put(red_ci(str(attempt)))
        task = build(
            settings,
            s3=FakeS3(),
            sqs=queue,
            dynamodb=table,
            registry=registry,
            kill_switch=InMemoryKillSwitch(),
            manifest=MANIFEST,
            tools=tools,
            repairs=DynamoRepairLedger(table, settings.lease_table, ORG, clock),
            clock=clock,
            holder=f"task-{attempt}",
        )
        await task.run()
        clock.advance(timedelta(minutes=30))

    assert [dict(limits.exhausted) for limits in tools.limits] == [{}, {KEY: 2}]


@pytest.mark.parametrize("value", ["0", "-1", "three"])
def test_a_bad_repair_cap_is_refused(value: str) -> None:
    """A cap that is not a positive whole number stops the task from starting."""
    with pytest.raises(ValueError, match=REPAIR_MAX_ATTEMPTS_VARIABLE):
        TurnTaskSettings.from_environ({**ENVIRON, REPAIR_MAX_ATTEMPTS_VARIABLE: value})


def test_the_repair_cap_defaults_to_three() -> None:
    """Unset, the cloud cap matches local mode's default."""
    assert TurnTaskSettings.from_environ(ENVIRON).repair_max_attempts == 3
