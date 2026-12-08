from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnissiah.core.models import AgentId, Event, Wake

if TYPE_CHECKING:
    from collections.abc import Iterable


def coalesce(events: Iterable[Event]) -> list[Wake]:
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


class BudgetExceededError(Exception):
    pass


@dataclass(slots=True)
class DailyLedger:
    cap_micro_usd: int
    committed_micro_usd: int = 0

    def __post_init__(self) -> None:
        if self.cap_micro_usd < 0:
            msg = "cap must be non-negative"
            raise ValueError(msg)

    @property
    def remaining_micro_usd(self) -> int:
        return max(self.cap_micro_usd - self.committed_micro_usd, 0)

    def try_reserve(self, micro_usd: int) -> bool:
        if micro_usd < 0:
            msg = "reservation must be non-negative"
            raise ValueError(msg)
        if micro_usd > self.remaining_micro_usd:
            return False
        self.committed_micro_usd += micro_usd
        return True

    def settle(self, reserved_micro_usd: int, spent_micro_usd: int) -> None:
        if reserved_micro_usd < 0 or spent_micro_usd < 0:
            msg = "amounts must be non-negative"
            raise ValueError(msg)
        if reserved_micro_usd > self.committed_micro_usd:
            msg = "cannot settle more than was reserved"
            raise BudgetExceededError(msg)
        self.committed_micro_usd += spent_micro_usd - reserved_micro_usd
