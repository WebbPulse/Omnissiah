"""Summonses: a person calling the agent to an issue from anywhere in the tracker.

Decision (Tyler, 2026-12-09), the engagement model: a scope must be opted in, nothing
wakes because an issue entered a scope, and delegating an issue to the agent, assigning
it to the agent or @mentioning the agent summons it anywhere in the tracker.

A tracker adapter reports each summons as a `Summons`, carrying the whole issue so that
routing can test it against every scope. `route_summons` turns it into one `Event` for one
SME: the first scope SME whose scope holds the issue, or the ad-hoc SME,
`ADHOC_AGENT_ID`, when none does. Assignment has no wake reason of its own: it wakes the
SME as a `delegation`, keyed apart from a delegation's agent session.

A `SummonsLedger` remembers which issues each SME was summoned to, so its tools may act on
them and its pollers keep watching them after the turn that answered the summons.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from omnissiah.core.events import event_key
from omnissiah.core.models import Event, WakeReason
from omnissiah.core.registry import ADHOC_AGENT_ID

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence
    from datetime import datetime

    from omnissiah.core.models import Actor, AgentId, Issue, IssueKey, Scope

ASSIGNMENT_KEY_PART = "assigned"


class SummonsKind(StrEnum):
    """How a person summoned the agent.

    Attributes:
        DELEGATION: The issue was delegated to the agent.
        ASSIGNMENT: The issue was assigned to the agent.
        MENTION: The agent was @mentioned in a comment on the issue.
    """

    DELEGATION = "delegation"
    ASSIGNMENT = "assignment"
    MENTION = "mention"


SUMMONS_REASONS: Mapping[SummonsKind, WakeReason] = {
    SummonsKind.DELEGATION: WakeReason.DELEGATION,
    SummonsKind.ASSIGNMENT: WakeReason.DELEGATION,
    SummonsKind.MENTION: WakeReason.MENTION,
}


@dataclass(frozen=True, slots=True)
class Summons:
    """One summons of the agent to an issue, as a tracker adapter reports it.

    Attributes:
        kind: How the agent was summoned.
        issue: The issue the agent was summoned to, as the tracker holds it now.
        upstream_id: The upstream identifier of the summoning change: the agent session
            ID for a delegation, the comment ID for a mention, and for an assignment an
            identifier of that one assignment, such as its activity ID or the issue's
            `updated_at` at the change.
        occurred_at: When the summons happened upstream. Must be timezone-aware.
        source: The upstream stream it came from, named as on `Event.source`.
        actor: Who summoned the agent, if known.
        subject: What the summons is about, or an empty string for the issue's title.
        agent_session_id: The tracker agent session the summons opened or belongs to,
            if any.
    """

    kind: SummonsKind
    issue: Issue
    upstream_id: str
    occurred_at: datetime
    source: str
    actor: Actor | None = None
    subject: str = ""
    agent_session_id: str | None = None

    def __post_init__(self) -> None:
        """Validate the summons.

        Raises:
            ValueError: If `upstream_id` or `source` is empty, or `occurred_at` is naive.
        """
        if not self.upstream_id:
            msg = "a summons needs its upstream identifier"
            raise ValueError(msg)
        if not self.source:
            msg = "a summons needs a source"
            raise ValueError(msg)
        if self.occurred_at.tzinfo is None:
            msg = "a summons needs a timezone-aware occurred_at"
            raise ValueError(msg)

    @property
    def reason(self) -> WakeReason:
        """The reason the summons wakes an SME with."""
        return SUMMONS_REASONS[self.kind]

    @property
    def key_parts(self) -> tuple[str, ...]:
        """The upstream identifiers the summons' idempotency key is derived from.

        A delegation and a mention use the existing recipes, so a summons and an event an
        adapter already emits for the same change share a key. An assignment is keyed by
        the issue and the assignment, apart from every agent session.
        """
        if self.kind is SummonsKind.ASSIGNMENT:
            return (ASSIGNMENT_KEY_PART, self.issue.key, self.upstream_id)
        return (self.upstream_id,)


type SummonsRouter = Callable[[Summons], Awaitable[Event]]


def summons_event(summons: Summons, agent_id: AgentId) -> Event:
    """Build the event a summons wakes one SME with.

    Args:
        summons: The summons.
        agent_id: The SME it wakes.

    Returns:
        The event, keyed by `event_key` from the summons' upstream identifiers alone.
    """
    return Event(
        event_id=event_key(summons.reason, summons.source, *summons.key_parts),
        agent_id=agent_id,
        reason=summons.reason,
        occurred_at=summons.occurred_at,
        subject=summons.subject or summons.issue.title,
        actor=summons.actor,
        issue=summons.issue.key,
        agent_session_id=summons.agent_session_id,
        source=summons.source,
    )


def summons_owner(issue: Issue, owners: Sequence[tuple[AgentId, Scope]]) -> AgentId:
    """Pick the SME a summons on an issue wakes.

    Args:
        issue: The issue the agent was summoned to.
        owners: Each enabled scope SME with the issues it owns, most specific first.

    Returns:
        The first SME whose scope holds the issue, or `ADHOC_AGENT_ID` if none does.
    """
    for agent_id, scope in owners:
        if scope.contains(issue):
            return agent_id
    return ADHOC_AGENT_ID


def route_summons(summons: Summons, owners: Sequence[tuple[AgentId, Scope]]) -> Event:
    """Route a summons to the one SME it wakes.

    Args:
        summons: The summons.
        owners: Each enabled scope SME with the issues it owns, most specific first.

    Returns:
        The event for the owning scope SME, or for the ad-hoc SME when the issue sits
        outside every enabled scope.
    """
    return summons_event(summons, summons_owner(summons.issue, owners))


def without_scope_entries(events: Iterable[Event]) -> tuple[Event, ...]:
    """Drop the events that only say an issue entered a scope, which wake nothing.

    Args:
        events: The events, in order.

    Returns:
        The other events, in the same order.
    """
    return tuple(event for event in events if event.reason is not WakeReason.ISSUE_ENTERED_SCOPE)


class Reroutes:
    """Remembers summonses routed away from their issue's scope SMEs, such as to the hub.

    A summons that routing sends to an SME outside the issue's scope holders, as the hub
    SME gets a cross-area @mention, wakes that SME alone: a poller's copies of the same
    change, such as the comment the @mention is in, keyed alike, wake no other SME. The
    newest `limit` reroutes are kept, so a copy read on a later poll is still dropped.
    """

    def __init__(self, limit: int = 1024) -> None:
        """Create an empty memory.

        Args:
            limit: How many rerouted changes to remember.
        """
        self._limit = limit
        self._owners: dict[str, AgentId] = {}

    def note(self, event: Event, holders: Collection[AgentId]) -> None:
        """Remember a routed summons if it went outside its issue's scope holders.

        Args:
            event: The event the summons router built.
            holders: The SMEs whose scope holds the summoned issue.
        """
        if event.agent_id in holders:
            return
        self._owners.pop(event.event_id, None)
        self._owners[event.event_id] = event.agent_id
        while len(self._owners) > self._limit:
            del self._owners[next(iter(self._owners))]

    def keep(self, events: Iterable[Event]) -> tuple[Event, ...]:
        """Drop the copies of a rerouted change that would wake an SME other than its own.

        Args:
            events: The events, in order.

        Returns:
            The other events, in the same order.
        """
        return tuple(
            event
            for event in events
            if self._owners.get(event.event_id, event.agent_id) == event.agent_id
        )


class SummonsLedger(Protocol):
    """Remembers which issues each SME was summoned to, across turns and restarts."""

    async def record(self, agent_id: AgentId, issue: IssueKey, at: datetime) -> None:
        """Remember that an SME was summoned to an issue.

        Recording the same pair again keeps the earliest time.

        Args:
            agent_id: The SME.
            issue: The issue.
            at: When the summons happened. Must be timezone-aware.
        """
        ...

    async def summoned(self, agent_id: AgentId) -> frozenset[IssueKey]:
        """Read every issue an SME was summoned to.

        Args:
            agent_id: The SME.

        Returns:
            The issues' keys.
        """
        ...
