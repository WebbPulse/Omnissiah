"""Tests for the turn task loop: lease, answer the queue, give the lease back."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.cloud.router.aws import queue_name
from omnissiah.cloud.turn_task.inbox import AgentInbox
from omnissiah.cloud.turn_task.leases import DynamoLeases, lease_key
from omnissiah.cloud.turn_task.task import TaskOutcome, TurnTask
from omnissiah.core.models import TurnOutcome, TurnResult
from omnissiah.core.registry import SmeStatus
from omnissiah.core.scheduling import LeaseLostError
from tests.dynamodb_fakes import FakeDynamoDB
from tests.fakes import InMemoryKillSwitch, InMemoryRegistryStore, ManualClock
from tests.router.support import registered
from tests.turn_task.support import BUILDER, NOW, ORG, FakeQueue, event

if TYPE_CHECKING:
    from collections.abc import Callable

    from omnissiah.core.models import Lease, Wake

pytestmark = [pytest.mark.anyio, pytest.mark.component]

PREFIX = "omnissiah"
TTL = timedelta(minutes=10)


@dataclass
class ScriptedTurns:
    """A turn runner that records each wake and lease and answers as scripted.

    Attributes:
        outcome: What each turn ends as.
        during: Runs inside each turn, before it answers.
        wakes: The event IDs of each wake run.
        tokens: The lease token each turn saw.
    """

    outcome: TurnOutcome = TurnOutcome.COMPLETED
    during: Callable[[], None] | None = None
    wakes: list[list[str]] = field(default_factory=list[list[str]])
    tokens: list[str] = field(default_factory=list[str])

    async def __call__(self, wake: Wake, lease: Callable[[], Lease]) -> TurnResult:
        """Run one turn.

        Args:
            wake: The wake.
            lease: The current lease.

        Returns:
            The scripted result.
        """
        self.wakes.append([e.event_id for e in wake.events])
        self.tokens.append(lease().token)
        if self.during is not None:
            self.during()
        return TurnResult(BUILDER, self.outcome, None, 0)


class Rig:
    """A turn task over fake AWS clients.

    Attributes:
        clock: The clock.
        table: The lease table.
        queue: The agent's queue.
        leases: The leases.
        inbox: The inbox.
        turns: The turn runner.
        kill_switch: The kill switch.
        smes: The SME registry, holding the builder.
    """

    def __init__(self, turns: ScriptedTurns | None = None) -> None:
        """Build the rig.

        Args:
            turns: The turn runner.
        """
        self.clock = ManualClock(NOW)
        self.table = FakeDynamoDB()
        self.queue = FakeQueue(name=queue_name(PREFIX, ORG, BUILDER))
        self.leases = DynamoLeases(
            client=self.table, table="locks", org_id=ORG, clock=self.clock, ttl=TTL
        )
        self.inbox = AgentInbox(client=self.queue, prefix=PREFIX, org_id=ORG, agent_id=BUILDER)
        self.turns = turns or ScriptedTurns()
        self.kill_switch = InMemoryKillSwitch()
        self.smes = InMemoryRegistryStore()
        self.smes.smes[BUILDER] = registered(BUILDER)

    def task(self, *, renew_every: float = 120.0) -> TurnTask:
        """Build the task.

        Args:
            renew_every: How often it renews its lease.

        Returns:
            The task.
        """
        return TurnTask(
            agent_id=BUILDER,
            holder="task-a",
            leases=self.leases,
            inbox=self.inbox,
            turn=self.turns,
            kill_switch=self.kill_switch,
            smes=self.smes,
            renew_every=renew_every,
        )


async def test_an_empty_queue_is_idle_and_frees_the_lease() -> None:
    """With nothing waiting, no turn runs and the lease is given back."""
    rig = Rig()

    assert await rig.task().run() is TaskOutcome.IDLE
    assert rig.turns.wakes == []
    assert not await rig.leases.held(BUILDER)


async def test_a_held_lease_makes_the_task_busy() -> None:
    """Another turn holding the agent's lease means this task does nothing."""
    rig = Rig()
    rig.queue.put(event("e1"))
    await rig.leases.acquire(BUILDER, "task-other")

    assert await rig.task().run() is TaskOutcome.BUSY
    assert rig.turns.wakes == []
    assert len(rig.queue.messages) == 1


