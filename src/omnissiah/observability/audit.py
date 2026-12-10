"""Mirror the audit trail onto the tracker, so each ticket shows why an agent acted on it.

`TrackerAuditMirror` wraps the `AuditSink` that keeps the full trail. Every event still
reaches that sink, stamped with the IDs of the events that woke the agent, so the local
store holds the whole action log. Inside a turn, the side effects worth a human's
attention are also mirrored onto the tracker, without ever adding a comment per turn.

An event is mirrored when the action writes, the agent is not in shadow, and it is not a
successful call whose result already shows on the ticket, such as a comment. Reads,
verification gate decisions and shadowed calls stay in the local trail only. An event
lands on the issue it named, or else on the issues of the wake's events, and is not
mirrored when neither names one.

On a tracker with native agent sessions, such as Linear, a mirrored event is posted at
once as an action activity into the agent session the turn reports into (see
`LiveSessions`). An event with no session to take it, because none is open, the tracker
refused the activity, or the event names another issue, is not commented: it stays in the
local trail and a warning is logged.

On a tracker without agent sessions, such as Standupless, each issue carries one audit
comment per agent, found by its heading. The first mirrored turn creates it; later turns
append to it by editing it in place, dropping the oldest turns once it outgrows
`COMMENT_LIMIT`. After a restart the comment is found again among the issue's comments.

Mirroring is best effort: a tracker that refuses a write is logged and the turn goes on,
because the local trail is the record.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

from omnissiah.core.models import (
    AgentActivity,
    AuditEvent,
    AuditOutcome,
    IssueKey,
    TrackerCapability,
    Wake,
)
from omnissiah.observability.redaction import redact_text

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence

    from omnissiah.core.interfaces import AuditSink, Tracker
    from omnissiah.core.models import AgentId, AgentSessionRef, Comment, Event
    from omnissiah.core.progress import LiveSessions

logger = logging.getLogger(__name__)

HEADING = "Omnissiah audit"
QUIET_TOOLS = frozenset({"comment_on_issue"})
DETAIL_LIMIT = 300
COMMENT_LIMIT = 16_000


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


def audit_heading(agent_id: AgentId) -> str:
    """Name the first line of an agent's audit comment, by which it is found again.

    Args:
        agent_id: The agent the comment audits.

    Returns:
        The heading, as Markdown.
    """
    return f"**{HEADING}** for `{agent_id}`"


def render_turn(wake: Wake, events: Sequence[AuditEvent]) -> str:
    """Render one turn's actions on an issue as a block of an audit comment.

    Args:
        wake: The wake the turn handled.
        events: The actions to list, in order.

    Returns:
        A line naming what woke the agent, then one list item per action, with no blank
        line inside, redacted.
    """
    causes = "; ".join(_describe_cause(event) for event in wake.events) or "no recorded event"
    lines = [f"Woken by: {causes}"]
    lines.extend(_describe_action(event) for event in events)
    return redact_text("\n".join(lines))


def render_mirror(
    agent_id: AgentId,
    turn: str,
    previous: str | None = None,
    *,
    limit: int = COMMENT_LIMIT,
) -> str:
    """Render an agent's audit comment with one more turn appended.

    Args:
        agent_id: The agent the comment audits.
        turn: The new turn's block, from `render_turn`.
        previous: The comment's current body, or None for a new comment.
        limit: The most characters the comment may hold. The oldest turns are dropped
            to fit, and a lone turn that still does not fit is cut short.

    Returns:
        The comment, as Markdown, redacted.
    """
    heading = audit_heading(agent_id)
    blocks = [] if previous is None else _blocks_of(previous)
    blocks.append(turn)
    body = _compose(heading, blocks)
    while len(blocks) > 1 and len(body) > limit:
        blocks.pop(0)
        body = _compose(heading, blocks)
    if len(body) > limit:
        body = body[: limit - 1] + "\N{HORIZONTAL ELLIPSIS}"
    return redact_text(body)


def _blocks_of(body: str) -> list[str]:
    """Split an audit comment's body into its turn blocks, dropping the heading.

    Args:
        body: The comment's body.

    Returns:
        The non-empty blocks after the first line, oldest first.
    """
    _, _, rest = body.partition("\n")
    return [block.strip() for block in rest.split("\n\n") if block.strip()]


def _compose(heading: str, blocks: Sequence[str]) -> str:
    """Join an audit comment's heading and turn blocks.

    Args:
        heading: The comment's first line.
        blocks: The turn blocks, oldest first.

    Returns:
        The body, with a blank line between the heading and each block.
    """
    return "\n\n".join((heading, *blocks))


def _is_audit_comment(comment: Comment, heading: str) -> bool:
    """Tell whether a comment is an agent's audit comment.

    Args:
        comment: The comment.
        heading: The agent's audit heading.

    Returns:
        True when the comment's first line is the heading.
    """
    return comment.body.partition("\n")[0].strip() == heading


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
        comment_limit: int = COMMENT_LIMIT,
    ) -> None:
        """Create the mirror.

        Args:
            inner: The sink that keeps every event, such as the structured log.
            tracker: The tracker to mirror onto.
            quiet_tools: Tools whose successful calls already show on the ticket, so they
                are not mirrored.
            live: Which agent session each running turn reports into, or None when no
                turn reports into one.
            comment_limit: The most characters an audit comment may hold, on a tracker
                without agent sessions.
        """
        self._inner = inner
        self._tracker = tracker
        self._quiet_tools = quiet_tools
        self._live = live
        self._comment_limit = comment_limit
        self._wakes: dict[AgentId, Wake] = {}
        self._pending: dict[AgentId, list[tuple[AuditEvent, IssueKey | None]]] = {}
        self._comments: dict[tuple[IssueKey, AgentId], Comment] = {}

    @property
    def _has_sessions(self) -> bool:
        """Whether the tracker shows actions in native agent sessions."""
        return TrackerCapability.AGENT_SESSIONS in self._tracker.capabilities

    async def record(self, event: AuditEvent) -> None:
        """Record one action, stamped with its cause, and mirror it if it belongs.

        Args:
            event: The action and its outcome, already redacted.
        """
        wake = self._wakes.get(event.agent_id)
        if wake is not None and not event.cause:
            event = replace(event, cause=tuple(cause.event_id for cause in wake.events))
        await self._inner.record(event)
        if wake is not None and is_mirrored(event, self._quiet_tools):
            posted = await self._post_action(event) if self._has_sessions else None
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
        """Attribute the actions of one turn to its wake, then mirror what is left.

        Args:
            wake: The wake the turn handles.

        Yields:
            Nothing. When the block exits, normally or not, each affected issue's audit
            comment is created or edited, on a tracker without agent sessions.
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
        """Mirror the turn's actions no agent session took, by issue.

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
            if self._has_sessions:
                logger.warning(
                    "audit of %d action(s) on %s kept local: no agent session took them",
                    len(listed),
                    issue,
                    extra={"audit_mirror": True, "issue": issue},
                )
                continue
            try:
                await self._write_comment(issue, wake, listed)
            except Exception as error:  # noqa: BLE001
                logger.warning(
                    "audit mirror to %s failed: %s",
                    issue,
                    redact_text(f"{type(error).__name__}: {error}"),
                    extra={"audit_mirror": True, "issue": issue},
                )

    async def _write_comment(
        self, issue: IssueKey, wake: Wake, events: Sequence[AuditEvent]
    ) -> None:
        """Append a turn to the agent's audit comment on an issue, creating it if needed.

        An audit comment that cannot be edited, such as one deleted since, is replaced by
        a new one holding only this turn.

        Args:
            issue: The issue to mirror onto.
            wake: The wake the turn handled.
            events: The turn's actions on the issue, in order.
        """
        agent_id = wake.agent_id
        key = (issue, agent_id)
        turn = render_turn(wake, events)
        existing = self._comments.get(key) or await self._find_comment(issue, agent_id)
        if existing is not None:
            body = render_mirror(agent_id, turn, existing.body, limit=self._comment_limit)
            try:
                self._comments[key] = await self._tracker.update_comment(
                    issue, existing.comment_id, body
                )
            except Exception as error:  # noqa: BLE001
                logger.warning(
                    "audit comment on %s could not be edited, posting a new one: %s",
                    issue,
                    redact_text(f"{type(error).__name__}: {error}"),
                    extra={"audit_mirror": True, "issue": issue},
                )
            else:
                return
        body = render_mirror(agent_id, turn, limit=self._comment_limit)
        self._comments[key] = await self._tracker.comment(issue, body)

    async def _find_comment(self, issue: IssueKey, agent_id: AgentId) -> Comment | None:
        """Find the agent's newest audit comment on an issue among its comments.

        Args:
            issue: The issue to search.
            agent_id: The agent whose audit comment to find.

        Returns:
            The comment, or None when the issue has none.
        """
        heading = audit_heading(agent_id)
        comments = await self._tracker.list_comments(issue)
        return next(
            (comment for comment in reversed(comments) if _is_audit_comment(comment, heading)),
            None,
        )
