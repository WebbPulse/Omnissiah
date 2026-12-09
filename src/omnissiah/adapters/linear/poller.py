"""Local mode's Linear `EventSource`: polls agent sessions and prompts by time cursor.

Each poll reads the agent sessions Linear most recently updated, newest first, until it
passes the cursor, and the prompt activities created since the cursor. Both become events
through `omnissiah.adapters.linear.normalize`, the same path webhook ingress uses, so a
change carries one idempotency key however it was seen.

The routing scopes are read again on every poll, so an SME that is resumed or newly
registered is routed from the next poll without a restart. When an agent's scope grows,
each open issue that newly falls inside it sends one `issue_entered_scope` event, once.

The cursor is an opaque JSON string holding, for each stream, the newest creation time
seen and the IDs created at exactly that time, so a later poll can ask for everything at
or after it and still skip what it already returned, and the scopes the poll routed by.
The caller keeps it as local operational state, in a `CursorFile`, and saves it only
after the events are delivered.

At the default 30 second interval a steady-state poll costs two requests, about 240 an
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
from omnissiah.adapters.linear.normalize import (
    LINEAR_SOURCE,
    LinearChange,
    LinearPrompted,
    LinearSessionCreated,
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
    field_object,
    field_optional_object,
    field_str,
)
from omnissiah.adapters.linear.tracker import LinearTracker
from omnissiah.adapters.polling import PollLoop, PollSchedule, Pushback
from omnissiah.core.events import event_key
from omnissiah.core.models import AgentId, Event, EventPage, Scope, WakeReason
from omnissiah.core.scheduling import drop_own_events, event_order

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from omnissiah.adapters.linear.client import LinearClient
    from omnissiah.adapters.polling import CursorFile, EventSink, PollTiming
    from omnissiah.core.interfaces import EventSource

type ScopeProvider = Callable[[], Awaitable[Mapping[AgentId, Scope]]]

CURSOR_VERSION: Final = 1
DEFAULT_LOOKBACK: Final = timedelta(hours=1)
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


@dataclass(frozen=True, slots=True)
class LinearCursor:
    """The poller's position in both streams.

    Attributes:
        sessions: How far new agent sessions have been read.
        prompts: How far prompt activities have been read.
        scopes: Each agent's scope as the last poll routed by, or None if no poll has
            recorded them yet.
    """

    sessions: Mark
    prompts: Mark
    scopes: Mapping[AgentId, Scope] | None = None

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
        return json.dumps(body, separators=(",", ":"), sort_keys=True)

    @classmethod
    def decode(cls, raw: str) -> LinearCursor:
        """Parse a cursor that `encode` produced.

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
        if fields.get("v") != CURSOR_VERSION:
            msg = f"unsupported cursor version {fields.get('v')!r}"
            raise LinearCursorError(msg)
        try:
            return cls(
                sessions=_mark_from(fields, "sessions"),
                prompts=_mark_from(fields, "prompts"),
                scopes=_scopes_from(fields),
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
        msg = f"cursor scope {key} is not a list"
        raise LinearCursorError(msg)
    values = cast("list[object]", raw)
    if not all(isinstance(value, str) for value in values):
        msg = f"cursor scope {key} holds a non-string"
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
    """Polls Linear for new agent sessions and prompts addressed to this app.

    Events are routed to every agent whose scope contains the session's issue, with the
    scopes read again on every poll. Sessions and prompts the app caused itself are
    dropped. A first poll without a cursor starts `lookback` before the clock, so a fresh
    install does not replay Linear's history. Once a poll has recorded the scopes, an
    agent whose scope later grows gets one `issue_entered_scope` event for each open
    issue that newly falls inside it.
    """

    def __init__(
        self,
        client: LinearClient,
        scopes: ScopeProvider,
        *,
        source: str = LINEAR_SOURCE,
        lookback: timedelta = DEFAULT_LOOKBACK,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Create an event source.

        Args:
            client: The client that sends GraphQL operations to Linear.
            scopes: Returns each agent's scope, used to route events and read again on
                every poll.
            source: The upstream stream name stamped on events, shared with webhook ingress.
            lookback: How far before the clock a poll without a cursor starts.
            clock: Returns the current time, timezone-aware.
        """
        self._client = client
        self._tracker = LinearTracker(client)
        self._scopes = scopes
        self._source = source
        self._lookback = lookback
        self._clock = clock
        self._app_id: str | None = None

    async def poll(self, cursor: str | None) -> EventPage:
        """Read the sessions and prompts after a cursor.

        Args:
            cursor: The cursor from the previous page, or None to start `lookback` ago.

        Returns:
            The events, oldest first, and the cursor after them.

        Raises:
            LinearCursorError: If the cursor is not one this poller produced.
            LinearError: If a request to Linear fails.
        """
        position = self._start() if cursor is None else LinearCursor.decode(cursor)
        scopes = dict(await self._scopes())
        app_id = await self._viewer_id()
        sessions = await self._new_sessions(position.sessions, app_id)
        prompts = await self._new_prompts(position.prompts, app_id)
        changes: list[LinearChange] = [*sessions, *prompts]
        events = [event for change in changes for event in normalize(change, scopes, self._source)]
        if position.scopes is not None:
            events.extend(await self._entered(position.scopes, scopes))
        after = LinearCursor(
            sessions=position.sessions.advance([(s.session_id, s.created_at) for s in sessions]),
            prompts=position.prompts.advance([(p.activity_id, p.created_at) for p in prompts]),
            scopes=scopes,
        )
        own = drop_own_events(events, {app_id})
        return EventPage(
            events=tuple(sorted(own, key=event_order)), cursor=after.encode(), has_more=False
        )

    def _start(self) -> LinearCursor:
        """Build the cursor a first poll starts from.

        Returns:
            A cursor at `lookback` before now for both streams.
        """
        mark = Mark(at=(self._clock() - self._lookback).astimezone(UTC))
        return LinearCursor(sessions=mark, prompts=mark)

    async def _entered(
        self, before: Mapping[AgentId, Scope], now: Mapping[AgentId, Scope]
    ) -> list[Event]:
        """Describe the open issues that newly fell inside an agent's scope.

        Args:
            before: Each agent's scope as the last poll routed by.
            now: Each agent's scope now.

        Returns:
            One `issue_entered_scope` event per agent for each open issue inside its scope
            now that was outside it before, or that belongs to an agent not routed before.
        """
        at = self._clock().astimezone(UTC)
        events: list[Event] = []
        for agent_id, scope in sorted(now.items()):
            previous = before.get(agent_id)
            if previous == scope:
                continue
            for issue in await self._tracker.list_scope(scope):
                if previous is not None and previous.contains(issue):
                    continue
                reason = WakeReason.ISSUE_ENTERED_SCOPE
                events.append(
                    Event(
                        event_id=event_key(
                            reason, self._source, issue.key, agent_id, at.isoformat()
                        ),
                        agent_id=agent_id,
                        reason=reason,
                        occurred_at=at,
                        subject=issue.title,
                        issue=issue.key,
                        source=self._source,
                    )
                )
        return events

    async def _viewer_id(self) -> str:
        """Return the app user's ID.

        Returns:
            The ID, fetched once and then cached.
        """
        if self._app_id is None:
            data = await self._client.execute("Viewer", queries.VIEWER)
            self._app_id = field_str(field_object(data, "viewer"), "id")
        return self._app_id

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
