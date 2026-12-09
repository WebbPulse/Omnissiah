"""Normalize Linear agent-session changes into core events, for the poller and webhooks.

Both the local-mode poller and cloud webhook ingress turn the same two Linear changes
into events, through `normalize`:

- A new agent session (`AgentSessionEvent` `created`). A session started by an @mention
  is a `mention` keyed by its comment ID; any other session, such as one started by
  delegating the issue, is a `delegation` keyed by its session ID.
- A follow-up prompt in a session (`AgentSessionEvent` `prompted`), a `comment` keyed by
  the prompt activity's ID.

Keys come from Linear's own identifiers alone, so a change seen by a poll and by a
webhook yields one event.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from omnissiah.adapters.linear.nodes import issue_from_node, optional_actor
from omnissiah.adapters.linear.parse import (
    field_datetime,
    field_object,
    field_optional_object,
    field_optional_str,
    field_str,
)
from omnissiah.core.events import event_key
from omnissiah.core.models import Event, WakeReason

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from omnissiah.core.models import Actor, AgentId, Issue, Scope

LINEAR_SOURCE: Final = "linear"


@dataclass(frozen=True, slots=True)
class LinearSessionCreated:
    """A Linear agent session was created on an issue.

    Attributes:
        session_id: The session's ID.
        app_user_id: The app user that owns the session.
        created_at: When Linear created the session.
        issue: The issue the session is on.
        creator: The user who started the session, if Linear reports one.
        comment_id: The comment that started the session by mentioning the app, if any.
    """

    session_id: str
    app_user_id: str
    created_at: datetime
    issue: Issue
    creator: Actor | None
    comment_id: str | None


@dataclass(frozen=True, slots=True)
class LinearPrompted:
    """A user sent a follow-up prompt into a Linear agent session.

    Attributes:
        activity_id: The prompt activity's ID.
        session: The session the prompt was sent into.
        created_at: When Linear recorded the prompt.
        author: The user who sent the prompt, if Linear reports one.
        body: The prompt's text.
    """

    activity_id: str
    session: LinearSessionCreated
    created_at: datetime
    author: Actor | None
    body: str


type LinearChange = LinearSessionCreated | LinearPrompted


def session_from_node(node: Mapping[str, object]) -> LinearSessionCreated | None:
    """Read an agent session node.

    Args:
        node: The session node, with the fields the poller's queries select.

    Returns:
        The session's creation, or None for a session that is not on an issue.

    Raises:
        LinearResponseError: If the node is malformed.
    """
    issue = field_optional_object(node, "issue")
    if issue is None:
        return None
    comment = field_optional_object(node, "comment")
    return LinearSessionCreated(
        session_id=field_str(node, "id"),
        app_user_id=field_str(field_object(node, "appUser"), "id"),
        created_at=field_datetime(node, "createdAt"),
        issue=issue_from_node(issue),
        creator=optional_actor(node, "creator"),
        comment_id=None if comment is None else field_str(comment, "id"),
    )


def prompt_from_node(node: Mapping[str, object]) -> LinearPrompted | None:
    """Read a prompt activity node.

    Args:
        node: The activity node, with the fields the poller's queries select.

    Returns:
        The prompt, or None for a prompt in a session that is not on an issue.

    Raises:
        LinearResponseError: If the node is malformed.
    """
    session = session_from_node(field_object(node, "agentSession"))
    if session is None:
        return None
    content = field_optional_object(node, "content")
    body = None if content is None else field_optional_str(content, "body")
    return LinearPrompted(
        activity_id=field_str(node, "id"),
        session=session,
        created_at=field_datetime(node, "createdAt"),
        author=optional_actor(node, "user"),
        body=body or "",
    )


def change_key(change: LinearChange, source: str = LINEAR_SOURCE) -> tuple[WakeReason, str]:
    """Work out a change's reason and idempotency key.

    Args:
        change: The Linear change.
        source: The upstream stream name, as on `Event.source`.

    Returns:
        The reason and the event key.
    """
    match change:
        case LinearPrompted():
            reason = WakeReason.COMMENT
            return reason, event_key(reason, source, change.activity_id)
        case LinearSessionCreated(comment_id=str() as comment_id):
            reason = WakeReason.MENTION
            return reason, event_key(reason, source, comment_id)
        case LinearSessionCreated():
            reason = WakeReason.DELEGATION
            return reason, event_key(reason, source, change.session_id)


def route(issue: Issue, scopes: Mapping[AgentId, Scope]) -> list[AgentId]:
    """List the agents whose scope contains an issue.

    Args:
        issue: The issue.
        scopes: Each agent's scope.

    Returns:
        The agents, in a stable order.
    """
    return sorted(agent_id for agent_id, scope in scopes.items() if scope.contains(issue))


def normalize(
    change: LinearChange, scopes: Mapping[AgentId, Scope], source: str = LINEAR_SOURCE
) -> list[Event]:
    """Turn a Linear change into one event per agent whose scope contains its issue.

    Args:
        change: The Linear change.
        scopes: Each agent's scope.
        source: The upstream stream name, as on `Event.source`.

    Returns:
        The events, empty if no agent's scope contains the issue.
    """
    session = change.session if isinstance(change, LinearPrompted) else change
    reason, key = change_key(change, source)
    if isinstance(change, LinearPrompted):
        subject = change.body.strip().partition("\n")[0] or session.issue.title
        actor = change.author
    else:
        subject = session.issue.title
        actor = change.creator
    return [
        Event(
            event_id=key,
            agent_id=agent_id,
            reason=reason,
            occurred_at=change.created_at,
            subject=subject,
            actor=actor,
            issue=session.issue.key,
            agent_session_id=session.session_id,
            source=source,
        )
        for agent_id in route(session.issue, scopes)
    ]
