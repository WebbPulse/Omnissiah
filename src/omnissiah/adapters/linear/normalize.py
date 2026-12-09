"""Normalize Linear changes into core events, for the poller and webhooks.

Both the local-mode poller and cloud webhook ingress turn the same Linear changes into
events. Agent-session changes go through `normalize`:

- A new agent session (`AgentSessionEvent` `created`). A session started by an @mention
  is a `mention` keyed by its comment ID; any other session, such as one started by
  delegating the issue, is a `delegation` keyed by its session ID.
- A follow-up prompt in a session (`AgentSessionEvent` `prompted`), a `comment` keyed by
  the prompt activity's ID, or a `stop` keyed the same way when the prompt carries
  Linear's `stop` signal because a human pressed stop.

Issue creates and updates (`Issue` `create` and `update`) go through `issue_entered`,
which needs the agents whose scope held the issue before the change. Each agent whose
scope newly holds an open issue, because it was created there, moved there by a team,
project or label change, or reopened, gets an `issue_entered_scope` keyed by the issue's
key, the agent and the issue's `updatedAt`.

New comments on issues (`Comment` `create`) go through `comment_events`, classified by
`omnissiah.core.events.comment_reason` as on Standupless: a sign-off or advice request,
a `mention` of the app, or a plain `comment`, each keyed by comment ID. A comment that
belongs to one of the app's own agent sessions, the @mention that opened it or a reply
in its thread, is left to the session path above, so it yields one event, not two.

Keys come from Linear's own identifiers alone, so a change seen by a poll and by a
webhook yields one event.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC
from typing import TYPE_CHECKING, Final

from omnissiah.adapters.linear.nodes import (
    comment_from_node,
    is_open,
    issue_from_node,
    optional_actor,
)
from omnissiah.adapters.linear.parse import (
    field_datetime,
    field_object,
    field_optional_object,
    field_optional_str,
    field_str,
)
from omnissiah.core.events import comment_reason, event_key
from omnissiah.core.models import Event, WakeReason

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping
    from datetime import datetime

    from omnissiah.core.models import Actor, AgentId, Comment, Issue, Scope

LINEAR_SOURCE: Final = "linear"
STOP_SIGNAL: Final = "stop"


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
        stop: Whether the prompt asks the agent to stop.
    """

    activity_id: str
    session: LinearSessionCreated
    created_at: datetime
    author: Actor | None
    body: str
    stop: bool = False


type LinearChange = LinearSessionCreated | LinearPrompted


@dataclass(frozen=True, slots=True)
class LinearIssueUpdated:
    """A Linear issue was created or changed.

    Attributes:
        issue_id: The issue's UUID, which survives a move to another team.
        issue: The issue as it is after the change.
        updated_at: When Linear last updated the issue.
    """

    issue_id: str
    issue: Issue
    updated_at: datetime


def issue_update_from_node(node: Mapping[str, object]) -> LinearIssueUpdated:
    """Read an issue node that carries its `updatedAt`.

    Args:
        node: The issue node.

    Returns:
        The issue's latest change.

    Raises:
        LinearResponseError: If the node is malformed.
    """
    return LinearIssueUpdated(
        issue_id=field_str(node, "id"),
        issue=issue_from_node(node),
        updated_at=field_datetime(node, "updatedAt"),
    )


def holders(issue: Issue, scopes: Mapping[AgentId, Scope]) -> list[AgentId]:
    """List the agents whose scope holds an issue while it is open.

    Args:
        issue: The issue.
        scopes: Each agent's scope.

    Returns:
        The agents, in a stable order, or none if the issue is completed or canceled.
    """
    return route(issue, scopes) if is_open(issue) else []


def issue_entered(
    update: LinearIssueUpdated,
    held_before: Collection[AgentId],
    scopes: Mapping[AgentId, Scope],
    source: str = LINEAR_SOURCE,
) -> list[Event]:
    """Turn an issue change into one event per agent whose scope it newly entered.

    Args:
        update: The issue's change.
        held_before: The agents whose scope held the issue before the change.
        scopes: Each agent's scope.
        source: The upstream stream name, as on `Event.source`.

    Returns:
        One `issue_entered_scope` event per agent that holds the open issue now and did
        not before, empty for a change that moved it out of scope or closed it.
    """
    reason = WakeReason.ISSUE_ENTERED_SCOPE
    at = update.updated_at.astimezone(UTC)
    issue = update.issue
    return [
        Event(
            event_id=event_key(reason, source, issue.key, agent_id, at.isoformat()),
            agent_id=agent_id,
            reason=reason,
            occurred_at=at,
            subject=issue.title,
            issue=issue.key,
            source=source,
        )
        for agent_id in holders(issue, scopes)
        if agent_id not in held_before
    ]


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
        stop=field_optional_str(node, "signal") == STOP_SIGNAL,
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
            reason = WakeReason.STOP if change.stop else WakeReason.COMMENT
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


@dataclass(frozen=True, slots=True)
class LinearCommented:
    """Someone commented on a Linear issue.

    Attributes:
        comment: The comment.
        issue: The issue it is on.
        session_apps: The app users owning an agent session the comment belongs to,
            directly or through the root of its thread.
    """

    comment: Comment
    issue: Issue
    session_apps: frozenset[str]


def _session_app(node: Mapping[str, object]) -> set[str]:
    """Read the app user owning a node's agent session.

    Args:
        node: A comment node.

    Returns:
        The app user's ID, or nothing if the comment has no agent session.
    """
    session = field_optional_object(node, "agentSession")
    if session is None:
        return set()
    return {field_str(field_object(session, "appUser"), "id")}


def comment_from_stream_node(node: Mapping[str, object]) -> LinearCommented | None:
    """Read a comment node from the poller's comment stream.

    Args:
        node: The comment node, with its issue and agent sessions.

    Returns:
        The comment, or None for one that is not on an issue.

    Raises:
        LinearResponseError: If the node is malformed.
    """
    issue_node = field_optional_object(node, "issue")
    if issue_node is None:
        return None
    issue = issue_from_node(issue_node)
    parent = field_optional_object(node, "parent")
    apps = _session_app(node) | (set[str]() if parent is None else _session_app(parent))
    return LinearCommented(
        comment=comment_from_node(issue.key, node),
        issue=issue,
        session_apps=frozenset(apps),
    )


def comment_events(
    change: LinearCommented,
    scopes: Mapping[AgentId, Scope],
    me: Actor,
    *,
    me_url: str | None = None,
    source: str = LINEAR_SOURCE,
) -> list[Event]:
    """Turn a new comment into one event per agent whose scope holds its open issue.

    Args:
        change: The comment.
        scopes: Each agent's scope.
        me: The actor Omnissiah acts as on Linear.
        me_url: That actor's profile URL, which a Linear mention of it links to.
        source: The upstream stream name, as on `Event.source`.

    Returns:
        The events, empty for a comment in one of Omnissiah's own agent sessions, for
        Omnissiah's own comment that is not a request, or for an issue no scope holds.
    """
    if me.actor_id in change.session_apps:
        return []
    comment = change.comment
    mentions = {me.actor_id} if me_url and me_url in comment.body else set[str]()
    reason = comment_reason(comment, mentions, me)
    if reason is None:
        return []
    return [
        Event(
            event_id=event_key(reason, source, comment.comment_id),
            agent_id=agent_id,
            reason=reason,
            occurred_at=comment.created_at.astimezone(UTC),
            subject=change.issue.title,
            actor=comment.author,
            issue=change.issue.key,
            source=source,
        )
        for agent_id in holders(change.issue, scopes)
    ]
