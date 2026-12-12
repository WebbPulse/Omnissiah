"""Local mode's Linear `EventSource`: polls sessions, prompts, issues and comments.

Each poll reads the agent sessions Linear most recently updated, newest first, until it
passes the cursor, the prompt activities created since the cursor, the issues updated
since the cursor, and the comments created since the cursor. They become summonses and
events through `omnissiah.adapters.linear.normalize`, the same path webhook ingress uses,
so a change carries one idempotency key however it was seen.

Only a summons wakes an SME for an issue, anywhere in the workspace: a new agent session
of the app, from an @mention or a delegation, an issue newly delegated to the app, or a
comment that @mentions it. Each summons goes to the summons router, which picks the scope
SME whose scope holds the issue or the ad-hoc SME, and remembers the issue. A summons
routed away from the issue's scope SMEs, as a cross-area @mention goes to the hub SME,
wakes that SME alone: the comment it came in wakes no scope SME, on this poll or a later
one, and every prompt in the agent session it opened, keyed by its own activity, wakes
that SME instead of the issue's scope SMEs (`omnissiah.core.summons.Reroutes`). An issue
entering a scope wakes nothing. An issue newly delegated to the app is recognized by the
issue stream; one whose agent session this poll also read is left to the session, so a
delegation wakes once.

The routing scopes are read again on every poll, so an SME that is resumed or newly
registered is routed from the next poll without a restart. A follow-up prompt in one of
the app's sessions wakes the agents whose scope holds the issue, or the ad-hoc SME when
none does. A plain comment on an open issue wakes the agents whose scope holds it, or the
ad-hoc SME when it was summoned to the issue, classified as on Standupless: never a
sign-off or advice request, which only the SME tools deliver.
This works with an API key as well as with an OAuth app actor, which has agent sessions.
A comment that belongs to one of the app's agent sessions is left to the session and
prompt streams. The first poll starts the comment stream at the clock and the issue stream
one settle window before it, rather than `lookback` ago, so the comments and delegations
already made are history.

The cursor is an opaque JSON string holding, for each stream, a `Mark`: the time the
next poll reads from and the ID and stamp of everything returned since, so a later poll
can ask for everything at or after it and still skip what it already returned; the
issues delegated to the app, so only a new delegation summons it. `LinearCursor` defines
it. The local runtime keeps it as local operational state, in a `CursorFile`, and saves it
only after the events are delivered. A cursor from an earlier version is upgraded in
place: the streams it lacks start at the clock.

No stream's mark passes `settle` before the poll that wrote it. Linear stamps
`createdAt` and `updatedAt` before a change is visible, so a change stamped earlier than
one already read can still appear; moving the mark to the newest time seen would skip it
for good. Each poll reads the settle window again and skips what the mark already holds,
so a change shown late wakes its agents once.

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
from omnissiah.adapters.linear.nodes import actor_from_node
from omnissiah.adapters.linear.normalize import (
    LINEAR_SOURCE,
    LinearCommented,
    LinearIssueUpdated,
    LinearPrompted,
    LinearSessionCreated,
    comment_events,
    comment_from_stream_node,
    comment_summons,
    delegation_summons,
    holders,
    is_delegated_to,
    issue_update_from_node,
    normalize,
    prompt_from_node,
    session_from_node,
    session_summons,
)
from omnissiah.adapters.linear.parse import (
    LinearResponseError,
    connection_next_cursor,
    connection_nodes,
    field_datetime,
    field_object,
    field_optional_str,
)
from omnissiah.adapters.marks import Mark, MarkError
from omnissiah.adapters.polling import PollLoop, PollSchedule, Pushback
from omnissiah.core.models import EventPage, IssueKey
from omnissiah.core.scheduling import drop_own_events, event_order
from omnissiah.core.summons import Reroutes, route_summons

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence

    from omnissiah.adapters.linear.client import LinearClient
    from omnissiah.adapters.polling import CursorFile, EventSink, PollTiming
    from omnissiah.core.interfaces import EventSource
    from omnissiah.core.mentions import AliasProvider
    from omnissiah.core.models import Actor, AgentId, Event, Scope
    from omnissiah.core.summons import Summons, SummonsRouter

type ScopeProvider = Callable[[], Awaitable[Mapping[AgentId, Scope]]]
type SummonedProvider = Callable[[], Awaitable[frozenset[IssueKey]]]

CURSOR_VERSION: Final = 4
UNTRACKED_CURSOR_VERSION: Final = 1
UNCOMMENTED_CURSOR_VERSION: Final = 2
SCOPED_CURSOR_VERSION: Final = 3
DEFAULT_LOOKBACK: Final = timedelta(hours=1)
DEFAULT_SETTLE: Final = timedelta(minutes=1)
DEFAULT_INTERVAL_SECONDS: Final = 30.0
MIN_INTERVAL_SECONDS: Final = 10.0
MAX_BACKOFF_SECONDS: Final = 900.0


class LinearCursorError(ValueError):
    """A poll cursor is not one this poller produced."""


@dataclass(frozen=True, slots=True)
class LinearCursor:
    """The poller's position in every stream.

    Attributes:
        sessions: How far new agent sessions have been read.
        prompts: How far prompt activities have been read.
        issues: How far issue updates have been read, by `updatedAt`, or None if no poll
            has read issues yet.
        comments: How far new comments have been read, or None if no poll has read
            comments yet.
        delegated: The UUIDs of the issues last seen delegated to the app.
    """

    sessions: Mark
    prompts: Mark
    issues: Mark | None = None
    comments: Mark | None = None
    delegated: frozenset[str] = frozenset()

    def encode(self) -> str:
        """Serialize the cursor.

        Returns:
            Compact JSON with sorted keys and IDs.
        """
        body: dict[str, object] = {
            "v": CURSOR_VERSION,
            "sessions": _mark_body(self.sessions),
            "prompts": _mark_body(self.prompts),
            "delegated": sorted(self.delegated),
        }
        if self.issues is not None:
            body["issues"] = _mark_body(self.issues)
        if self.comments is not None:
            body["comments"] = _mark_body(self.comments)
        return json.dumps(body, separators=(",", ":"), sort_keys=True)

    @classmethod
    def decode(cls, raw: str) -> LinearCursor:
        """Parse a cursor that `encode` produced, or that an earlier version did.

        A cursor from before issues were read for delegations carries no issue stream,
        and one from before comments were read carries no comment stream, so the poll
        that reads it starts that stream at the clock.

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
            SCOPED_CURSOR_VERSION,
            UNCOMMENTED_CURSOR_VERSION,
            UNTRACKED_CURSOR_VERSION,
        }:
            msg = f"unsupported cursor version {version!r}"
            raise LinearCursorError(msg)
        current = version == CURSOR_VERSION
        try:
            return cls(
                sessions=_mark_from(fields, "sessions"),
                prompts=_mark_from(fields, "prompts"),
                issues=_mark_from(fields, "issues") if current else None,
                comments=_mark_from(fields, "comments")
                if version >= SCOPED_CURSOR_VERSION
                else None,
                delegated=_strings(fields, "delegated") if current else frozenset(),
            )
        except (LinearResponseError, ValueError) as error:
            msg = f"cursor is malformed: {error}"
            raise LinearCursorError(msg) from error


