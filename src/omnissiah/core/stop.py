"""A human's request to stop an agent: reading it off a wake and signalling a running turn.

Linear reports a press of its stop button as a `signal: stop` prompt, which the Linear
adapter turns into a `WakeReason.STOP` event. A stop reaches the agent two ways:

- The turn already running is cancelled. Whatever sees new events first, the poll loop
  in local mode, calls `StopBoard.notice` with them, and the turn runner waits on
  `StopBoard.stopped` while the runtime runs.
- The stop event's own wake, claimed later, drops every event at or before the last stop
  and runs nothing if none remain, so the stopped work is not picked up again.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING

from omnissiah.core.models import WakeReason

if TYPE_CHECKING:
    from collections.abc import Iterable

    from omnissiah.core.models import AgentId, Event, Wake

STOPPED_NOTE = "stopped: a human asked the agent to stop"


def after_last_stop(wake: Wake) -> Wake | None:
    """Drop a wake's events at or before its last stop.

    Args:
        wake: The wake, its events oldest first.

    Returns:
        The wake unchanged if it holds no stop, the wake with only the events after its
        last stop, or None if nothing came after it.
    """
    last = max(
        (index for index, event in enumerate(wake.events) if event.reason is WakeReason.STOP),
        default=None,
    )
    if last is None:
        return wake
    rest = wake.events[last + 1 :]
    return replace(wake, events=rest) if rest else None


class StopBoard:
    """An in-process `StopSignal`: stops noticed on new events end the waiting turns.

    A stop that arrives while no turn for its agent is waiting is not kept: its event's
    own wake carries it, and `after_last_stop` handles that wake when it is claimed.
    """

    def __init__(self) -> None:
        """Create a board with no turns waiting."""
        self._waiting: dict[AgentId, set[asyncio.Event]] = {}

    def request(self, agent_id: AgentId) -> bool:
        """Stop every turn of an agent that is waiting on the board.

        Args:
            agent_id: The agent to stop.

        Returns:
            Whether a running turn was signalled.
        """
        flags = self._waiting.get(agent_id, set())
        for flag in flags:
            flag.set()
        return bool(flags)

    def notice(self, events: Iterable[Event]) -> list[AgentId]:
        """Stop the running turn of every agent that a stop event is for.

        Args:
            events: New events, of any reason.

        Returns:
            The agents whose running turn was signalled, in event order.
        """
        return [
            event.agent_id
            for event in events
            if event.reason is WakeReason.STOP and self.request(event.agent_id)
        ]

    async def stopped(self, agent_id: AgentId) -> None:
        """Wait until a stop is requested for an agent after this call begins.

        Args:
            agent_id: The agent whose turn is running.
        """
        flag = asyncio.Event()
        flags = self._waiting.setdefault(agent_id, set())
        flags.add(flag)
        try:
            await flag.wait()
        finally:
            flags.discard(flag)
            if not flags:
                self._waiting.pop(agent_id, None)
