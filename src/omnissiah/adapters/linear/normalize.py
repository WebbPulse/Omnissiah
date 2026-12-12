"""Normalize Linear changes into summonses and core events, for the poller and webhooks.

Both the local-mode poller and cloud webhook ingress turn the same Linear changes into
summonses and events. A summons is routed to one SME by `omnissiah.core.summons`: the scope
SME whose scope holds the issue, or the ad-hoc SME when none does, so summoning works
anywhere in the workspace.

- A new agent session (`AgentSessionEvent` `created`) is a summons through
  `session_summons`. A session started by an @mention is a `mention` keyed by its comment
  ID; any other session, such as one started by delegating the issue, is a `delegation`
  keyed by its session ID.
- An issue newly delegated to the app (`Issue` `update` with the app as `delegate`) is a
  summons through `delegation_summons`, so a delegation wakes the agent even if Linear
  shows no session for it. In Linear, assigning an issue to an app user delegates it.
  It is an `assignment` keyed by the issue's key and `updatedAt`, waking as a
  `delegation`.
- A follow-up prompt in a session (`AgentSessionEvent` `prompted`) goes through
  `normalize`: a `comment` keyed by the prompt activity's ID, or a `stop` keyed the same
  way when the prompt carries Linear's `stop` signal because a human pressed stop. It goes
  to each agent whose scope holds the issue, or to the ad-hoc SME when none does.

An issue entering a scope wakes nothing.

New comments on issues (`Comment` `create`) are classified by
`omnissiah.core.events.comment_reason` as on Standupless: never a sign-off or advice
request. A `mention` of the app is a summons through `comment_summons`. A plain `comment`
goes through `comment_events` to each agent whose scope holds the open issue, or to the
ad-hoc SME when the issue sits outside every scope and the ad-hoc SME was summoned to it,
so a human's follow-up reaches the agent that answered the summons. A comment that belongs
to one of the app's own agent sessions, the @mention that opened it or a reply in its
thread, is left to the session path above, so it yields one wake, not two.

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
    field_id,
    field_object,
    field_optional_object,
    field_optional_str,
)
from omnissiah.core.events import comment_reason, event_key
from omnissiah.core.mentions import mentions_any
from omnissiah.core.models import Event, WakeReason
from omnissiah.core.registry import ADHOC_AGENT_ID
from omnissiah.core.summons import Summons, SummonsKind

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping
    from datetime import datetime

    from omnissiah.core.models import Actor, AgentId, Comment, Issue, IssueKey, Scope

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
        issue_id=field_id(node, "id"),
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


def is_delegated_to(issue: Issue, app_id: str) -> bool:
    """Say whether an issue is delegated to an app user.

    Args:
        issue: The issue.
        app_id: The app user's ID.

    Returns:
        True if the app user is the issue's delegate.
    """
    return issue.delegate is not None and issue.delegate.actor_id == app_id


def delegation_summons(update: LinearIssueUpdated, source: str = LINEAR_SOURCE) -> Summons:
    """Describe an issue change that delegated the issue to the app.

    Args:
        update: The issue's change, after which the app is its delegate.
        source: The upstream stream name, as on `Event.source`.

    Returns:
        An `assignment` summons keyed by the issue's key and `updatedAt`, apart from the
        agent session Linear may also open for the delegation.
    """
    at = update.updated_at.astimezone(UTC)
    return Summons(
        kind=SummonsKind.ASSIGNMENT,
        issue=update.issue,
        upstream_id=at.isoformat(),
        occurred_at=at,
        source=source,
    )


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
        session_id=field_id(node, "id"),
        app_user_id=field_id(field_object(node, "appUser"), "id"),
        created_at=field_datetime(node, "createdAt"),
        issue=issue_from_node(issue),
        creator=optional_actor(node, "creator"),
        comment_id=None if comment is None else field_id(comment, "id"),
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
        activity_id=field_id(node, "id"),
        session=session,
        created_at=field_datetime(node, "createdAt"),
        author=optional_actor(node, "user"),
        body=body or "",
        stop=field_optional_str(node, "signal") == STOP_SIGNAL,
    )


def session_summons(change: LinearSessionCreated, source: str = LINEAR_SOURCE) -> Summons:
    """Describe a new agent session as a summons of the agent to its issue.

    Args:
        change: The session's creation.
        source: The upstream stream name, as on `Event.source`.

    Returns:
        A `mention` summons keyed by the comment for a session an @mention started, or a
        `delegation` summons keyed by the session for any other.
    """
    mention = change.comment_id
    return Summons(
        kind=SummonsKind.DELEGATION if mention is None else SummonsKind.MENTION,
        issue=change.issue,
        upstream_id=change.session_id if mention is None else mention,
        occurred_at=change.created_at,
        source=source,
        actor=change.creator,
        agent_session_id=change.session_id,
    )


def change_key(change: LinearChange, source: str = LINEAR_SOURCE) -> tuple[WakeReason, str]:
    """Work out a session change's reason and idempotency key.

    Args:
        change: The new session or prompt.
        source: The upstream stream name, as on `Event.source`.

    Returns:
        The reason and the event key, the same a session's summons or a prompt's events
        carry.
    """
    match change:
        case LinearPrompted():
            reason = WakeReason.STOP if change.stop else WakeReason.COMMENT
            return reason, event_key(reason, source, change.activity_id)
        case LinearSessionCreated():
            summons = session_summons(change, source)
            return summons.reason, event_key(summons.reason, source, *summons.key_parts)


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
    change: LinearPrompted, scopes: Mapping[AgentId, Scope], source: str = LINEAR_SOURCE
) -> list[Event]:
    """Turn a follow-up prompt in an agent session into the events it wakes.

    Every session of the app answered a summons, so a prompt on an issue outside every
    scope goes to the ad-hoc SME that answered it.

    Args:
        change: The prompt.
        scopes: Each agent's scope.
        source: The upstream stream name, as on `Event.source`.

    Returns:
        One event per agent whose scope contains the issue, or one for the ad-hoc SME
        when no scope does.
    """
    session = change.session
    reason, key = change_key(change, source)
    subject = change.body.strip().partition("\n")[0] or session.issue.title
    return [
        Event(
            event_id=key,
            agent_id=agent_id,
            reason=reason,
            occurred_at=change.created_at,
            subject=subject,
            actor=change.author,
            issue=session.issue.key,
            agent_session_id=session.session_id,
            source=source,
        )
        for agent_id in route(session.issue, scopes) or [ADHOC_AGENT_ID]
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
    return {field_id(field_object(session, "appUser"), "id")}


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


def _comment_reason(
    change: LinearCommented, me: Actor, me_url: str | None, aliases: Iterable[str] = ()
) -> WakeReason | None:
    """Classify a new comment.

    Linear resolves a mention only to a user's own handle, and an app user has no second
    one, so a mention alias is matched as text in the comment.

    Args:
        change: The comment.
        me: The actor Omnissiah acts as on Linear.
        me_url: That actor's profile URL, which a Linear mention of it links to.
        aliases: The installation's mention aliases, which mention the app as its own
            handle does.

    Returns:
        `mention` or `comment`, or None for a comment in one of Omnissiah's own agent
        sessions or one Omnissiah wrote.
    """
    if me.actor_id in change.session_apps:
        return None
    comment = change.comment
    linked = bool(me_url) and me_url in comment.body
    mentioned = linked or mentions_any(comment.body, aliases)
    mentions = {me.actor_id} if mentioned else set[str]()
    return comment_reason(comment, mentions, me)


def comment_summons(
    change: LinearCommented,
    me: Actor,
    *,
    me_url: str | None = None,
    source: str = LINEAR_SOURCE,
    aliases: Iterable[str] = (),
) -> Summons | None:
    """Describe a comment that @mentions the app as a summons of the agent to its issue.

    Args:
        change: The comment.
        me: The actor Omnissiah acts as on Linear.
        me_url: That actor's profile URL, which a Linear mention of it links to.
        source: The upstream stream name, as on `Event.source`.
        aliases: The installation's mention aliases, which mention the app as its own
            handle does.

    Returns:
        A `mention` summons keyed by the comment, or None for a comment that does not
        mention the app or that one of the app's agent sessions already carries.
    """
    if _comment_reason(change, me, me_url, aliases) is not WakeReason.MENTION:
        return None
    comment = change.comment
    return Summons(
        kind=SummonsKind.MENTION,
        issue=change.issue,
        upstream_id=comment.comment_id,
        occurred_at=comment.created_at.astimezone(UTC),
        source=source,
        actor=comment.author,
    )


def comment_events(  # noqa: PLR0913
    change: LinearCommented,
    scopes: Mapping[AgentId, Scope],
    me: Actor,
    *,
    me_url: str | None = None,
    summoned: Collection[IssueKey] = (),
    source: str = LINEAR_SOURCE,
    aliases: Iterable[str] = (),
) -> list[Event]:
    """Turn a new plain comment into the events it wakes.

    Args:
        change: The comment.
        scopes: Each agent's scope.
        me: The actor Omnissiah acts as on Linear.
        me_url: That actor's profile URL, which a Linear mention of it links to.
        summoned: The issues the ad-hoc SME was summoned to.
        source: The upstream stream name, as on `Event.source`.
        aliases: The installation's mention aliases, whose mention is a summons rather
            than a comment.

    Returns:
        One event per agent whose scope holds the open issue, or one for the ad-hoc SME
        when no scope does and it was summoned to the issue. Empty for a mention, which
        `comment_summons` describes, for a comment in one of Omnissiah's own agent
        sessions, for Omnissiah's own comment, and for an issue nobody watches.
    """
    reason = _comment_reason(change, me, me_url, aliases)
    if reason is not WakeReason.COMMENT or not is_open(change.issue):
        return []
    agents = holders(change.issue, scopes)
    if not agents and change.issue.key in summoned:
        agents = [ADHOC_AGENT_ID]
    comment = change.comment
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
        for agent_id in agents
    ]
