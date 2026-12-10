"""Tests for the turn gate that decides whether an agent's events start a turn."""

from __future__ import annotations

from datetime import timedelta

import pytest

from omnissiah.cloud.router.turns import TurnGate, UndeployedRuntime, WakeOutcome, WakeResult
from omnissiah.core.registry import SmeStatus
from omnissiah.core.traffic import TrafficPolicy, TrafficState
from tests.fakes import (
    InMemoryBudget,
    InMemoryKillSwitch,
    InMemoryRegistryStore,
    InMemoryTrafficStore,
    ManualClock,
)
from tests.router.support import (
    BUILDER,
    NOW,
    ORG,
    REVIEWER,
    FakeLauncher,
    FakeLeases,
    FakeScheduler,
    registered,
)

pytestmark = [pytest.mark.anyio, pytest.mark.component]

DEBOUNCE = timedelta(seconds=30)


class Rig:
    """A turn gate over in-memory seams.

    Attributes:
        clock: The clock.
        kill_switch: The kill switch.
        smes: The SME registry, holding the builder.
        leases: The leases.
        budget: The budget.
        traffic: The shaping state.
        launcher: The launcher.
        scheduler: The scheduler.
        gate: The gate.
    """

    def __init__(self, *, budget: int = 1_000_000, cap: int | None = 12) -> None:
        """Build the rig.

        Args:
            budget: The daily budget in micro-USD.
            cap: The hourly wake cap.
        """
        self.clock = ManualClock(NOW)
        self.kill_switch = InMemoryKillSwitch()
        self.smes = InMemoryRegistryStore()
        self.smes.smes[BUILDER] = registered(BUILDER)
        self.leases = FakeLeases()
        self.budget = InMemoryBudget(budget)
        self.traffic = InMemoryTrafficStore()
        self.launcher = FakeLauncher()
        self.scheduler = FakeScheduler()
        self.gate = TurnGate(
            kill_switch=self.kill_switch,
            smes=self.smes,
            leases=self.leases,
            budget=self.budget,
            traffic=self.traffic,
            launcher=self.launcher,
            scheduler=self.scheduler,
            clock=self.clock,
            policy=TrafficPolicy(debounce=DEBOUNCE, max_wakes_per_hour=cap),
        )


async def test_a_first_event_is_held_for_its_debounce_and_scheduled() -> None:
    """A first event is held for its debounce and a due wake is scheduled."""
    rig = Rig()

    result = await rig.gate.wake(ORG, BUILDER)

    assert result == WakeResult(WakeOutcome.HELD, NOW + DEBOUNCE)
    assert rig.scheduler.scheduled == [(ORG, BUILDER, NOW + DEBOUNCE)]
    assert rig.launcher.launched == []


async def test_a_due_wake_starts_the_turn_and_ends_the_burst() -> None:
    """A due wake starts the turn and ends the burst."""
    rig = Rig()
    await rig.gate.wake(ORG, BUILDER)
    rig.clock.advance(DEBOUNCE)

    result = await rig.gate.due(ORG, BUILDER)

    assert result.outcome is WakeOutcome.STARTED
    assert rig.launcher.launched == [(ORG, BUILDER)]
    state = await rig.traffic.load(BUILDER)
    assert state.burst_started_at is None
    assert state.recent_wakes == (NOW + DEBOUNCE,)


async def test_a_second_due_wake_for_a_taken_burst_is_idle() -> None:
    """A second due wake for a burst a turn already took does nothing."""
    rig = Rig()
    await rig.gate.wake(ORG, BUILDER)
    await rig.gate.wake(ORG, BUILDER)
    rig.clock.advance(DEBOUNCE)
    await rig.gate.due(ORG, BUILDER)

    result = await rig.gate.due(ORG, BUILDER)

    assert result.outcome is WakeOutcome.IDLE
    assert len(rig.launcher.launched) == 1


