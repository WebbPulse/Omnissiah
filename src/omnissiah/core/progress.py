"""Report a turn's progress into the tracker's native agent session.

On a tracker that advertises `AGENT_SESSIONS`, such as Linear, a human who mentions or
delegates to an agent watches its agent session, and the tracker flags a session nobody
acknowledges within seconds as unresponsive. `SessionProgress` opens or reuses the
session a wake concerns, acknowledges it with a thought before the model starts, and
closes the turn with exactly one response or error. While the turn runs, `LiveSessions`
tells other reporters, such as the audit mirror, which session the agent reports into.

A tracker without the capability is left alone: its agents answer with comments.

Reporting is best effort. A tracker that refuses an activity is logged and the turn goes
on, because the turn's work matters more than its narration.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from omnissiah.core.models import (
    ActivityKind,
    AgentActivity,
    AgentSessionRef,
    TrackerCapability,
    TurnOutcome,
)
from omnissiah.observability.redaction import redact_text

if TYPE_CHECKING:
    from omnissiah.core.interfaces import Tracker
    from omnissiah.core.models import AgentId, IssueKey, TurnResult, Wake
    from omnissiah.observability.redaction import Redactor

logger = logging.getLogger(__name__)

ACKNOWLEDGEMENT: Final = "On it."
DONE_RESPONSE: Final = "Done."
STOPPED_RESPONSE: Final = "Stopped, as asked."
CRASHED_ERROR: Final = "The turn ended unexpectedly. The operator log has the details."
REFUSAL_REASON_LIMIT: Final = 200
OUTCOME_ERRORS: Final[dict[TurnOutcome, str]] = {
    TurnOutcome.FAILED: "The turn failed. The operator log has the details.",
    TurnOutcome.CAPPED: "The turn stopped at its budget or turn limit.",
    TurnOutcome.RATE_LIMITED: "The model's usage limit was reached. Work resumes after it resets.",
    TurnOutcome.AUTH_FAILED: "The model refused the agent's credential. An operator must fix it.",
}


def closing_activity(result: TurnResult | None, *, stopped: bool = False) -> AgentActivity:
    """Choose the one activity that closes a turn's session.

    Args:
        result: The turn's result, or None if the turn raised.
        stopped: Whether a human's stop ended the turn before it did any work.

    Returns:
        A response for a completed turn, carrying the model's summary when there is one,
        and an error for every other ending.
    """
    if result is None:
        return AgentActivity(ActivityKind.ERROR, CRASHED_ERROR)
    if stopped:
        return AgentActivity(ActivityKind.RESPONSE, STOPPED_RESPONSE)
    if result.outcome is TurnOutcome.COMPLETED:
        return AgentActivity(ActivityKind.RESPONSE, result.summary or DONE_RESPONSE)
    return AgentActivity(ActivityKind.ERROR, OUTCOME_ERRORS[result.outcome])


def wake_session(wake: Wake) -> tuple[AgentSessionRef | None, IssueKey | None]:
    """Find the agent session a wake names, or the issue to open one on.

    Args:
        wake: The wake.

    Returns:
        The first session an event names on its issue, and otherwise None with the
        first issue an event names, or None for both when no event names an issue.
    """
    for event in wake.events:
        if event.agent_session_id is not None and event.issue is not None:
            return AgentSessionRef(event.agent_session_id, event.issue), None
    issues = [event.issue for event in wake.events if event.issue is not None]
    return None, issues[0] if issues else None


class LiveSessions:
    """The agent session each running turn reports into, by agent."""

    def __init__(self) -> None:
        """Create an empty board."""
        self._live: dict[AgentId, AgentSessionRef] = {}

    def current(self, agent_id: AgentId) -> AgentSessionRef | None:
        """Look up the session an agent's running turn reports into.

        Args:
            agent_id: The agent.

        Returns:
            The session, or None if the agent is not running or reports into none.
        """
        return self._live.get(agent_id)

    def start(self, agent_id: AgentId, session: AgentSessionRef) -> None:
        """Note that an agent's turn reports into a session.

        Args:
            agent_id: The agent.
            session: The session.
        """
        self._live[agent_id] = session

    def end(self, agent_id: AgentId) -> None:
        """Forget an agent's session once its turn ends.

        Args:
            agent_id: The agent.
        """
        self._live.pop(agent_id, None)


@dataclass(frozen=True, slots=True)
class SessionProgress:
    """Opens, acknowledges and closes the agent session of each turn.

    Attributes:
        tracker: The tracker the sessions live on.
        live: Which session each running turn reports into, shared with other reporters.
        redactor: Secret values the process holds, masked from a logged refusal reason,
            or None to mask only the token shapes.
    """

    tracker: Tracker
    live: LiveSessions = field(default_factory=LiveSessions)
    redactor: Redactor | None = None

    async def open(self, wake: Wake) -> AgentSessionRef | None:
        """Find or open the session a turn reports into.

        Args:
            wake: The wake the turn handles.

        Returns:
            The session, or None if the tracker has no native sessions, no event names an
            issue, or the tracker refused to open one.
        """
        if TrackerCapability.AGENT_SESSIONS not in self.tracker.capabilities:
            return None
        session, issue = wake_session(wake)
        if session is None and issue is not None:
            try:
                session = await self.tracker.open_agent_session(issue)
            except Exception as error:  # noqa: BLE001
                _log_refusal("open", issue, error, self.redactor)
                return None
        if session is not None:
            self.live.start(wake.agent_id, session)
        return session

    async def acknowledge(self, session: AgentSessionRef) -> None:
        """Tell the human the agent has started, before the model runs.

        Args:
            session: The session.
        """
        await self._post(session, AgentActivity(ActivityKind.THOUGHT, ACKNOWLEDGEMENT))

    async def close(
        self,
        agent_id: AgentId,
        session: AgentSessionRef,
        result: TurnResult | None,
        *,
        stopped: bool = False,
    ) -> None:
        """End a turn's session with exactly one response or error.

        Args:
            agent_id: The agent whose turn ended.
            session: The session.
            result: The turn's result, or None if the turn raised.
            stopped: Whether a human's stop ended the turn before it did any work.
        """
        self.live.end(agent_id)
        await self._post(session, closing_activity(result, stopped=stopped))

    async def _post(self, session: AgentSessionRef, activity: AgentActivity) -> None:
        """Post one activity, logging a refusal instead of raising.

        Args:
            session: The session.
            activity: The activity.
        """
        try:
            await self.tracker.post_activity(session, activity)
        except Exception as error:  # noqa: BLE001
            _log_refusal(activity.kind.value, session.issue, error, self.redactor)


def _log_refusal(step: str, issue: str, error: Exception, known: Redactor | None) -> None:
    """Log that the tracker refused a session step, with the tracker's reason.

    Args:
        step: What was attempted, such as "open" or an activity kind.
        issue: The issue the session is for.
        error: What the tracker raised.
        known: Secret values to mask from the reason, or None.
    """
    reason = refusal_reason(error, known)
    logger.warning(
        "agent session %s on %s failed: %s",
        step,
        issue,
        reason,
        extra={
            "agent_session_step": step,
            "issue": issue,
            "error_type": type(error).__name__,
        },
    )


def refusal_reason(error: Exception, known: Redactor | None = None) -> str:
    """Describe a tracker's refusal safely enough to log.

    Args:
        error: What the tracker raised.
        known: Secret values to mask, or None to mask only the token shapes.

    Returns:
        The error's type, followed by its message with secrets and token shapes masked
        and cut to `REFUSAL_REASON_LIMIT` characters, or the type alone when the message
        is empty.
    """
    name = type(error).__name__
    message = " ".join(str(error).split())
    if not message:
        return name
    message = redact_text(message, known)
    if len(message) > REFUSAL_REASON_LIMIT:
        message = message[: REFUSAL_REASON_LIMIT - 1] + "\u2026"
    return f"{name}: {message}"
