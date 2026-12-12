"""Delivers events that arrive for a running SME into its turn, under the turn's lease.

The supervisor holds each running turn's lease here for as long as the turn runs, and the
runtime asks `take` for the SME's waiting events after every tool call and every result.
`take` moves them under the live lease with `SqliteLockQueue.absorb`, so the lease's end
decides their fate exactly as it decides the wake's: a completed turn drops them, and a
released, failed or expired lease returns them to the queue for the next wake.

Every failure falls back to queueing. With no turn held, after a lease is lost, once a
turn has taken `max_takes` batches, or when the queue cannot be read, `take` hands out
nothing and the events stay pending for the next claim.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol

from omnissiah.core import LeaseLostError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from omnissiah.core import AgentId, Lease, Wake

logger = logging.getLogger(__name__)

DEFAULT_MAX_TAKES: Final = 20


class Absorber(Protocol):
    """The part of `SqliteLockQueue` that moves pending events under a live lease."""

    async def absorb(self, lease: Lease) -> Wake | None:
        """Move the agent's claimable pending events under its live lease.

        Args:
            lease: The live lease.

        Returns:
            The events the lease did not already hold, or None.
        """
        ...


@dataclass(slots=True)
class _Held:
    """One running turn's lease and how many batches it has taken.

    Attributes:
        lease: Reads the turn's current lease.
        takes: Batches handed to the turn so far.
    """

    lease: Callable[[], Lease]
    takes: int = 0


class LeaseInbox:
    """A runtime `TurnInbox` backed by the lock queue and the supervisor's held leases."""

    def __init__(self, queue: Absorber, *, max_takes: int = DEFAULT_MAX_TAKES) -> None:
        """Create the inbox.

        Args:
            queue: The queue the supervisor claims from.
            max_takes: The most batches one turn takes; later events wait for a new wake.
        """
        self._queue = queue
        self._max_takes = max_takes
        self._held: dict[AgentId, _Held] = {}

    @contextmanager
    def hold(self, agent_id: AgentId, lease: Callable[[], Lease]) -> Generator[None]:
        """Let a running turn take its SME's waiting events while the block runs.

        Args:
            agent_id: The SME whose turn runs.
            lease: Reads the turn's current lease, renewals included.

        Yields:
            Nothing; events are taken only until the block exits.
        """
        held = _Held(lease)
        self._held[agent_id] = held
        try:
            yield
        finally:
            if self._held.get(agent_id) is held:
                del self._held[agent_id]

    async def take(self, agent_id: AgentId) -> Wake | None:
        """Take the events that arrived for a running SME since the last take.

        Args:
            agent_id: The SME whose turn is running.

        Returns:
            A wake carrying them, or None if none are waiting, no turn is held for the
            SME, it has taken its limit, or the queue failed; the events then stay queued.
        """
        held = self._held.get(agent_id)
        if held is None or held.takes >= self._max_takes:
            return None
        try:
            wake = await self._queue.absorb(held.lease())
        except LeaseLostError:
            logger.warning("lease lost; leaving events for the next wake")
            self._held.pop(agent_id, None)
            return None
        except Exception:
            logger.exception("taking events for a running turn failed; they stay queued")
            return None
        if wake is not None:
            held.takes += 1
            logger.info(
                "delivered events into a running turn",
                extra={
                    "agent_id": agent_id,
                    "event_ids": [event.event_id for event in wake.events],
                },
            )
        return wake
