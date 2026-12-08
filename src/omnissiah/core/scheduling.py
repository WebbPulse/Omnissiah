"""Pure scheduling logic: coalescing events into wakes and tracking daily spend."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnissiah.core.models import AgentId, Event, Wake

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable


def coalesce(events: Iterable[Event]) -> list[Wake]:
    """Group events into one wake per agent.

    Duplicate event IDs for the same agent keep only the first occurrence. Each wake's
    events are sorted by time, then ID, and the wakes are sorted by their earliest event,
    then agent ID.

    Args:
        events: The events to group.

    Returns:
        One wake for each agent that has at least one event.
    """
    grouped: defaultdict[AgentId, dict[str, Event]] = defaultdict(dict)
    for event in events:
        grouped[event.agent_id].setdefault(event.event_id, event)
    wakes = [
        Wake(
            agent_id=agent_id,
            events=tuple(sorted(by_id.values(), key=lambda e: (e.occurred_at, e.event_id))),
        )
        for agent_id, by_id in grouped.items()
    ]
    return sorted(wakes, key=lambda wake: (wake.earliest, wake.agent_id))


def merge_wakes(first: Wake, second: Wake) -> Wake:
    """Combine two wakes for the same agent into one.

    Args:
        first: A pending wake.
        second: A wake for the same agent that arrived later.

    Returns:
        One wake holding both wakes' events, deduplicated and ordered as `coalesce` does.

    Raises:
        ValueError: If the wakes are for different agents.
    """
    if first.agent_id != second.agent_id:
        msg = "cannot merge wakes for different agents"
        raise ValueError(msg)
    return coalesce((*first.events, *second.events))[0]


def drop_own_events(events: Iterable[Event], own_actor_ids: Collection[str]) -> list[Event]:
    """Drop events that an agent's own app actors caused, so agents never wake themselves.

    Args:
        events: The events to filter.
        own_actor_ids: The actor IDs that Omnissiah acts as on each tracker and forge.

    Returns:
        The events with no actor, or with an actor outside `own_actor_ids`, in order.
    """
    return [
        event
        for event in events
        if event.actor is None or event.actor.actor_id not in own_actor_ids
    ]


class LeaseLostError(Exception):
    """Raised when a lease has expired or been reclaimed by another holder."""


class BudgetExceededError(Exception):
    """Raised when a settlement claims more than the ledger has committed."""


@dataclass(slots=True)
class DailyLedger:
    """A daily spending cap with reservations committed against it.

    Attributes:
        cap_micro_usd: The daily cap, in millionths of a US dollar.
        committed_micro_usd: The amount reserved or spent so far, in millionths of a US
            dollar.
    """

    cap_micro_usd: int
    committed_micro_usd: int = 0

    def __post_init__(self) -> None:
        """Validate the cap.

        Raises:
            ValueError: If the cap is negative.
        """
        if self.cap_micro_usd < 0:
            msg = "cap must be non-negative"
            raise ValueError(msg)

    @property
    def remaining_micro_usd(self) -> int:
        """The amount still available under the cap, never below zero."""
        return max(self.cap_micro_usd - self.committed_micro_usd, 0)

    def try_reserve(self, micro_usd: int) -> bool:
        """Reserve an amount if it fits under the cap.

        Args:
            micro_usd: The amount to reserve, in millionths of a US dollar.

        Returns:
            True if the amount was committed, False if it exceeds what remains.

        Raises:
            ValueError: If the amount is negative.
        """
        if micro_usd < 0:
            msg = "reservation must be non-negative"
            raise ValueError(msg)
        if micro_usd > self.remaining_micro_usd:
            return False
        self.committed_micro_usd += micro_usd
        return True

    def settle(self, reserved_micro_usd: int, spent_micro_usd: int) -> None:
        """Replace a reservation with the amount actually spent.

        The spent amount is not checked against the cap, so spending more than was
        reserved can push the committed total past it.

        Args:
            reserved_micro_usd: The amount that was reserved, in millionths of a US dollar.
            spent_micro_usd: The amount actually spent, in millionths of a US dollar.

        Raises:
            ValueError: If either amount is negative.
            BudgetExceededError: If the reserved amount exceeds the committed total.
        """
        if reserved_micro_usd < 0 or spent_micro_usd < 0:
            msg = "amounts must be non-negative"
            raise ValueError(msg)
        if reserved_micro_usd > self.committed_micro_usd:
            msg = "cannot settle more than was reserved"
            raise BudgetExceededError(msg)
        self.committed_micro_usd += spent_micro_usd - reserved_micro_usd