async def test_waiting_events_are_answered_in_one_turn_and_acknowledged() -> None:
    """The queue's events coalesce into one wake, run under the lease's token."""
    rig = Rig()
    first = rig.queue.put(event("e1"))
    second = rig.queue.put(event("e2"))

    assert await rig.task().run() is TaskOutcome.ANSWERED
    assert rig.turns.wakes == [["e1", "e2"]]
    assert rig.turns.tokens == ["1"]
    assert rig.queue.deleted == [first, second]
    assert not await rig.leases.held(BUILDER)


async def test_events_taken_mid_turn_are_acknowledged_with_the_turn() -> None:
    """What the runtime took from the queue during the turn is deleted after it."""
    rig = Rig()
    first = rig.queue.put(event("e1"))
    taken: list[str] = []

    async def take_mid_turn(wake: Wake, lease: Callable[[], Lease]) -> TurnResult:
        """Take an event that arrived mid-turn, as the runtime's inbox does.

        Args:
            wake: The wake.
            lease: The current lease.

        Returns:
            The result.
        """
        taken.append(rig.queue.put(event("e2")))
        await rig.inbox.take(BUILDER)
        return await rig.turns(wake, lease)

    task = rig.task()
    task.turn = take_mid_turn

    assert await task.run() is TaskOutcome.ANSWERED
    assert rig.turns.wakes == [["e1"]]
    assert rig.queue.deleted == [first, *taken]


async def test_a_turn_that_does_not_complete_leaves_its_events_queued() -> None:
    """A rate-limited turn acknowledges nothing, so its events are delivered again."""
    rig = Rig(ScriptedTurns(outcome=TurnOutcome.RATE_LIMITED))
    rig.queue.put(event("e1"))

    assert await rig.task().run() is TaskOutcome.FAILED
    assert rig.queue.deleted == []
    assert not await rig.leases.held(BUILDER)


async def test_an_event_that_arrives_during_the_turn_is_answered_before_exit() -> None:
    """The task re-checks the queue after giving its lease back and answers again."""
    rig = Rig()
    arrivals = [event("e2")]

    def arrive() -> None:
        """Enqueue the next arrival, as the router does while the lease is held."""
        if arrivals:
            rig.queue.put(arrivals.pop())

    rig.turns.during = arrive
    rig.queue.put(event("e1"))

    assert await rig.task().run() is TaskOutcome.ANSWERED
    assert rig.turns.wakes == [["e1"], ["e2"]]


async def test_an_engaged_kill_switch_runs_no_turn_and_leaves_events_queued() -> None:
    """With the kill switch engaged the task takes no turn and acknowledges nothing."""
    rig = Rig()
    rig.queue.put(event("e1"))
    await rig.kill_switch.engage_kill_switch("stop", NOW)

    assert await rig.task().run() is TaskOutcome.KILLED
    assert rig.turns.wakes == []
    assert rig.queue.deleted == []
    assert len(rig.queue.messages) == 1
    assert not await rig.leases.held(BUILDER)


