"""Mirror the audit trail onto the tracker, so each ticket shows why an agent acted on it.

`TrackerAuditMirror` wraps the `AuditSink` that keeps the full trail. Every event still
reaches that sink, stamped with the IDs of the events that woke the agent. Inside a
turn, the side effects worth a human's attention are also collected, and when the turn
ends each affected issue gets one comment listing them, headed by what woke the agent.

An event is mirrored when the action writes, the agent is not in shadow, and it is not a
successful call whose result already shows on the ticket, such as a comment. Reads,
verification gate decisions and shadowed calls stay in the local trail only. An event
lands on the issue it named, or else on the issues of the wake's events, and is not
mirrored when neither names one.

When the agent's turn reports into a native agent session (see `LiveSessions`), an event
that lands on the session's issue is posted to the session at once as an action activity
instead, and that issue's comment leaves it out, so the same action is never shown twice.

Mirroring is best effort: a tracker that refuses the comment is logged and the turn goes
on, because the local trail is the record. An action activity the tracker refuses falls
back to the comment.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

from omnissiah.core.models import AgentActivity, AuditEvent, AuditOutcome, IssueKey, Wake
from omnissiah.observability.redaction import redact_text

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence

    from omnissiah.core.interfaces import AuditSink, Tracker
    from omnissiah.core.models import AgentId, AgentSessionRef, Event
    from omnissiah.core.progress import LiveSessions

logger = logging.getLogger(__name__)

HEADING = "Omnissiah audit"
QUIET_TOOLS = frozenset({"comment_on_issue"})
DETAIL_LIMIT = 300


def is_mirrored(event: AuditEvent, quiet_tools: frozenset[str] = QUIET_TOOLS) -> bool:
    """Decide whether an event belongs on the tracker.

    Args:
        event: The audited action.
        quiet_tools: Tools whose successful calls already show on the ticket.

    Returns:
        True for a write by an agent outside shadow, unless it succeeded and its tool is
        quiet.
    """
    if not event.writes or event.shadow or event.outcome is AuditOutcome.SHADOWED:
        return False
    return not (event.outcome is AuditOutcome.DONE and event.tool in quiet_tools)


def _describe_cause(event: Event) -> str:
    """Describe one waking event for a human.

    Args:
        event: The event.

    Returns:
        Its reason, with the issue and pull request it concerns when known.
    """
    parts = [event.reason.value]
    if event.issue is not None:
        parts.append(f"on {event.issue}")
    if event.pull_request is not None:
        parts.append(f"on pull request #{event.pull_request}")
    if event.actor is not None:
        parts.append(f"by {event.actor.name}")
    return " ".join(parts)


def _describe_action(event: AuditEvent) -> str:
    """Describe one audited action as a Markdown list item.

    Args:
        event: The action.

    Returns:
        Its time, tool, outcome and target, with a shortened detail when refused or failed.
    """
    line = f"- {event.at.isoformat(timespec='seconds')} `{event.tool}` {event.outcome.value}"
    if event.target:
        line += f" ({event.target})"
    detail = _short_detail(event)
    if detail:
        line += f": {detail}"
    return line


def _short_detail(event: AuditEvent) -> str:
    """Shorten the detail of a refused or failed action to one line.

    Args:
        event: The action.

    Returns:
        The detail on one line, cut to `DETAIL_LIMIT`, or "" for a successful action.
    """
    if not event.detail or event.outcome is AuditOutcome.DONE:
        return ""
    detail = " ".join(event.detail.split())
    if len(detail) > DETAIL_LIMIT:
        detail = detail[: DETAIL_LIMIT - 1] + "\N{HORIZONTAL ELLIPSIS}"
    return detail


def render_action(event: AuditEvent) -> AgentActivity:
    """Render one audited action as an agent session's action activity.

    Args:
        event: The action.

    Returns:
        The tool as the action and its target as the parameter, with the outcome and a
        shortened detail as the result when the action did not succeed, all redacted.
    """
    result = None
    if event.outcome is not AuditOutcome.DONE:
        detail = _short_detail(event)
        result = redact_text(f"{event.outcome.value}: {detail}" if detail else event.outcome.value)
    return AgentActivity.of_action(event.tool, redact_text(event.target), result=result)


def render_mirror(agent_id: AgentId, wake: Wake, events: Sequence[AuditEvent]) -> str:
    """Render one turn's actions on an issue as a tracker comment.

    Args:
        agent_id: The agent that acted.
        wake: The wake the turn handled.
        events: The actions to list, in order.

    Returns:
        The comment, as Markdown, redacted.
    """
    causes = "; ".join(_describe_cause(event) for event in wake.events) or "no recorded event"
    lines = [f"**{HEADING}** for `{agent_id}`", f"Woken by: {causes}", ""]
    lines.extend(_describe_action(event) for event in events)
    return redact_text("\n".join(lines))


def _issues_of(wake: Wake) -> tuple[IssueKey, ...]:
    """List the distinct issues a wake's events concern.

    Args:
        wake: The wake.

    Returns:
        The issues, in the order the events first name them.
    """
    return tuple(dict.fromkeys(event.issue for event in wake.events if event.issue is not None))


class TrackerAuditMirror:
    """An `AuditSink` that keeps the full trail in another sink and mirrors side effects.

    Wrap each turn in `turn`. Events recorded outside a turn reach the inner sink only.
    Share `live` with the turn runner's `SessionProgress` to post actions into the
    agent session a turn reports into.
    """

    def __init__(
        self,
        inner: AuditSink,
        tracker: Tracker,
        *,
        quiet_tools: frozenset[str] = QUIET_TOOLS,
        live: LiveSessions | None = None,
    ) -> None:
        """Create the mirror.

        Args:
            inner: The sink that keeps every event, such as the structured log.
            tracker: The tracker to comment on.
            quiet_tools: Tools whose successful calls already show on the ticket, so they
                are not mirrored.
            live: Which agent session each running turn reports into, or None to only
                comment.
        """
        self._inner = inner
        self._tracker = tracker
        self._quiet_tools = quiet_tools
        self._live = live
        self._wakes: dict[AgentId, Wake] = {}
        self._pending: dict[AgentId, list[tuple[AuditEvent, IssueKey | None]]] = {}

    async def record(self, event: AuditEvent) -> None:
        """Record one action, stamped with its cause, and collect it for the turn's mirror.

        Args:
            event: The action and its outcome, already redacted.
        """
        wake = self._wakes.get(event.agent_id)
        if wake is not None and not event.cause:
            event = replace(event, cause=tuple(cause.event_id for cause in wake.events))
        await self._inner.record(event)
        if wake is not None and is_mirrored(event, self._quiet_tools):
            posted = await self._post_action(event)
            self._pending[event.agent_id].append((event, posted))

    async def _post_action(self, event: AuditEvent) -> IssueKey | None:
        """Post an action into the agent session its turn reports into, when it belongs.

        Args:
            event: The mirrored action.

        Returns:
            The session's issue if the action was posted there, otherwise None.
        """
        session: AgentSessionRef | None = (
            None if self._live is None else self._live.current(event.agent_id)
        )
        if session is None or event.issue not in {None, session.issue}:
            return None
        try:
            await self._tracker.post_activity(session, render_action(event))
        except Exception as error:  # noqa: BLE001
            logger.warning(
                "audit action to session on %s failed: %s",
                session.issue,
                redact_text(f"{type(error).__name__}: {error}"),
                extra={"audit_mirror": True, "issue": session.issue},
            )
            return None
        return session.issue

    @asynccontextmanager
    async def turn(self, wake: Wake) -> AsyncGenerator[None]:
        """Attribute the actions of one turn to its wake, then mirror them.

        Args:
            wake: The wake the turn handles.

        Yields:
            Nothing. When the block exits, normally or not, each affected issue gets one
            comment.
        """
        self._wakes[wake.agent_id] = wake
        self._pending[wake.agent_id] = []
        try:
            yield
        finally:
            del self._wakes[wake.agent_id]
            events = self._pending.pop(wake.agent_id)
            await self._flush(wake, events)

    async def _flush(
        self, wake: Wake, events: Sequence[tuple[AuditEvent, IssueKey | None]]
    ) -> None:
        """Post one comment per affected issue, leaving out actions already posted there.

        Args:
            wake: The wake the turn handled.
            events: The mirrored actions of the turn, in order, each with the issue whose
                agent session already shows it, if any.
        """
        fallback = _issues_of(wake)
        by_issue: dict[IssueKey, list[AuditEvent]] = {}
        for event, posted in events:
            for issue in (event.issue,) if event.issue is not None else fallback:
                if issue != posted:
                    by_issue.setdefault(issue, []).append(event)
        for issue, listed in by_issue.items():
            try:
                await self._tracker.comment(issue, render_mirror(wake.agent_id, wake, listed))
            except Exception as error:  # noqa: BLE001
                logger.warning(
                    "audit mirror to %s failed: %s",
                    issue,
                    redact_text(f"{type(error).__name__}: {error}"),
                    extra={"audit_mirror": True, "issue": issue},
                )
