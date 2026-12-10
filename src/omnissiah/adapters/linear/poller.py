"""Local mode's Linear `EventSource`: polls sessions, prompts, issues and comments.

Each poll reads the agent sessions Linear most recently updated, newest first, until it
passes the cursor, the prompt activities created since the cursor, the issues updated
since the cursor, and the comments created since the cursor. They become events through
`omnissiah.adapters.linear.normalize`, the same path webhook ingress uses, so a change
carries one idempotency key however it was seen.

The routing scopes are read again on every poll, so an SME that is resumed or newly
registered is routed from the next poll without a restart. The poller tracks which
agents' scopes hold each open issue. When an issue is created inside a scope, moved into
one by a team, project or label change, or reopened, each agent that newly holds it gets
one `issue_entered_scope` event keyed by the issue's `updatedAt`, matching the
Standupless poller. When an agent's scope grows, each open issue that newly falls inside
it sends one `issue_entered_scope` event, once. The first poll reads every scope to learn
who holds what and sends none of these, so a fresh install does not wake every SME.

Every new comment on an open issue inside a scope wakes its agents, classified as on
Standupless: a `mention` of the app or a plain `comment`, never a sign-off or advice
request, which only the SME tools deliver.
This works with an API key as well as with an OAuth app actor, which has agent sessions.
A comment that belongs to one of the app's agent sessions is left to the session and
prompt streams. The first poll starts the comment stream at the clock rather than
`lookback` ago, so the comments already written are history.

The cursor is an opaque JSON string holding, for each stream, the newest time seen and
the IDs seen at exactly that time, so a later poll can ask for everything at or after it
and still skip what it already returned; the scopes the poll routed by; and the agents
holding each tracked issue. The caller keeps it as local operational state, in a
`CursorFile`, and saves it only after the events are delivered. A cursor from before
issues were tracked is upgraded in place by reading every scope once, and one from
before comments were read starts the comment stream at the clock.

The issue stream's mark never passes `settle` before the poll that wrote it. Linear
stamps `updatedAt` before a change is visible, so a change stamped earlier than one
already read can still appear; moving the mark to the newest time seen would skip it for
good. Reading the window again is harmless, because an issue only wakes an agent that
does not already hold it.

At the default 30 second interval a steady-state poll costs four requests, about 480 an
hour, well inside the 2,500 an hour a personal API key gets and the 5,000 an OAuth app
gets. `linear_poll_loop` backs off exponentially on errors and waits at least as long as Linear's
Retry-After when rate limited.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, cast

from omnissiah.adapters.linear import queries
from omnissiah.adapters.linear.client import LinearError, LinearRateLimitedError
from omnissiah.adapters.linear.nodes import actor_from_node, is_open, issue_from_node, scope_filter
from omnissiah.adapters.linear.normalize import (
    LINEAR_SOURCE,
    LinearChange,
    LinearCommented,
    LinearIssueUpdated,
    LinearPrompted,
    LinearSessionCreated,
    comment_events,
    comment_from_stream_node,
    holders,
    issue_entered,
    issue_update_from_node,
    normalize,
    prompt_from_node,
    session_from_node,
)
from omnissiah.adapters.linear.parse import (
    LinearResponseError,
    as_object,
    connection_next_cursor,
    connection_nodes,
    field_datetime,
    field_id,
    field_object,
    field_optional_object,
    field_optional_str,
)
from omnissiah.adapters.polling import PollLoop, PollSchedule, Pushback
from omnissiah.core.events import event_key
from omnissiah.core.models import AgentId, Event, EventPage, IssueKey, Scope, WakeReason
from omnissiah.core.scheduling import drop_own_events, event_order

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from omnissiah.adapters.linear.client import LinearClient
    from omnissiah.adapters.polling import CursorFile, EventSink, PollTiming
    from omnissiah.core.interfaces import EventSource
    from omnissiah.core.models import Actor, Issue

type ScopeProvider = Callable[[], Awaitable[Mapping[AgentId, Scope]]]

CURSOR_VERSION: Final = 3
UNTRACKED_CURSOR_VERSION: Final = 1
UNCOMMENTED_CURSOR_VERSION: Final = 2
DEFAULT_LOOKBACK: Final = timedelta(hours=1)
DEFAULT_SETTLE: Final = timedelta(minutes=1)
DEFAULT_INTERVAL_SECONDS: Final = 30.0
MIN_INTERVAL_SECONDS: Final = 10.0
MAX_BACKOFF_SECONDS: Final = 900.0


class LinearCursorError(ValueError):
    """A poll cursor is not one this poller produced."""


@dataclass(frozen=True, slots=True)
class Mark:
    """How far one stream has been read.

    Attributes:
        at: The newest creation time returned so far.
        ids: The IDs of the entities created at exactly `at` that were returned.
    """

    at: datetime
    ids: frozenset[str] = frozenset()

    def is_new(self, entity_id: str, created_at: datetime) -> bool:
        """Report whether an entity has not been returned yet.

        Args:
            entity_id: The entity's ID.
            created_at: When the entity was created.

        Returns:
            True if it was created after the mark, or at it under an unseen ID.
        """
        return created_at > self.at or (created_at == self.at and entity_id not in self.ids)

    def advance(self, seen: Sequence[tuple[str, datetime]]) -> Mark:
        """Move the mark past newly returned entities.

        Args:
            seen: The ID and creation time of each entity just returned.

        Returns:
            The mark at the newest creation time, with every ID created at it.
        """
        newest = max([self.at, *(created_at for _, created_at in seen)])
        ids = {entity_id for entity_id, created_at in seen if created_at == newest}
        if newest == self.at:
            ids |= self.ids
        return Mark(at=newest, ids=frozenset(ids))

    def held_to(self, limit: datetime) -> Mark:
        """Keep the mark from passing a time, so what is read again from there is reread.

        Args:
            limit: The latest time the mark may stand at.

        Returns:
            This mark if it is not past `limit`, otherwise a mark at `limit` with no IDs.
        """
        if self.at <= limit:
            return self
        return Mark(at=limit)


@dataclass(frozen=True, slots=True)
class Held:
    """An open issue inside at least one agent's scope.

    Attributes:
        key: The issue's key when last seen.
        agents: The agents whose scope holds it, sorted.
    """

    key: IssueKey
    agents: tuple[AgentId, ...]


@dataclass(frozen=True, slots=True)
class LinearCursor:
    """The poller's position in every stream.

    Attributes:
        sessions: How far new agent sessions have been read.
        prompts: How far prompt activities have been read.
        scopes: Each agent's scope as the last poll routed by, or None if no poll has
            recorded them yet.
        issues: How far issue updates have been read, by `updatedAt`, or None if no poll
            has tracked issues yet.
        held: The agents holding each open issue inside a scope, by issue UUID, or None
            if no poll has tracked issues yet.
        comments: How far new comments have been read, or None if no poll has read
            comments yet.
    """

    sessions: Mark
    prompts: Mark
    scopes: Mapping[AgentId, Scope] | None = None
    issues: Mark | None = None
    held: Mapping[str, Held] | None = None
    comments: Mark | None = None

    def encode(self) -> str:
        """Serialize the cursor.

        Returns:
            Compact JSON with sorted keys and IDs.
        """
        body: dict[str, object] = {
            "v": CURSOR_VERSION,
            "sessions": _mark_body(self.sessions),
            "prompts": _mark_body(self.prompts),
        }
        if self.scopes is not None:
            body["scopes"] = {
                agent_id: _scope_body(scope) for agent_id, scope in self.scopes.items()
            }
        if self.issues is not None:
            body["issues"] = _mark_body(self.issues)
        if self.comments is not None:
            body["comments"] = _mark_body(self.comments)
        if self.held is not None:
            body["held"] = {
                issue_id: {"key": entry.key, "agents": list(entry.agents)}
                for issue_id, entry in self.held.items()
            }
        return json.dumps(body, separators=(",", ":"), sort_keys=True)

    @classmethod
    def decode(cls, raw: str) -> LinearCursor:
        """Parse a cursor that `encode` produced.

        A cursor from before issues were tracked carries no issue stream, so the poll
        that reads it learns who holds what afresh. One from before comments were read
        carries no comment stream, so the poll that reads it starts that stream.

        Args:
            raw: The serialized cursor.

        Returns:
            The cursor.

        Raises:
            LinearCursorError: If the cursor is malformed or of another version.
        """
        try:
            body = cast("object", json.loads(raw))
        except ValueError as error:
            msg = "cursor is not JSON"
            raise LinearCursorError(msg) from error
        if not isinstance(body, dict):
            msg = "cursor is not an object"
            raise LinearCursorError(msg)
        fields = cast("dict[str, object]", body)
        version = fields.get("v")
        if not isinstance(version, int) or version not in {
            CURSOR_VERSION,
            UNCOMMENTED_CURSOR_VERSION,
            UNTRACKED_CURSOR_VERSION,
        }:
            msg = f"unsupported cursor version {version!r}"
            raise LinearCursorError(msg)
        tracked = version != UNTRACKED_CURSOR_VERSION
        try:
            return cls(
                sessions=_mark_from(fields, "sessions"),
                prompts=_mark_from(fields, "prompts"),
                scopes=_scopes_from(fields),
                issues=_mark_from(fields, "issues") if tracked else None,
                held=_held_from(fields) if tracked else None,
                comments=_mark_from(fields, "comments") if version == CURSOR_VERSION else None,
            )
        except (LinearResponseError, ValueError) as error:
            msg = f"cursor is malformed: {error}"
            raise LinearCursorError(msg) from error


def _mark_body(mark: Mark) -> dict[str, object]:
    """Convert a mark into its JSON body.

    Args:
        mark: The mark.

    Returns:
        The body, with the time in ISO 8601 UTC and the IDs sorted.
    """
    return {"at": mark.at.astimezone(UTC).isoformat(), "ids": sorted(mark.ids)}


def _scope_body(scope: Scope) -> dict[str, list[str]]:
    """Convert a scope into its JSON body.

    Args:
        scope: The scope.

    Returns:
        The body, with each constraint's values sorted.
    """
    return {
        "team_keys": sorted(scope.team_keys),
        "project_ids": sorted(scope.project_ids),
        "labels": sorted(scope.labels),
    }


def _scopes_from(body: Mapping[str, object]) -> dict[AgentId, Scope] | None:
    """Read the recorded scopes from a cursor's JSON body.

    Args:
        body: The cursor's body.

    Returns:
        Each agent's scope, or None for a cursor written before scopes were recorded.

    Raises:
        LinearCursorError: If a scope is malformed.
        LinearResponseError: If the scopes field is not an object.
        ValueError: If a scope sets no constraint.
    """
    recorded = field_optional_object(body, "scopes")
    if recorded is None:
        return None
    return {AgentId(agent_id): _scope_from(raw) for agent_id, raw in recorded.items()}


def _held_from(body: Mapping[str, object]) -> dict[str, Held]:
    """Read the tracked issues from a cursor's JSON body.

    Args:
        body: The cursor's body.

    Returns:
        The agents holding each tracked issue, by issue UUID.

    Raises:
        LinearCursorError: If an entry is malformed.
        LinearResponseError: If the field or an entry is not an object.
    """
    held: dict[str, Held] = {}
    for issue_id, raw in field_object(body, "held").items():
        entry = as_object(raw, "cursor held issue")
        held[issue_id] = Held(
            key=IssueKey(field_id(entry, "key")),
            agents=tuple(AgentId(agent_id) for agent_id in sorted(_strings(entry, "agents"))),
        )
    return held


def _scope_from(raw: object) -> Scope:
    """Read one recorded scope from a cursor's JSON body.

    Args:
        raw: The scope's JSON body.

    Returns:
        The scope.

    Raises:
        LinearResponseError: If the body is not an object.
        ValueError: If the scope sets no constraint.
    """
    body = as_object(raw, "cursor scope")
    return Scope(
        team_keys=_strings(body, "team_keys"),
        project_ids=_strings(body, "project_ids"),
        labels=_strings(body, "labels"),
    )


def _strings(body: Mapping[str, object], key: str) -> frozenset[str]:
    """Read a list of strings from a cursor's JSON body.

    Args:
        body: The object holding the list.
        key: The list's field.

    Returns:
        The strings.

    Raises:
        LinearCursorError: If the field is not a list of strings.
    """
    raw = body.get(key)
    if not isinstance(raw, list):
        msg = f"cursor {key} is not a list"
        raise LinearCursorError(msg)
    values = cast("list[object]", raw)
    if not all(isinstance(value, str) for value in values):
        msg = f"cursor {key} holds a non-string"
        raise LinearCursorError(msg)
    return frozenset(cast("list[str]", values))


def _mark_from(body: Mapping[str, object], key: str) -> Mark:
    """Read a mark from a cursor's JSON body.

    Args:
        body: The cursor's body.
        key: The stream's field.

    Returns:
        The mark.

    Raises:
        LinearCursorError: If the mark is malformed.
        LinearResponseError: If its time is not a timezone-aware timestamp.
    """
    mark = field_object(body, key)
    raw_ids = mark.get("ids")
    if not isinstance(raw_ids, list):
        msg = f"cursor {key}.ids is not a list"
        raise LinearCursorError(msg)
    ids = cast("list[object]", raw_ids)
    if not all(isinstance(entity_id, str) for entity_id in ids):
        msg = f"cursor {key}.ids holds a non-string"
        raise LinearCursorError(msg)
    return Mark(
        at=field_datetime(mark, "at").astimezone(UTC),
        ids=frozenset(cast("list[str]", ids)),
    )


class LinearEventSource:
    """Polls Linear for agent sessions, prompts and issues entering an agent's scope.

    Events are routed to every agent whose scope contains the issue, with the scopes
    read again on every poll. Sessions and prompts the app caused itself are dropped. A
    first poll without a cursor starts `lookback` before the clock, so a fresh install
    does not replay Linear's history, and reads every scope to learn which agents hold
    which open issues without waking them. From then on an issue created in a scope,
    moved into one or reopened wakes each agent that newly holds it once, and an agent
    whose scope grows gets one `issue_entered_scope` event for each open issue that
    newly falls inside it.
    """

    def __init__(  # noqa: PLR0913
        self,
        client: LinearClient,
        scopes: ScopeProvider,
        *,
        source: str = LINEAR_SOURCE,
        lookback: timedelta = DEFAULT_LOOKBACK,
        settle: timedelta = DEFAULT_SETTLE,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Create an event source.

        Args:
            client: The client that sends GraphQL operations to Linear.
            scopes: Returns each agent's scope, used to route events and read again on
                every poll.
            source: The upstream stream name stamped on events, shared with webhook ingress.
            lookback: How far before the clock a poll without a cursor starts.
            settle: How long before a poll the issue stream is read again on the next
                one, so a change Linear stamped earlier but showed late is still seen.
            clock: Returns the current time, timezone-aware.
        """
        self._client = client
        self._scopes = scopes
        self._source = source
        self._lookback = lookback
        self._settle = settle
        self._clock = clock
        self._viewer: tuple[Actor, str | None] | None = None

    async def poll(self, cursor: str | None) -> EventPage:
        """Read the sessions, prompts and issue changes after a cursor.

        Args:
            cursor: The cursor from the previous page, or None to start `lookback` ago.

        Returns:
            The events, oldest first, and the cursor after them.

        Raises:
            LinearCursorError: If the cursor is not one this poller produced.
            LinearError: If a request to Linear fails.
        """
        position = self._start() if cursor is None else LinearCursor.decode(cursor)
        started = self._clock().astimezone(UTC)
        scopes = dict(await self._scopes())
        me, me_url = await self._me()
        app_id = me.actor_id
        sessions = await self._new_sessions(position.sessions, app_id)
        prompts = await self._new_prompts(position.prompts, app_id)
        changes: list[LinearChange] = [*sessions, *prompts]
        events = drop_own_events(
            [event for change in changes for event in normalize(change, scopes, self._source)],
            {app_id},
        )
        if position.comments is None:
            comments = Mark(at=started)
        else:
            commented = await self._new_comments(position.comments)
            events.extend(
                event
                for change in commented
                for event in comment_events(change, scopes, me, me_url=me_url, source=self._source)
            )
            comments = position.comments.advance(
                [(c.comment.comment_id, c.comment.created_at) for c in commented]
            )
        held, entered = await self._rescope(position, scopes)
        events.extend(entered)
        settled = started - self._settle
        if position.issues is None or position.held is None:
            issues = Mark(at=settled)
        else:
            updates = await self._updated_issues(position.issues)
            events.extend(self._moved(updates, scopes, held))
            issues = position.issues.advance([(u.issue_id, u.updated_at) for u in updates])
            issues = issues.held_to(max(position.issues.at, settled))
        after = LinearCursor(
            sessions=position.sessions.advance([(s.session_id, s.created_at) for s in sessions]),
            prompts=position.prompts.advance([(p.activity_id, p.created_at) for p in prompts]),
            scopes=scopes,
            issues=issues,
            held=held,
            comments=comments,
        )
        return EventPage(
            events=tuple(sorted(events, key=event_order)), cursor=after.encode(), has_more=False
        )

    def _start(self) -> LinearCursor:
        """Build the cursor a first poll starts from.

        Returns:
            A cursor at `lookback` before now for both streams.
        """
        mark = Mark(at=(self._clock() - self._lookback).astimezone(UTC))
        return LinearCursor(sessions=mark, prompts=mark)

    async def _rescope(
        self, position: LinearCursor, scopes: Mapping[AgentId, Scope]
    ) -> tuple[dict[str, Held], list[Event]]:
        """Bring the tracked issues up to date with the agents' scopes.

        Without tracked issues, as on the first poll, every scope is read and nothing
        wakes. Otherwise only the scopes that changed are read again, and each open issue
        inside an agent's scope now that was outside it before, or that belongs to an
        agent not routed before, sends one `issue_entered_scope` event.

        Args:
            position: The cursor the poll started from.
            scopes: Each agent's scope now.

        Returns:
            The agents holding each tracked issue, and the events for issues that fell
            inside a grown scope.
        """
        at = self._clock().astimezone(UTC)
        before = position.scopes
        tracking = position.held is not None
        held = _release(position.held or {}, lambda agent_id: agent_id not in scopes)
        events: list[Event] = []
        for agent_id, scope in sorted(scopes.items()):
            previous = None if before is None else before.get(agent_id)
            if tracking and previous == scope:
                continue
            held = _release(held, lambda holder, agent=agent_id: holder == agent)
            for issue_id, issue in await self._list_scope(scope):
                _hold(held, issue_id, issue, agent_id)
                if before is None or previous == scope:
                    continue
                if previous is not None and previous.contains(issue):
                    continue
                events.append(self._scope_grew(issue, agent_id, at))
        return held, events

    def _scope_grew(self, issue: Issue, agent_id: AgentId, at: datetime) -> Event:
        """Describe an open issue that fell inside an agent's grown scope.

        Args:
            issue: The issue.
            agent_id: The agent whose scope grew.
            at: When the poll saw the scope change.

        Returns:
            The `issue_entered_scope` event, keyed by the time the poll saw it.
        """
        reason = WakeReason.ISSUE_ENTERED_SCOPE
        return Event(
            event_id=event_key(reason, self._source, issue.key, agent_id, at.isoformat()),
            agent_id=agent_id,
            reason=reason,
            occurred_at=at,
            subject=issue.title,
            issue=issue.key,
            source=self._source,
        )

    def _moved(
        self,
        updates: Sequence[LinearIssueUpdated],
        scopes: Mapping[AgentId, Scope],
        held: dict[str, Held],
    ) -> list[Event]:
        """Describe the issue changes that put an open issue inside a scope.

        Updates `held` in place to match each issue's state after the change.

        Args:
            updates: The issues changed since the last poll.
            scopes: Each agent's scope now.
            held: The agents holding each tracked issue before the changes.

        Returns:
            One `issue_entered_scope` event per agent that newly holds a changed issue.
        """
        events: list[Event] = []
        for update in updates:
            entry = held.get(update.issue_id)
            before = () if entry is None else entry.agents
            events.extend(issue_entered(update, before, scopes, self._source))
            now = holders(update.issue, scopes)
            if now:
                held[update.issue_id] = Held(key=update.issue.key, agents=tuple(now))
            else:
                held.pop(update.issue_id, None)
        return events

    async def _list_scope(self, scope: Scope) -> list[tuple[str, Issue]]:
        """Read the open issues inside a scope.

        Args:
            scope: The scope.

        Returns:
            Each open issue inside it, with its UUID.
        """
        found: list[tuple[str, Issue]] = []
        after: str | None = None
        while True:
            data = await self._client.execute(
                "Issues", queries.ISSUES, {"filter": scope_filter(scope), "after": after}
            )
            for node in connection_nodes(data, "issues"):
                issue = issue_from_node(node)
                if is_open(issue) and scope.contains(issue):
                    found.append((field_id(node, "id"), issue))
            after = connection_next_cursor(data, "issues")
            if after is None:
                return found

    async def _updated_issues(self, mark: Mark) -> list[LinearIssueUpdated]:
        """Read the issues created or changed since a mark, in any state.

        Closed issues are read too, so that closing an issue releases it and reopening
        it later counts as entering a scope.

        Args:
            mark: How far issue updates have been read.

        Returns:
            Each issue's latest change not returned before.
        """
        found: list[LinearIssueUpdated] = []
        after: str | None = None
        since = mark.at.astimezone(UTC).isoformat()
        while True:
            data = await self._client.execute(
                "UpdatedIssues", queries.UPDATED_ISSUES, {"since": since, "after": after}
            )
            for node in connection_nodes(data, "issues"):
                update = issue_update_from_node(node)
                if mark.is_new(update.issue_id, update.updated_at):
                    found.append(update)
            after = connection_next_cursor(data, "issues")
            if after is None:
                return found

    async def _me(self) -> tuple[Actor, str | None]:
        """Return the actor Omnissiah acts as on Linear, and its profile URL.

        Returns:
            The actor and its profile URL, if Linear reports one, fetched once and then
            cached.
        """
        if self._viewer is None:
            data = await self._client.execute("Viewer", queries.VIEWER_PROFILE)
            viewer = field_object(data, "viewer")
            self._viewer = (actor_from_node(viewer), field_optional_str(viewer, "url"))
        return self._viewer

    async def _new_comments(self, mark: Mark) -> list[LinearCommented]:
        """Read the comments on issues created since a mark.

        Args:
            mark: How far comments have been read.

        Returns:
            The new comments, oldest first.
        """
        found: list[LinearCommented] = []
        after: str | None = None
        since = mark.at.astimezone(UTC).isoformat()
        while True:
            data = await self._client.execute(
                "NewComments", queries.NEW_COMMENTS, {"since": since, "after": after}
            )
            for node in connection_nodes(data, "comments"):
                change = comment_from_stream_node(node)
                if change is not None and mark.is_new(
                    change.comment.comment_id, change.comment.created_at
                ):
                    found.append(change)
            after = connection_next_cursor(data, "comments")
            if after is None:
                return sorted(found, key=lambda change: change.comment.created_at)

    async def _new_sessions(self, mark: Mark, app_id: str) -> list[LinearSessionCreated]:
        """Read this app's sessions created since a mark.

        Linear lists sessions newest-updated first, so paging stops at the first session
        last updated before the mark: nothing after it can have been created since.

        Args:
            mark: How far sessions have been read.
            app_id: The app user that must own each session.

        Returns:
            The new sessions.
        """
        found: list[LinearSessionCreated] = []
        after: str | None = None
        while True:
            data = await self._client.execute(
                "UpdatedAgentSessions", queries.UPDATED_AGENT_SESSIONS, {"after": after}
            )
            for node in connection_nodes(data, "agentSessions"):
                if field_datetime(node, "updatedAt") < mark.at:
                    return found
                session = session_from_node(node)
                if (
                    session is not None
                    and session.app_user_id == app_id
                    and mark.is_new(session.session_id, session.created_at)
                ):
                    found.append(session)
            after = connection_next_cursor(data, "agentSessions")
            if after is None:
                return found

    async def _new_prompts(self, mark: Mark, app_id: str) -> list[LinearPrompted]:
        """Read prompts sent into this app's sessions since a mark.

        Args:
            mark: How far prompts have been read.
            app_id: The app user that must own each prompt's session.

        Returns:
            The new prompts.
        """
        found: list[LinearPrompted] = []
        after: str | None = None
        since = mark.at.astimezone(UTC).isoformat()
        while True:
            data = await self._client.execute(
                "PromptActivities", queries.PROMPT_ACTIVITIES, {"since": since, "after": after}
            )
            for node in connection_nodes(data, "agentActivities"):
                prompt = prompt_from_node(node)
                if (
                    prompt is not None
                    and prompt.session.app_user_id == app_id
                    and mark.is_new(prompt.activity_id, prompt.created_at)
                ):
                    found.append(prompt)
            after = connection_next_cursor(data, "agentActivities")
            if after is None:
                return found