def _mark_body(mark: Mark) -> dict[str, object]:
    """Convert a mark into its JSON body.

    Args:
        mark: The mark.

    Returns:
        The body, with the time and each kept entity's stamp in ISO 8601 UTC.
    """
    return {"at": mark.at.astimezone(UTC).isoformat(), "ids": mark.ids_body()}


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
    try:
        return Mark.parse(field_datetime(mark, "at"), mark.get("ids"))
    except MarkError as error:
        msg = f"cursor {key}: {error}"
        raise LinearCursorError(msg) from error


class LinearEventSource:
    """Polls Linear for summonses of the agent, session prompts and comments.

    A summons, from an agent session, a delegation or an @mention, goes to the summons
    router wherever its issue lives. Prompts and comments go to every agent whose scope
    contains the issue, with the scopes read again on every poll, or to the ad-hoc SME
    on an issue outside every scope that it answered. Sessions, prompts and comments the
    app caused itself are dropped. A first poll without a cursor starts `lookback`
    before the clock, so a fresh install does not replay Linear's history.
    """

    def __init__(  # noqa: PLR0913
        self,
        client: LinearClient,
        scopes: ScopeProvider,
        *,
        summons: SummonsRouter | None = None,
        summoned: SummonedProvider | None = None,
        aliases: AliasProvider | None = None,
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
            summons: Routes each summons to the SME it wakes and remembers it, or None to
                route it by `scopes` alone, ties by agent ID, remembering nothing.
            summoned: Returns the issues the ad-hoc SME was summoned to, read on every
                poll, or None for none.
            aliases: Returns the installation's mention aliases, read on every poll, whose
                mention in a comment summons the app as its own handle does; or None for
                none.
            source: The upstream stream name stamped on events, shared with webhook ingress.
            lookback: How far before the clock a poll without a cursor starts.
            settle: How long before a poll every stream is read again on the next one,
                so a change Linear stamped earlier but showed late is still seen.
            clock: Returns the current time, timezone-aware.
        """
        self._client = client
        self._scopes = scopes
        self._summons = summons
        self._summoned = summoned
        self._aliases = aliases
        self._source = source
        self._lookback = lookback
        self._settle = settle
        self._clock = clock
        self._viewer: tuple[Actor, str | None] | None = None
        self._reroutes = Reroutes()

    async def poll(self, cursor: str | None) -> EventPage:
        """Read the summonses, prompts and comments after a cursor.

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
        settled = started - self._settle
        scopes = dict(await self._scopes())
        me, me_url = await self._me()
        app_id = me.actor_id
        sessions = await self._new_sessions(position.sessions, app_id)
        prompts = await self._new_prompts(position.prompts, app_id)
        summonses = [session_summons(session, self._source) for session in sessions]
        events = [event for prompt in prompts for event in normalize(prompt, scopes, self._source)]
        if position.comments is None:
            comments = Mark(at=started)
        else:
            commented = await self._new_comments(position.comments)
            summoned = frozenset[IssueKey]() if self._summoned is None else await self._summoned()
            aliases = frozenset[str]() if self._aliases is None else await self._aliases()
            for change in commented:
                mention = comment_summons(
                    change, me, me_url=me_url, source=self._source, aliases=aliases
                )
                if mention is not None:
                    summonses.append(mention)
                events.extend(
                    comment_events(
                        change,
                        scopes,
                        me,
                        me_url=me_url,
                        summoned=summoned,
                        source=self._source,
                        aliases=aliases,
                    )
                )
            comments = position.comments.advance(
                [(c.comment.comment_id, c.comment.created_at) for c in commented], settled
            )
        delegated = position.delegated
        if position.issues is None:
            issues = Mark(at=settled)
        else:
            updates = await self._updated_issues(position.issues)
            sessioned = {
                summons.issue.key
                for summons in summonses
                if summons.agent_session_id is not None
                and (summons.actor is None or summons.actor.actor_id != app_id)
            }
            delegated, delegations = self._delegations(updates, delegated, sessioned, app_id)
            summonses.extend(delegations)
            issues = position.issues.advance([(u.issue_id, u.updated_at) for u in updates], settled)
        routed: list[Event] = []
        for summons in summonses:
            if summons.actor is not None and summons.actor.actor_id == app_id:
                continue
            event = await self._route(summons, scopes)
            self._reroutes.note(event, holders(summons.issue, scopes))
            routed.append(event)
        events = [*self._reroutes.keep(events), *routed]
        after = LinearCursor(
            sessions=position.sessions.advance(
                [(s.session_id, s.created_at) for s in sessions], settled
            ),
            prompts=position.prompts.advance(
                [(p.activity_id, p.created_at) for p in prompts], settled
            ),
            issues=issues,
            comments=comments,
            delegated=delegated,
        )
        return EventPage(
            events=tuple(sorted(drop_own_events(events, {app_id}), key=event_order)),
            cursor=after.encode(),
            has_more=False,
        )

    def _start(self) -> LinearCursor:
        """Build the cursor a first poll starts from.

        Returns:
            A cursor at `lookback` before now for the session and prompt streams.
        """
        mark = Mark(at=(self._clock() - self._lookback).astimezone(UTC))
        return LinearCursor(sessions=mark, prompts=mark)

    async def _route(self, summons: Summons, scopes: Mapping[AgentId, Scope]) -> Event:
        """Route one summons to the SME it wakes.

        Args:
            summons: The summons.
            scopes: Each agent's scope now, used when no summons router was given.

        Returns:
            The event that wakes the SME.
        """
        if self._summons is not None:
            return await self._summons(summons)
        return route_summons(summons, sorted(scopes.items()))

    def _delegations(
        self,
        updates: Sequence[LinearIssueUpdated],
        delegated: frozenset[str],
        sessioned: Collection[IssueKey],
        app_id: str,
    ) -> tuple[frozenset[str], list[Summons]]:
        """Find the issue changes that newly delegated an issue to the app.

        Args:
            updates: The issues changed since the last poll.
            delegated: The UUIDs of the issues delegated to the app before the changes.
            sessioned: The issues a session read by this poll, and not started by the
                app itself, already summons the agent to.
            app_id: The app user's ID.

        Returns:
            The UUIDs of the issues delegated to the app after the changes, and one
            summons for each issue newly delegated that no session read here is on.
        """
        now = set(delegated)
        found: list[Summons] = []
        for update in updates:
            if not is_delegated_to(update.issue, app_id):
                now.discard(update.issue_id)
                continue
            if update.issue_id in now:
                continue
            now.add(update.issue_id)
            if update.issue.key not in sessioned:
                found.append(delegation_summons(update, self._source))
        return frozenset(now), found

    async def _updated_issues(self, mark: Mark) -> list[LinearIssueUpdated]:
        """Read the issues created or changed since a mark, in any state.

        Closed issues are read too, so that taking a closed issue's delegation back is
        seen and a later delegation summons again.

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