async def test_a_kill_switch_engaged_mid_task_stops_the_next_turn() -> None:
    """A switch engaged during one turn stops the task before it answers the next event."""
    rig = Rig()
    first = rig.queue.put(event("e1"))

    async def engage_and_arrive(wake: Wake, lease: Callable[[], Lease]) -> TurnResult:
        """Engage the switch and enqueue another event while the turn runs.

        Args:
            wake: The wake.
            lease: The current lease.

        Returns:
            The scripted result.
        """
        await rig.kill_switch.engage_kill_switch("stop", NOW)
        rig.queue.put(event("e2"))
        return await rig.turns(wake, lease)

    task = rig.task()
    task.turn = engage_and_arrive

    assert await task.run() is TaskOutcome.KILLED
    assert rig.turns.wakes == [["e1"]]
    assert rig.queue.deleted == [first]
    assert not await rig.leases.held(BUILDER)


@pytest.mark.parametrize("status", [SmeStatus.PAUSED, SmeStatus.RETIRED])
async def test_a_paused_or_retired_sme_takes_no_turn(status: SmeStatus) -> None:
    """A paused or retired SME's events stay queued for when it is resumed or revived."""
    rig = Rig()
    rig.smes.smes[BUILDER] = registered(BUILDER, status)
    rig.queue.put(event("e1"))

    assert await rig.task().run() is TaskOutcome.UNAVAILABLE
    assert rig.turns.wakes == []
    assert rig.queue.deleted == []
    assert not await rig.leases.held(BUILDER)


async def test_an_unregistered_sme_takes_no_turn() -> None:
    """An agent the registry does not hold runs no turn."""
    rig = Rig()
    rig.smes.smes.clear()
    rig.queue.put(event("e1"))

    assert await rig.task().run() is TaskOutcome.UNAVAILABLE
    assert rig.turns.wakes == []


async def test_a_turn_that_loses_its_fence_leaves_its_events_queued() -> None:
    """A fenced write refused mid-turn abandons the turn without acknowledging it."""
    rig = Rig()

    def superseded() -> None:
        """Refuse the turn's session write, as the fenced store does.

        Raises:
            LeaseLostError: Always.
        """
        raise LeaseLostError(BUILDER)

    rig.turns.during = superseded
    rig.queue.put(event("e1"))

    assert await rig.task().run() is TaskOutcome.FAILED
    assert rig.queue.deleted == []


async def test_a_lease_lost_mid_turn_cancels_the_turn() -> None:
    """When renewal finds another lease, the turn is cancelled and nothing acknowledged."""
    rig = Rig()
    rig.queue.put(event("e1"))
    started = asyncio.Event()

    async def slow(wake: Wake, lease: Callable[[], Lease]) -> TurnResult:  # noqa: ARG001
        """Run until cancelled, after the lease is taken from under the task.

        Args:
            wake: The wake.
            lease: The current lease.

        Returns:
            Never.
        """
        item = rig.table.tables["locks"][(f"queue#{ORG}", lease_key(BUILDER))]
        item["holder"] = {"S": "task-other"}
        item["fence"] = {"N": "99"}
        started.set()
        await asyncio.sleep(60)
        return TurnResult(BUILDER, TurnOutcome.COMPLETED, None, 0)

    task = rig.task(renew_every=0)
    task.turn = slow

    assert await task.run() is TaskOutcome.FAILED
    assert started.is_set()
    assert rig.queue.deleted == []
    assert await rig.leases.held(BUILDER)


async def test_renewal_keeps_the_token_while_a_long_turn_runs() -> None:
    """A turn that outlasts a renewal interval keeps its lease and its token."""
    rig = Rig()
    rig.queue.put(event("e1"))
    tokens: list[str] = []

    async def long(wake: Wake, lease: Callable[[], Lease]) -> TurnResult:  # noqa: ARG001
        """Run across several renewals.

        Args:
            wake: The wake.
            lease: The current lease.

        Returns:
            A completed result.
        """
        for _ in range(3):
            await asyncio.sleep(0)
            tokens.append(lease().token)
        return TurnResult(BUILDER, TurnOutcome.COMPLETED, None, 0)

    task = rig.task(renew_every=0)
    task.turn = long

    assert await task.run() is TaskOutcome.ANSWERED
    assert tokens == ["1", "1", "1"]
