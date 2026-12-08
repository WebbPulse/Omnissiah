from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import NewType

AgentId = NewType("AgentId", str)
IssueKey = NewType("IssueKey", str)


class WakeReason(StrEnum):
    ISSUE_IN_SCOPE = "issue_in_scope"
    COMMENT = "comment"
    MENTION = "mention"
    PR_FEEDBACK = "pr_feedback"
    CI_RESULT = "ci_result"
    SIGN_OFF_REQUEST = "sign_off_request"
    TIMER = "timer"


@dataclass(frozen=True, slots=True)
class Event:
    event_id: str
    agent_id: AgentId
    reason: WakeReason
    occurred_at: datetime
    subject: str = ""


@dataclass(frozen=True, slots=True)
class Wake:
    agent_id: AgentId
    events: tuple[Event, ...]

    @property
    def reasons(self) -> frozenset[WakeReason]:
        return frozenset(event.reason for event in self.events)

    @property
    def earliest(self) -> datetime:
        return min(event.occurred_at for event in self.events)


@dataclass(frozen=True, slots=True)
class Issue:
    key: IssueKey
    title: str
    status: str
    body: str = ""


@dataclass(frozen=True, slots=True)
class PullRequest:
    number: int
    title: str
    head_ref: str
    base_ref: str
    is_fork: bool


@dataclass(frozen=True, slots=True)
class SessionRef:
    agent_id: AgentId
    session_id: str
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class TurnResult:
    agent_id: AgentId
    session_id: str
    cost_micro_usd: int
    notes: tuple[str, ...] = field(default=())