def _release(held: Mapping[str, Held], drop: Callable[[AgentId], bool]) -> dict[str, Held]:
    """Remove agents from the tracked issues, forgetting issues no agent holds.

    Args:
        held: The agents holding each tracked issue.
        drop: Says which agents to remove.

    Returns:
        A new map without those agents.
    """
    kept: dict[str, Held] = {}
    for issue_id, entry in held.items():
        agents = tuple(agent_id for agent_id in entry.agents if not drop(agent_id))
        if agents:
            kept[issue_id] = Held(key=entry.key, agents=agents)
    return kept


def _hold(held: dict[str, Held], issue_id: str, issue: Issue, agent_id: AgentId) -> None:
    """Record that an agent's scope holds an issue.

    Args:
        held: The agents holding each tracked issue, updated in place.
        issue_id: The issue's UUID.
        issue: The issue.
        agent_id: The agent.
    """
    entry = held.get(issue_id)
    agents = {agent_id} if entry is None else {*entry.agents, agent_id}
    held[issue_id] = Held(key=issue.key, agents=tuple(sorted(agents)))


def linear_pushback(error: Exception) -> Pushback | None:
    """Say which errors from a Linear poll are worth retrying.

    Args:
        error: The error the poll raised.

    Returns:
        Pushback carrying Linear's Retry-After for a rate limit, plain pushback for any
        other Linear failure, or None for an error retrying cannot fix.
    """
    if isinstance(error, LinearRateLimitedError):
        return Pushback(cause=str(error), retry_after=timedelta(seconds=error.retry_after))
    if isinstance(error, (LinearError, LinearResponseError)):
        return Pushback(cause=str(error))
    return None


