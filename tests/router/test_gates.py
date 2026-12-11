"""Tests for the router's per-org turn gates and their DynamoDB-backed state."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.registry_store import DynamoRegistry
from omnissiah.cloud.router.entrypoint import turn_starter
from omnissiah.cloud.router.gates import (
    TRAFFIC_RETENTION,
    DynamoTrafficStore,
    OrgTurnGates,
    UnmeteredBudget,
    decode_traffic,
    encode_traffic,
    parse_org_ids,
    traffic_key,
)
from omnissiah.cloud.router.turns import UndeployedRuntime, WakeOutcome, WakeResult
from omnissiah.core.models import Reservation
from omnissiah.core.registry import ChangeKind, SmeChange, SmeStatus
from omnissiah.core.traffic import TrafficState
from tests.dynamodb_fakes import FakeDynamoDB
from tests.router.support import FakeScheduler, registered
from tests.turn_task.support import BUILDER, NOW, ORG, FakeEcs

if TYPE_CHECKING:
    from omnissiah.core.models import AgentId

pytestmark = [pytest.mark.anyio, pytest.mark.unit]

LOCKS = "omnissiah-locks"
REGISTRY = "omnissiah-registry"
ENVIRON = {
    "TURN_ORG_IDS": f"{ORG}, other",
    "LOCK_TABLE": LOCKS,
    "REGISTRY_TABLE": REGISTRY,
    "TURN_CLUSTER": "omnissiah-turn",
    "TURN_TASK_FAMILY": "omnissiah-turn",
    "TURN_CONTAINER": "turn",
    "TURN_ROLE_PREFIX": "arn:aws:iam::123456789012:role/omnissiah-turn-org-",
    "TURN_SUBNETS": "subnet-a",
    "TURN_SECURITY_GROUP": "sg-1",
}
STATE = TrafficState(
    burst_started_at=NOW,
    recent_wakes=(NOW - timedelta(minutes=5), NOW),
    last_capped_at=NOW - timedelta(hours=1),
)


async def seeded(*org_ids: str) -> FakeDynamoDB:
    """Register the builder SME in each org's registry partition, as a sync does.

    Args:
        org_ids: The orgs.

    Returns:
        The DynamoDB holding the registry table.
    """
    dynamodb = FakeDynamoDB()
    for org_id in org_ids:
        await DynamoRegistry(dynamodb, REGISTRY, org_id=org_id).apply(
            [SmeChange(kind=ChangeKind.CREATED, after=registered(BUILDER))]
        )
    return dynamodb


class Recorder:
    """A `TurnStarter` that records what reached it."""

    def __init__(self) -> None:
        """Start with nothing recorded."""
        self.calls: list[tuple[str, str, AgentId]] = []

    async def wake(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Record a wake.

        Args:
            org_id: The org.
            agent_id: The agent.

        Returns:
            A started result.
        """
        self.calls.append(("wake", org_id, agent_id))
        return WakeResult(WakeOutcome.STARTED)

    async def due(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Record a due wake.

        Args:
            org_id: The org.
            agent_id: The agent.

        Returns:
            A started result.
        """
        self.calls.append(("due", org_id, agent_id))
        return WakeResult(WakeOutcome.STARTED)


def test_org_ids_are_split_trimmed_and_deduplicated() -> None:
    """The router reads its turn orgs from a comma-separated variable."""
    assert parse_org_ids(" acme, other ,,acme") == frozenset({"acme", "other"})
    assert parse_org_ids("") == frozenset()


def test_traffic_state_round_trips() -> None:
    """What shaping remembers is read back exactly as it was written."""
    assert decode_traffic(encode_traffic(STATE)) == STATE
    assert decode_traffic(encode_traffic(TrafficState())) == TrafficState()


@pytest.mark.parametrize("text", ["not json", "[]", '{"version": 99}', '{"version": 1}'])
def test_unreadable_traffic_state_is_refused(text: str) -> None:
    """A corrupt or unknown item is an error, not a silently fresh state."""
    with pytest.raises((TypeError, ValueError)):
        decode_traffic(text)


async def test_traffic_is_kept_per_agent_in_the_orgs_lock_partition() -> None:
    """State is saved under the org's queue partition and expires after a day."""
    dynamodb = FakeDynamoDB()
    store = DynamoTrafficStore(dynamodb, LOCKS, ORG, lambda: NOW)

    assert await store.load(BUILDER) == TrafficState()
    await store.save(BUILDER, STATE)

    assert await store.load(BUILDER) == STATE
    item = dynamodb.tables[LOCKS][(f"queue#{ORG}", traffic_key(BUILDER))]
    assert item["expires_at"] == {"N": str(int((NOW + TRAFFIC_RETENTION).timestamp()))}
    other = DynamoTrafficStore(dynamodb, LOCKS, "other", lambda: NOW)
    assert await other.load(BUILDER) == TrafficState()


async def test_a_failed_traffic_write_is_a_store_error() -> None:
    """A DynamoDB failure surfaces as the router's store error."""
    store = DynamoTrafficStore(
        FakeDynamoDB(put_error="ThrottlingException"), LOCKS, ORG, lambda: NOW
    )

    with pytest.raises(StoreError, match=traffic_key(BUILDER)):
        await store.save(BUILDER, STATE)


async def test_the_unmetered_budget_always_has_room() -> None:
    """Until the cloud has a spend ledger, the budget gate always passes."""
    budget = UnmeteredBudget()

    reservation = await budget.reserve(BUILDER, 5_000_000)

    assert isinstance(reservation, Reservation)
    assert (reservation.agent_id, reservation.micro_usd) == (BUILDER, 5_000_000)
    await budget.settle(reservation, 7_000_000)
    assert await budget.remaining_micro_usd() > 0


async def test_each_org_has_its_own_gate_built_once() -> None:
    """Wakes reach their own org's gate, built on first use and then reused."""
    built: list[str] = []
    recorders: dict[str, Recorder] = {}

    def gate(org_id: str) -> Recorder:
        built.append(org_id)
        return recorders.setdefault(org_id, Recorder())

    gates = OrgTurnGates.of([ORG, "other"], gate)

    await gates.wake(ORG, BUILDER)
    await gates.due(ORG, BUILDER)
    await gates.wake("other", BUILDER)

    assert built == [ORG, "other"]
    assert recorders[ORG].calls == [("wake", ORG, BUILDER), ("due", ORG, BUILDER)]


async def test_an_org_that_may_not_run_turns_is_not_deployed() -> None:
    """A wake for an org outside the list starts nothing."""
    gates = OrgTurnGates.of([ORG], lambda _: Recorder())

    assert (await gates.wake("stranger", BUILDER)).outcome is WakeOutcome.NOT_DEPLOYED
    assert (await gates.due("stranger", BUILDER)).outcome is WakeOutcome.NOT_DEPLOYED


def test_no_turn_orgs_means_no_turns() -> None:
    """Until Terraform names an org, the router starts no turns."""
    starter = turn_starter(
        {"TURN_ORG_IDS": ""}, ecs=FakeEcs(), dynamodb=FakeDynamoDB(), scheduler=FakeScheduler()
    )

    assert isinstance(starter, UndeployedRuntime)


async def test_a_wake_is_held_then_launches_a_fargate_task_when_due() -> None:
    """A burst's first event is debounced, and its due wake runs one turn task."""
    ecs = FakeEcs()
    scheduler = FakeScheduler()
    starter = turn_starter(ENVIRON, ecs=ecs, dynamodb=await seeded(ORG), scheduler=scheduler)

    held = await starter.wake(ORG, BUILDER)
    started = await starter.due(ORG, BUILDER)

    assert held.outcome is WakeOutcome.HELD
    assert [(org, agent) for org, agent, _ in scheduler.scheduled] == [(ORG, BUILDER)]
    assert started.outcome is WakeOutcome.STARTED
    assert len(ecs.calls) == 1


async def test_an_engaged_kill_switch_stops_the_orgs_turns() -> None:
    """The router reads each org's kill switch from the registry table."""
    dynamodb = await seeded(ORG, "other")
    await DynamoRegistry(dynamodb, REGISTRY, org_id=ORG).engage_kill_switch("stop", NOW)
    ecs = FakeEcs()
    starter = turn_starter(ENVIRON, ecs=ecs, dynamodb=dynamodb, scheduler=FakeScheduler())

    assert (await starter.wake(ORG, BUILDER)).outcome is WakeOutcome.KILLED
    assert (await starter.wake("other", BUILDER)).outcome is WakeOutcome.HELD
    assert ecs.calls == []


async def test_a_released_kill_switch_lets_turns_start_again() -> None:
    """Releasing the switch in the registry table lets the next wake through."""
    dynamodb = await seeded(ORG)
    registry = DynamoRegistry(dynamodb, REGISTRY, org_id=ORG)
    await registry.engage_kill_switch("stop", NOW)
    starter = turn_starter(ENVIRON, ecs=FakeEcs(), dynamodb=dynamodb, scheduler=FakeScheduler())
    assert (await starter.wake(ORG, BUILDER)).outcome is WakeOutcome.KILLED

    await registry.release_kill_switch()

    assert (await starter.wake(ORG, BUILDER)).outcome is WakeOutcome.HELD


async def test_a_paused_sme_takes_no_turns() -> None:
    """The router reads each SME's status from the registry table and skips a paused one."""
    dynamodb = await seeded(ORG, "other")
    await DynamoRegistry(dynamodb, REGISTRY, org_id=ORG).set_status(BUILDER, SmeStatus.PAUSED)
    ecs = FakeEcs()
    starter = turn_starter(ENVIRON, ecs=ecs, dynamodb=dynamodb, scheduler=FakeScheduler())

    assert (await starter.wake(ORG, BUILDER)).outcome is WakeOutcome.UNAVAILABLE
    assert (await starter.due(ORG, BUILDER)).outcome is WakeOutcome.UNAVAILABLE
    assert (await starter.wake("other", BUILDER)).outcome is WakeOutcome.HELD
    assert ecs.calls == []


async def test_an_sme_missing_from_the_registry_takes_no_turns() -> None:
    """Until a sync registers an SME, its wakes launch nothing."""
    ecs = FakeEcs()
    starter = turn_starter(ENVIRON, ecs=ecs, dynamodb=FakeDynamoDB(), scheduler=FakeScheduler())

    assert (await starter.wake(ORG, BUILDER)).outcome is WakeOutcome.UNAVAILABLE
    assert ecs.calls == []


async def test_an_org_outside_the_list_starts_nothing() -> None:
    """Only the orgs Terraform lists have turn roles, so no other org launches."""
    ecs = FakeEcs()
    starter = turn_starter(ENVIRON, ecs=ecs, dynamodb=FakeDynamoDB(), scheduler=FakeScheduler())

    assert (await starter.wake("stranger", BUILDER)).outcome is WakeOutcome.NOT_DEPLOYED
    assert ecs.calls == []
