"""Deciding whether an agent's new events start a turn, and starting it.

The router enqueues every event on the agent's own queue first, so an event is never
lost to a gate that says no: a turn that starts later drains everything waiting.

Traffic shaping holds a new burst for its debounce. The gate then schedules a due wake
for when the hold ends; a due wake starts the turn if the burst is still pending and the
hourly cap has room, and schedules itself again otherwise.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from omnissiah.core.traffic import (
    TrafficPolicy,
    hold_until,
    note_event,
    note_wake,
    rate_limited_until,
)
from omnissiah.core.turn import UNAVAILABLE_STATUSES

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from omnissiah.core.interfaces import Budget, KillSwitch
    from omnissiah.core.models import AgentId
    from omnissiah.core.registry import Sme
    from omnissiah.core.traffic import TrafficState, TrafficStore

UNREGISTERED = "unregistered"


class WakeOutcome(StrEnum):
    """What a wake request did."""

    STARTED = "started"
    RUNNING = "running"
    HELD = "held"
    KILLED = "killed"
    UNAVAILABLE = "unavailable"
    OVER_BUDGET = "over_budget"
    IDLE = "idle"
    NOT_DEPLOYED = "not_deployed"


@dataclass(frozen=True, slots=True)
class WakeResult:
    """What a wake request did, and until when a held wake waits.

    Attributes:
        outcome: What happened.
        hold_until: When a held wake is due, or None unless the outcome is `HELD`.
    """

    outcome: WakeOutcome
    hold_until: datetime | None = None


class TurnStarter(Protocol):
    """Starts a turn for an agent whose queue has events, if it should run."""

    async def wake(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Wake an agent whose queue just got events.

        Args:
            org_id: The org.
            agent_id: The agent.

        Returns:
            What the request did.
        """
        ...

    async def due(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Wake an agent whose held wake is due.

        Args:
            org_id: The org.
            agent_id: The agent.

        Returns:
            What the request did.
        """
        ...


class SmeLookup(Protocol):
    """Reads one SME from the registry, to see whether it may take a turn."""

    async def get(self, agent_id: AgentId) -> Sme:
        """Fetch one SME.

        Args:
            agent_id: The SME's agent ID.

        Returns:
            The SME.

        Raises:
            KeyError: If the registry has no such SME.
        """
        ...


async def unavailable(smes: SmeLookup, agent_id: AgentId) -> str | None:
    """Tell why an SME may not take a turn, if it may not.

    Args:
        smes: The SME registry.
        agent_id: The SME's agent ID.

    Returns:
        The SME's status if it is paused or retired, `UNREGISTERED` if the registry has
        no such SME, or None if it may take a turn.
    """
    try:
        sme = await smes.get(agent_id)
    except KeyError:
        return UNREGISTERED
    return sme.status.value if sme.status in UNAVAILABLE_STATUSES else None


class WakeScheduler(Protocol):
    """Delivers a due wake for an agent at a later time."""

    async def schedule(self, org_id: str, agent_id: AgentId, at: datetime) -> None:
        """Schedule a due wake.

        Args:
            org_id: The org.
            agent_id: The agent.
            at: When it is due.
        """
        ...


class LeaseProbe(Protocol):
    """Tells whether an agent holds its turn lease, which means a turn is running."""

    async def held(self, agent_id: AgentId) -> bool:
        """Tell whether an agent's lease is held and unexpired.

        Args:
            agent_id: The agent.

        Returns:
            Whether a turn holds it.
        """
        ...


class TurnLauncher(Protocol):
    """Launches one turn of an agent, which drains the agent's own queue."""

    async def launch(self, org_id: str, agent_id: AgentId) -> None:
        """Launch a turn.

        Args:
            org_id: The org.
            agent_id: The agent.
        """
        ...


@dataclass(frozen=True, slots=True)
class UndeployedRuntime:
    """A turn starter for an environment with no turn runtime deployed.

    Events wait on the agents' own queues until a runtime drains them.
    """

    async def wake(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Start nothing.

        Args:
            org_id: The org, unused.
            agent_id: The agent, unused.

        Returns:
            `NOT_DEPLOYED`.
        """
        del org_id, agent_id
        return WakeResult(WakeOutcome.NOT_DEPLOYED)

    async def due(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Start nothing.

        Args:
            org_id: The org, unused.
            agent_id: The agent, unused.

        Returns:
            `NOT_DEPLOYED`.
        """
        del org_id, agent_id
        return WakeResult(WakeOutcome.NOT_DEPLOYED)


@dataclass(frozen=True, slots=True)
class TurnGate:
    """Starts an agent's turn once the kill switch, SME, lease, budget and shaping allow it.

    Attributes:
        kill_switch: The global kill switch.
        smes: The SME registry, whose paused, retired and unregistered SMEs take no turns.
        leases: The agents' turn leases.
        budget: The global daily budget.
        traffic: Each agent's shaping state.
        launcher: What launches a turn.
        scheduler: What delivers held wakes when they are due.
        clock: The current time.
        policy: How each agent's wakes are shaped.
    """

    kill_switch: KillSwitch
    smes: SmeLookup
    leases: LeaseProbe
    budget: Budget
    traffic: TrafficStore
    launcher: TurnLauncher
    scheduler: WakeScheduler
    clock: Callable[[], datetime]
    policy: TrafficPolicy = field(default_factory=TrafficPolicy)

    async def wake(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Wake an agent whose queue just got events.

        An engaged kill switch, an SME that is paused, retired or unregistered, a running
        turn or a spent budget leave the events queued.
        Otherwise the event joins the agent's burst, and the turn starts now only if
        traffic shaping does not hold it; a held burst gets a due wake.

        Args:
            org_id: The org.
            agent_id: The agent.

        Returns:
            What the request did.
        """
        blocked = await self._blocked(agent_id)
        if blocked is not None:
            return blocked
        now = self.clock()
        state = note_event(await self.traffic.load(agent_id), now)
        until = hold_until(self.policy, state, now)
        if until > now:
            await self.traffic.save(agent_id, state)
            await self.scheduler.schedule(org_id, agent_id, until)
            return WakeResult(WakeOutcome.HELD, until)
        return await self._start(org_id, agent_id, state, now)

    async def due(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Wake an agent whose held wake is due.

        The burst's debounce has passed, so only the hourly cap can hold it further. A
        burst a turn already took leaves nothing to do.

        Args:
            org_id: The org.
            agent_id: The agent.

        Returns:
            What the request did.
        """
        blocked = await self._blocked(agent_id)
        if blocked is not None:
            return blocked
        now = self.clock()
        state = await self.traffic.load(agent_id)
        if state.burst_started_at is None:
            return WakeResult(WakeOutcome.IDLE)
        until = rate_limited_until(self.policy, state, now)
        if until > now:
            await self.scheduler.schedule(org_id, agent_id, until)
            return WakeResult(WakeOutcome.HELD, until)
        return await self._start(org_id, agent_id, state, now)

    async def _blocked(self, agent_id: AgentId) -> WakeResult | None:
        """Check the gates that leave events queued without shaping them.

        Args:
            agent_id: The agent.

        Returns:
            Why the agent may not start, or None when it may.
        """
        if await self.kill_switch.kill_switch() is not None:
            return WakeResult(WakeOutcome.KILLED)
        if await unavailable(self.smes, agent_id) is not None:
            return WakeResult(WakeOutcome.UNAVAILABLE)
        if await self.leases.held(agent_id):
            return WakeResult(WakeOutcome.RUNNING)
        if await self.budget.remaining_micro_usd() <= 0:
            return WakeResult(WakeOutcome.OVER_BUDGET)
        return None

    async def _start(
        self, org_id: str, agent_id: AgentId, state: TrafficState, now: datetime
    ) -> WakeResult:
        """Launch a turn and end the agent's burst.

        Args:
            org_id: The org.
            agent_id: The agent.
            state: The agent's shaping state.
            now: The current time.

        Returns:
            `STARTED`.
        """
        await self.launcher.launch(org_id, agent_id)
        await self.traffic.save(agent_id, note_wake(state, now))
        return WakeResult(WakeOutcome.STARTED)
