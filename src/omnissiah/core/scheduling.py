"""Pure scheduling logic: batching events into wakes and tracking daily spend."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnissiah.core.events import prefer
from omnissiah.core.models import ActorKind, AgentId, Event, Wake, WakeReason
from omnissiah.core.rewake import DEFAULT_REWAKE_SOURCE

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable
    from datetime import datetime


def event_order(event: Event) -> tuple[datetime, str, str]:
    """Give the sort key that orders a wake's events.

    Events sort by upstream time, so each source's events keep that source's order; ties
    break on source, then idempotency key, so the order never depends on arrival.

    Args:
        event: The event.

    Returns:
        The event's time, source and idempotency key.
    """
    return (event.occurred_at, event.source, event.event_id)


def coalesce(events: Iterable[Event]) -> list[Wake]:
    """Batch events into one wake per agent, delivering each change once.

    Events that arrive together, such as one poll page or one drained batch of queue
    messages, become a single wake for each agent. Events with the same agent and
    idempotency key are one change seen twice, for example by a poll and a webhook, and
    only one is kept: the first, unless a later one has a more specific reason, as
    `omnissiah.core.events.prefer` decides. Each wake's events are sorted by
    `event_order`, and the wakes by their earliest event, then agent ID.

    Args:
        events: The events to batch.

    Returns:
        One wake for each agent that has at least one event.
    """
    grouped: defaultdict[AgentId, dict[str, Event]] = defaultdict(dict)
    for event in events:
        by_key = grouped[event.agent_id]
        kept = by_key.get(event.event_id)
        by_key[event.event_id] = event if kept is None else prefer(kept, event)
    wakes = [
        Wake(agent_id=agent_id, events=tuple(sorted(by_key.values(), key=event_order)))
        for agent_id, by_key in grouped.items()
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


def is_rewake_only(wake: Wake) -> bool:
    """Report whether a wake holds nothing but timed re-wakes.

    Args:
        wake: The wake.

    Returns:
        True if every event in the wake is a `timed_rewake`.
    """
    return wake.reasons == frozenset({WakeReason.TIMED_REWAKE})


def is_default_rewake_only(wake: Wake) -> bool:
    """Report whether a wake holds nothing but default re-wakes.

    Args:
        wake: The wake.

    Returns:
        True if every event in the wake is a `timed_rewake` from `DEFAULT_REWAKE_SOURCE`.
    """
    return is_rewake_only(wake) and wake.sources == frozenset({DEFAULT_REWAKE_SOURCE})


def is_due(event: Event, now: datetime) -> bool:
    """Report whether an event may be handed to a turn now.

    A timed re-wake's `occurred_at` is its due time, so it is due only once that time has
    come. Every other event is due as soon as it is claimable.

    Args:
        event: The event.
        now: The current time.

    Returns:
        False for a `timed_rewake` whose due time is still ahead, otherwise True.
    """
    return event.reason is not WakeReason.TIMED_REWAKE or event.occurred_at <= now


def split_due(wake: Wake, now: datetime) -> tuple[Wake | None, Wake | None]:
    """Split a claimable wake into the events due now and the re-wakes not yet due.

    A re-wake merged into an upstream wake must not be delivered with it before its due
    time: a queue hands the turn the first part and keeps the second pending until its
    earliest due time.

    Args:
        wake: The wake about to be claimed.
        now: The current time.

    Returns:
        The wake of the events due now, or None if there are none, and the wake of the
        re-wakes still ahead, or None if there are none.
    """
    due = tuple(event for event in wake.events if is_due(event, now))
    early = tuple(event for event in wake.events if not is_due(event, now))
    return (
        Wake(wake.agent_id, due) if due else None,
        Wake(wake.agent_id, early) if early else None,
    )


def is_human_review(event: Event) -> bool:
    """Report whether an event is a review a person submitted on a pull request.

    Args:
        event: The event.

    Returns:
        True for a `pr_review` whose actor is a human, not a bot or App.
    """
    return (
        event.reason is WakeReason.PR_REVIEW
        and event.actor is not None
        and event.actor.kind is ActorKind.HUMAN
    )


def carries_human_review(wake: Wake) -> bool:
    """Report whether a wake holds a review a person submitted.

    Args:
        wake: The wake.

    Returns:
        True if any of its events is a human review.
    """
    return any(is_human_review(event) for event in wake.events)


def _merged_rewakes(
    pending: Wake, pending_at: datetime, incoming: Wake, incoming_at: datetime
) -> datetime:
    """Choose when two merged re-wakes become claimable.

    Args:
        pending: The agent's pending re-wake.
        pending_at: When the pending re-wake becomes claimable.
        incoming: The re-wake being merged into it.
        incoming_at: When the incoming re-wake asked to become claimable.

    Returns:
        The agent's own request over a default, otherwise the earlier time.
    """
    pending_default = is_default_rewake_only(pending)
    incoming_default = is_default_rewake_only(incoming)
    if pending_default and not incoming_default:
        return incoming_at
    if incoming_default and not pending_default:
        return pending_at
    return min(pending_at, incoming_at)


def merged_not_before(
    pending: Wake, pending_at: datetime, incoming: Wake, incoming_at: datetime
) -> datetime:
    """Choose when a merged wake becomes claimable.

    A human review is answered promptly, so when either wake holds one the earlier time
    wins and everything else rides along with it. A re-wake only guarantees the agent
    wakes by its due time, so it never holds back upstream events: merged with them, the
    wake is claimable at their time, and the claim leaves a re-wake not yet due pending
    until its due time, as `split_due` decides. Between wakes that carry
    upstream events the later time wins, which lets traffic shaping push a burst back.
    Between a default re-wake and one the agent asked for, the agent's request wins, so a
    default never pulls it earlier. Between two re-wakes otherwise the earlier wins, so
    the sooner request is honoured.

    Args:
        pending: The agent's pending wake.
        pending_at: When the pending wake becomes claimable.
        incoming: The wake being merged into it.
        incoming_at: When the incoming wake asked to become claimable.

    Returns:
        The merged wake's claimable time.
    """
    if carries_human_review(pending) or carries_human_review(incoming):
        return min(pending_at, incoming_at)
    pending_rewake = is_rewake_only(pending)
    incoming_rewake = is_rewake_only(incoming)
    if pending_rewake and incoming_rewake:
        return _merged_rewakes(pending, pending_at, incoming, incoming_at)
    if pending_rewake:
        return incoming_at
    if incoming_rewake:
        return pending_at
    return max(pending_at, incoming_at)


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