def linear_poll_loop(  # noqa: PLR0913
    source: EventSource,
    cursors: CursorFile,
    sink: EventSink,
    *,
    interval: float = DEFAULT_INTERVAL_SECONDS,
    max_backoff: float = MAX_BACKOFF_SECONDS,
    timing: PollTiming | None = None,
) -> PollLoop:
    """Build the poll loop for a Linear event source.

    Errors from Linear back off exponentially from the interval up to `max_backoff`,
    and a rate limit waits at least as long as Linear asks.

    Args:
        source: The event source to poll.
        cursors: Where the cursor is kept between polls and restarts.
        sink: Enqueues a page's events; the cursor advances only once it returns.
        interval: The seconds between polls when nothing is wrong.
        max_backoff: The most seconds to wait after repeated errors.
        timing: The clock and sleep to use, or None for the system's.

    Returns:
        The loop.

    Raises:
        ValueError: If the interval is under `MIN_INTERVAL_SECONDS`, which keeps the
            poller inside Linear's free-tier rate limits.
    """
    if interval < MIN_INTERVAL_SECONDS:
        msg = f"the poll interval must be at least {MIN_INTERVAL_SECONDS:.0f}s"
        raise ValueError(msg)
    schedule = PollSchedule(
        interval=timedelta(seconds=interval),
        min_backoff=timedelta(seconds=interval),
        max_backoff=timedelta(seconds=max(max_backoff, interval)),
    )
    return PollLoop(
        source, cursors, sink, classify=linear_pushback, schedule=schedule, timing=timing
    )
