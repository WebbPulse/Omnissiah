"""Immutable domain models passed between core and its adapters."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import NewType

AgentId = NewType("AgentId", str)
IssueKey = NewType("IssueKey", str)


class WakeReason(StrEnum):
    """Why an event wakes an agent."""

    ISSUE_IN_SCOPE = "issue_in_scope"
    COMMENT = "comment"
    MENTION = "mention"
    PR_FEEDBACK = "pr_feedback"
    CI_RESULT = "ci_result"
    SIGN_OFF_REQUEST = "sign_off_request"
    TIMER = "timer"


@dataclass(frozen=True, slots=True)
class Event:
    """Something that happened and should wake an agent.

    Attributes:
        event_id: The event's identifier, unique per agent.
        agent_id: The agent the event is for.
        reason: Why the event wakes the agent.
        occurred_at: When the event happened.
        subject: What the event is about, or an empty string.
    """

    event_id: str
    agent_id: AgentId
    reason: WakeReason
    occurred_at: datetime
    subject: str = ""


@dataclass(frozen=True, slots=True)
class Wake:
    """A batch of events that wakes one agent once.

    Attributes:
        agent_id: The agent to wake.
        events: The events that caused the wake.
    """

    agent_id: AgentId
    events: tuple[Event, ...]

    @property
    def reasons(self) -> frozenset[WakeReason]:
        """The distinct reasons across the wake's events."""
        return frozenset(event.reason for event in self.events)

    @property
    def earliest(self) -> datetime:
        """The time of the wake's earliest event.

        Raises:
            ValueError: If the wake has no events.
        """
        return min(event.occurred_at for event in self.events)


@dataclass(frozen=True, slots=True)
class Issue:
    """An issue in a tracker.

    Attributes:
        key: The issue's tracker key.
        title: The issue's title.
        status: The issue's workflow status.
        body: The issue's description, or an empty string.
    """

    key: IssueKey
    title: str
    status: str
    body: str = ""


@dataclass(frozen=True, slots=True)
class PullRequest:
    """A pull request on a forge.

    Attributes:
        number: The pull request number.
        title: The pull request's title.
        head_ref: The branch the changes come from.
        base_ref: The branch the changes merge into.
        is_fork: Whether the head branch lives in a fork.
    """

    number: int
    title: str
    head_ref: str
    base_ref: str
    is_fork: bool


@dataclass(frozen=True, slots=True)
class SessionRef:
    """A pointer to an agent's resumable session.

    Attributes:
        agent_id: The agent that owns the session.
        session_id: The session's identifier.
        updated_at: When the session was last updated.
    """

    agent_id: AgentId
    session_id: str
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class TurnResult:
    """The outcome of one agent turn.

    Attributes:
        agent_id: The agent that ran the turn.
        session_id: The session the turn ran in.
        cost_micro_usd: What the turn cost, in millionths of a US dollar.
        notes: Free-form notes from the turn.
    """

    agent_id: AgentId
    session_id: str
    cost_micro_usd: int
    notes: tuple[str, ...] = field(default=())