async def test_with_no_debounce_an_event_starts_the_turn_at_once() -> None:
    """With no debounce an event starts the turn at once."""
    rig = Rig()
    gate = TurnGate(
        kill_switch=rig.kill_switch,
        smes=rig.smes,
        leases=rig.leases,
        budget=rig.budget,
        traffic=rig.traffic,
        launcher=rig.launcher,
        scheduler=rig.scheduler,
        clock=rig.clock,
        policy=TrafficPolicy(debounce=timedelta(0)),
    )

    assert (await gate.wake(ORG, BUILDER)).outcome is WakeOutcome.STARTED
    assert rig.launcher.launched == [(ORG, BUILDER)]


async def test_a_full_hourly_cap_reschedules_a_due_wake() -> None:
    """A full hourly cap holds a due wake until the oldest wake leaves the hour."""
    rig = Rig(cap=1)
    await rig.traffic.save(
        BUILDER, TrafficState(burst_started_at=NOW, recent_wakes=(NOW - timedelta(minutes=10),))
    )

    result = await rig.gate.due(ORG, BUILDER)

    assert result == WakeResult(WakeOutcome.HELD, NOW + timedelta(minutes=50))
    assert rig.scheduler.scheduled == [(ORG, BUILDER, NOW + timedelta(minutes=50))]
    assert rig.launcher.launched == []


async def test_an_engaged_kill_switch_starts_nothing() -> None:
    """An engaged kill switch starts nothing and schedules nothing."""
    rig = Rig()
    await rig.kill_switch.engage_kill_switch("stop", NOW)

    assert (await rig.gate.wake(ORG, BUILDER)).outcome is WakeOutcome.KILLED
    assert (await rig.gate.due(ORG, BUILDER)).outcome is WakeOutcome.KILLED
    assert rig.scheduler.scheduled == []


@pytest.mark.parametrize("status", [SmeStatus.PAUSED, SmeStatus.RETIRED])
async def test_a_paused_or_retired_sme_takes_no_turn(status: SmeStatus) -> None:
    """A paused or retired SME's events stay queued and nothing is held or launched."""
    rig = Rig()
    rig.smes.smes[BUILDER] = registered(BUILDER, status)

    assert (await rig.gate.wake(ORG, BUILDER)).outcome is WakeOutcome.UNAVAILABLE
    assert (await rig.gate.due(ORG, BUILDER)).outcome is WakeOutcome.UNAVAILABLE
    assert rig.scheduler.scheduled == []
    assert rig.launcher.launched == []


async def test_an_unregistered_sme_takes_no_turn() -> None:
    """An agent the registry does not hold launches nothing."""
    rig = Rig()

    assert (await rig.gate.wake(ORG, REVIEWER)).outcome is WakeOutcome.UNAVAILABLE
    assert rig.launcher.launched == []


async def test_a_resumed_sme_takes_turns_again() -> None:
    """Once its SME is resumed, a held agent's due wake starts its turn."""
    rig = Rig()
    await rig.gate.wake(ORG, BUILDER)
    await rig.smes.set_status(BUILDER, SmeStatus.PAUSED)
    rig.clock.advance(DEBOUNCE)
    assert (await rig.gate.due(ORG, BUILDER)).outcome is WakeOutcome.UNAVAILABLE

    await rig.smes.set_status(BUILDER, SmeStatus.DORMANT)

    assert (await rig.gate.due(ORG, BUILDER)).outcome is WakeOutcome.STARTED
    assert rig.launcher.launched == [(ORG, BUILDER)]


async def test_a_running_turn_is_left_to_drain_its_queue() -> None:
    """A running turn is left to drain its own queue."""
    rig = Rig()
    rig.leases.holders.add(BUILDER)

    assert (await rig.gate.wake(ORG, BUILDER)).outcome is WakeOutcome.RUNNING
    assert rig.launcher.launched == []


async def test_a_spent_budget_starts_nothing() -> None:
    """A spent budget starts nothing."""
    rig = Rig(budget=0)

    assert (await rig.gate.wake(ORG, BUILDER)).outcome is WakeOutcome.OVER_BUDGET
    assert rig.launcher.launched == []


async def test_without_a_runtime_nothing_starts() -> None:
    """Without a runtime deployed nothing starts."""
    runtime = UndeployedRuntime()

    assert (await runtime.wake(ORG, BUILDER)).outcome is WakeOutcome.NOT_DEPLOYED
    assert (await runtime.due(ORG, BUILDER)).outcome is WakeOutcome.NOT_DEPLOYED
