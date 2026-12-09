"""The local-mode `EventSource` for Standupless: polls the workspace and emits events.

Each poll reads what changed in the workspace's open issues, through the issue list's
delta read (`updated_since`), and the new comments on every issue inside an agent's
scope. It turns them into normalized events, each keyed by `event_key` from upstream
identifiers alone, so a later webhook path produces the same keys:

- `issue_entered_scope` when an open issue newly falls inside an agent's scope: it was
  created there, moved there by a team, project or label change, or reopened. Keyed by
  issue key, agent ID and the issue's `updated_at`.
- `signoff_requested` or `advice_requested` for a comment carrying `SIGNOFF_MARKER` or
  `ADVICE_MARKER`, `mention` for a comment that mentions Omnissiah's own actor, and
  `comment` for any other comment. Each is keyed by comment ID. Omnissiah's own comments
  are dropped, except requests, which one SME posts for another.

Every agent whose scope holds the issue gets its own copy of the event.

All poll state lives in the cursor the poll returns, an opaque versioned JSON string:
the delta read's `synced_at`, each agent's scope, and for every tracked issue its key,
the agents holding it and the newest comments seen. `CursorFile` keeps it on disk and
the loop from `standupless_poll_loop` saves it only after the events are handed off, so
a restart neither replays nor misses events. The first poll, or a poll after a scope
changes or the API asks for a resync, reads the open issues in full; the first one
treats the comments already on an issue as history rather than as events.

The API key is resolved before every request and sent only in its header; it never
reaches the cursor, a log line or an error message.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Self, cast
from urllib.parse import quote

import httpx

from omnissiah.adapters.polling import PollLoop, Pushback
from omnissiah.adapters.standupless._http import QueryValue, StanduplessRateLimitError
from omnissiah.adapters.standupless._wire import (
    JsonObject,
    StanduplessAPIError,
    flag,
    objects,
    optional_string,
    string,
    strings,
    timestamp,
)
from omnissiah.adapters.standupless.tracker import (
    CLOSED_CATEGORIES,
    PAGE_LIMIT,
    StanduplessTracker,
)
from omnissiah.core.events import event_key
from omnissiah.core.models import (
    Actor,
    AgentId,
    Event,
    EventPage,
    IssueKey,
    WakeReason,
)
from omnissiah.core.scheduling import event_order

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from types import TracebackType

    from omnissiah.adapters.polling import CursorFile, EventSink, PollSchedule, PollTiming
    from omnissiah.adapters.standupless.tracker import StanduplessConfig
    from omnissiah.core.interfaces import CredentialProvider, EventSource
    from omnissiah.core.models import Comment, Issue, Scope

SIGNOFF_MARKER = "<!-- omnissiah:signoff-request -->"
ADVICE_MARKER = "<!-- omnissiah:advice-request -->"
SOURCE_PREFIX = "standupless:"
CURSOR_VERSION = 1

type ScopeProvider = Callable[[], Awaitable[Mapping[AgentId, Scope]]]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Tracked:
    """An open issue inside at least one agent's scope.

    Attributes:
        key: The issue's key.
        title: The issue's title, used as its events' subject.
        agents: The agents whose scope holds the issue, sorted.
        seen_at: When the newest comment already seen was created, or None if none was.
        seen_ids: The IDs of the comments seen that were created at `seen_at`.
        baseline: Whether the comments on the issue are history rather than events,
            as on the first poll. Never stored in the cursor.
    """

    key: IssueKey
    title: str
    agents: tuple[AgentId, ...]
    seen_at: datetime | None = None
    seen_ids: tuple[str, ...] = ()
    baseline: bool = False


@dataclass(frozen=True, slots=True)
class _State:
    """Everything a poll resumes from, which the cursor encodes.

    Attributes:
        synced_at: The delta read's cursor, as the API sent it.
        scopes: Each agent's scope, as a digest from `_scope_digest`.
        issues: The tracked issues, by issue ID.
    """

    synced_at: str
    scopes: dict[AgentId, str] = field(default_factory=dict[AgentId, str])
    issues: dict[str, _Tracked] = field(default_factory=dict[str, _Tracked])


class StanduplessPoller:
    """An `EventSource` that polls one Standupless workspace for agents' events.

    Close the poller, or use it as an async context manager, to release its connections.
    """

    def __init__(
        self,
        config: StanduplessConfig,
        credentials: CredentialProvider,
        scopes: ScopeProvider,
    ) -> None:
        """Create a poller for one workspace.

        Args:
            config: Where to reach Standupless.
            credentials: Resolves the Standupless API key before every request.
            scopes: Returns each agent's scope, read again on every poll.
        """
        self._tracker = StanduplessTracker(config, credentials)
        self._http = self._tracker.http
        self._scopes = scopes
        self._issues_path = f"{self._http.workspace_path}/issues"

    async def __aenter__(self) -> Self:
        """Enter the poller's context.

        Returns:
            The poller itself.
        """
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the poller on leaving its context.

        Args:
            exc_type: The type of the exception that ended the context, if any.
            exc: The exception that ended the context, if any.
            traceback: The exception's traceback, if any.
        """
        await self.aclose()

    async def aclose(self) -> None:
        """Release the poller's HTTP connections."""
        await self._tracker.aclose()

    async def poll(self, cursor: str | None) -> EventPage:
        """Read the events since a cursor.

        Args:
            cursor: The cursor from the previous poll, or None to start afresh. A cursor
                that cannot be read is logged and treated as None.

        Returns:
            The events, oldest first, and the cursor to pass next time. A poll reads
            every page it needs, so `has_more` is always False.

        Raises:
            StanduplessRateLimitError: If the API answers 429.
            StanduplessAPIError: If the API refuses a request for another reason.
            StanduplessProtocolError: If the API answers with an unexpected shape.
            MissingCredentialError: If the credential provider returns no key.
        """
        previous = decode_cursor(cursor) if cursor is not None else None
        scopes = dict(await self._scopes())
        digests = {agent_id: _scope_digest(scope) for agent_id, scope in scopes.items()}
        me = await self._tracker.whoami()
        delta = None
        if previous is not None and previous.scopes == digests:
            delta = await self._read_delta(previous.synced_at)
        if delta is None:
            rows, synced_at = await self._read_all()
            removed: tuple[str, ...] = ()
            tracked: dict[str, _Tracked] = {}
        else:
            rows, removed, synced_at = delta
            tracked = dict(previous.issues) if previous is not None else {}
        for issue_id in removed:
            tracked.pop(issue_id, None)

        events: list[_Pending | None] = []
        for row in rows:
            issue_id = string(row, "id")
            issue = await self._tracker.issue_from_wire(row)
            agents = _agents_holding(issue, scopes)
            if not agents:
                tracked.pop(issue_id, None)
                continue
            known = previous.issues.get(issue_id) if previous is not None else None
            had = set(known.agents) if known is not None else set[AgentId]()
            occurred_at = _utc(timestamp(row, "updated_at"))
            events.extend(
                _entered(issue, agent_id, occurred_at) for agent_id in agents if agent_id not in had
            )
            tracked[issue_id] = _track(issue, agents, known, previous)

        for issue_id, entry in sorted(tracked.items()):
            comments = await self._comments(issue_id, entry.key)
            if comments is None:
                del tracked[issue_id]
                continue
            found, tracked[issue_id] = _new_comments(entry, comments)
            if not entry.baseline:
                events.extend(_comment_events(entry, comment, me) for comment in found)

        state = _State(synced_at=synced_at, scopes=digests, issues=tracked)
        flat = [event for group in events for event in _flatten(group)]
        return EventPage(events=tuple(sorted(flat, key=event_order)), cursor=encode_cursor(state))

    async def _read_delta(
        self, synced_at: str
    ) -> tuple[list[JsonObject], tuple[str, ...], str] | None:
        """Read what changed in the open issues since the last poll.

        Args:
            synced_at: The cursor the last read returned.

        Returns:
            The changed open issues, the IDs of issues that closed or went away, and the
            next cursor; or None when the API asks for a full read instead.
        """
        params = {**_open_issues_query(), "updated_since": synced_at}
        body = await self._http.request(
            "GET", self._issues_path, params=params, missing=self._issues_path
        )
        if flag(body, "resync_required"):
            return None
        return objects(body, "issues"), strings(body, "removed_ids"), string(body, "synced_at")

    async def _read_all(self) -> tuple[list[JsonObject], str]:
        """Read every open issue, page by page.

        Returns:
            The open issues, and the cursor the first page returned, which predates
            every page so that nothing changed during the read is missed.
        """
        rows: list[JsonObject] = []
        synced_at: str | None = None
        page_cursor: str | None = None
        while True:
            params: dict[str, QueryValue] = _open_issues_query()
            if page_cursor is not None:
                params["cursor"] = page_cursor
            body = await self._http.request(
                "GET", self._issues_path, params=params, missing=self._issues_path
            )
            rows.extend(objects(body, "issues"))
            if synced_at is None:
                synced_at = string(body, "synced_at")
            page_cursor = optional_string(body, "next_cursor")
            if page_cursor is None:
                return rows, synced_at

    async def _comments(
        self, issue_id: str, key: IssueKey
    ) -> list[tuple[Comment, JsonObject]] | None:
        """Read every comment on an issue.

        Args:
            issue_id: The issue's ID.
            key: The issue's key.

        Returns:
            Each comment with the raw row it came from, oldest first, or None if the
            issue is gone.
        """
        path = f"{self._issues_path}/{quote(issue_id, safe='')}/comments"
        try:
            rows = await self._http.pages(path, "comments", {"limit": PAGE_LIMIT})
        except KeyError:
            return None
        return [(self._tracker.comment_from_wire(key, row), row) for row in rows]


@dataclass(frozen=True, slots=True)
class _Pending:
    """One upstream change, to be copied to every agent whose scope holds its issue.

    Attributes:
        agents: The agents to copy it to.
        reason: Why it wakes them.
        key_parts: The upstream identifiers its idempotency key is built from.
        occurred_at: When it happened upstream.
        subject: What it is about.
        issue: The issue it concerns.
        source: The upstream stream it came from.
        actor: Who caused it, if known.
    """

    agents: tuple[AgentId, ...]
    reason: WakeReason
    key_parts: tuple[str, ...]
    occurred_at: datetime
    subject: str
    issue: IssueKey
    source: str
    actor: Actor | None = None


def _flatten(pending: _Pending | None) -> list[Event]:
    """Copy a change into one event for each agent.

    Args:
        pending: The change, or None for a change that wakes nobody.

    Returns:
        The events.
    """
    if pending is None:
        return []
    key = event_key(pending.reason, pending.source, *pending.key_parts)
    return [
        Event(
            event_id=key,
            agent_id=agent_id,
            reason=pending.reason,
            occurred_at=pending.occurred_at,
            subject=pending.subject,
            actor=pending.actor,
            issue=pending.issue,
            source=pending.source,
        )
        for agent_id in pending.agents
    ]


def _entered(issue: Issue, agent_id: AgentId, occurred_at: datetime) -> _Pending:
    """Describe an issue entering one agent's scope.

    Args:
        issue: The issue.
        agent_id: The agent whose scope it entered.
        occurred_at: The issue's `updated_at` at the transition.

    Returns:
        The change.
    """
    return _Pending(
        agents=(agent_id,),
        reason=WakeReason.ISSUE_ENTERED_SCOPE,
        key_parts=(issue.key, agent_id, occurred_at.isoformat()),
        occurred_at=occurred_at,
        subject=issue.title,
        issue=issue.key,
        source=_source(issue.key),
    )


def _comment_events(
    entry: _Tracked, found: tuple[Comment, JsonObject], me: Actor
) -> _Pending | None:
    """Describe a new comment, or drop it.

    Args:
        entry: The tracked issue the comment is on.
        found: The comment and its raw row.
        me: The actor Omnissiah acts as.

    Returns:
        The change, or None for Omnissiah's own comment that is not a request.
    """
    comment, row = found
    reason = _comment_reason(comment, strings(row, "mentions"), me)
    if reason is None:
        return None
    return _Pending(
        agents=entry.agents,
        reason=reason,
        key_parts=(comment.comment_id,),
        occurred_at=_utc(comment.created_at),
        subject=entry.title,
        issue=entry.key,
        source=_source(entry.key),
        actor=comment.author,
    )


def _comment_reason(comment: Comment, mentions: Sequence[str], me: Actor) -> WakeReason | None:
    """Classify a comment.

    Args:
        comment: The comment.
        mentions: The user IDs the comment mentions.
        me: The actor Omnissiah acts as.

    Returns:
        Why the comment wakes agents, or None if it should not.
    """
    if SIGNOFF_MARKER in comment.body:
        return WakeReason.SIGNOFF_REQUESTED
    if ADVICE_MARKER in comment.body:
        return WakeReason.ADVICE_REQUESTED
    if comment.author.actor_id == me.actor_id:
        return None
    if me.actor_id in mentions:
        return WakeReason.MENTION
    return WakeReason.COMMENT


def _new_comments(
    entry: _Tracked, comments: Sequence[tuple[Comment, JsonObject]]
) -> tuple[list[tuple[Comment, JsonObject]], _Tracked]:
    """Pick out the comments not seen before and advance the issue's high-water mark.

    Args:
        entry: The tracked issue.
        comments: Every comment on it.

    Returns:
        The new comments, oldest first, and the issue with its mark moved past them.
    """
    seen_ids = set(entry.seen_ids)
    found = [
        (comment, row)
        for comment, row in comments
        if entry.seen_at is None
        or _utc(comment.created_at) > entry.seen_at
        or (_utc(comment.created_at) == entry.seen_at and comment.comment_id not in seen_ids)
    ]
    if not comments:
        return found, _Tracked(entry.key, entry.title, entry.agents, entry.seen_at, entry.seen_ids)
    newest = max(_utc(comment.created_at) for comment, _ in comments)
    if entry.seen_at is not None and newest < entry.seen_at:
        return found, _Tracked(entry.key, entry.title, entry.agents, entry.seen_at, entry.seen_ids)
    at_newest = {c.comment_id for c, _ in comments if _utc(c.created_at) == newest}
    if entry.seen_at == newest:
        at_newest |= seen_ids
    return found, _Tracked(entry.key, entry.title, entry.agents, newest, tuple(sorted(at_newest)))


def _track(
    issue: Issue, agents: tuple[AgentId, ...], known: _Tracked | None, previous: _State | None
) -> _Tracked:
    """Record an issue's place in agents' scopes, keeping its comment high-water mark.

    An issue tracked for the first time on the first poll has its comments treated as
    history. One tracked for the first time later counts every comment written since
    the last poll's read as new, so a request posted just as the issue entered a scope
    still wakes its agents.

    Args:
        issue: The issue.
        agents: The agents whose scope holds it.
        known: What the last poll recorded for it, if anything.
        previous: The last poll's state, or None on the first poll.

    Returns:
        The issue's new tracking record.
    """
    if known is not None:
        return _Tracked(issue.key, issue.title, agents, known.seen_at, known.seen_ids)
    if previous is None:
        return _Tracked(issue.key, issue.title, agents, baseline=True)
    since = _parse_time(previous.synced_at)
    return _Tracked(issue.key, issue.title, agents, seen_at=since)


def _agents_holding(issue: Issue, scopes: Mapping[AgentId, Scope]) -> tuple[AgentId, ...]:
    """Find the agents whose scope holds an open issue.

    Args:
        issue: The issue.
        scopes: Each agent's scope.

    Returns:
        The agents, sorted, or none if the issue is closed.
    """
    if issue.status.category.value in CLOSED_CATEGORIES:
        return ()
    return tuple(sorted(agent_id for agent_id, scope in scopes.items() if scope.contains(issue)))


def _open_issues_query() -> dict[str, QueryValue]:
    """Build the filter for the open issues of the workspace, triage included.

    The delta read is bound to the filter, so the full read and the delta read share it.

    Returns:
        The query parameters.
    """
    return {
        "include_triage": True,
        "status_category_not": list(CLOSED_CATEGORIES),
        "sort": "key_asc",
        "limit": PAGE_LIMIT,
    }


def _source(key: IssueKey) -> str:
    """Name the upstream stream an issue's events come from.

    Args:
        key: The issue's key.

    Returns:
        `standupless:` and the issue's team key, such as `standupless:OMNI`.
    """
    return f"{SOURCE_PREFIX}{key.rpartition('-')[0]}"


def _scope_digest(scope: Scope) -> str:
    """Fingerprint a scope, so that a changed scope forces a full read.

    Args:
        scope: The scope.

    Returns:
        A SHA-256 hex digest of its sorted constraints.
    """
    material = json.dumps(
        [sorted(scope.team_keys), sorted(scope.project_ids), sorted(scope.labels)],
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode()).hexdigest()


def _utc(moment: datetime) -> datetime:
    """Normalize a time to UTC, reading a naive one as UTC.

    Args:
        moment: The time.

    Returns:
        The time in UTC.
    """
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _parse_time(raw: str) -> datetime:
    """Parse an ISO 8601 time, reading a naive one as UTC.

    Args:
        raw: The time.

    Returns:
        The time in UTC.

    Raises:
        ValueError: If the text is not an ISO 8601 time.
    """
    return _utc(datetime.fromisoformat(raw))


class CursorError(ValueError):
    """Raised when a poll cursor cannot be read."""


def encode_cursor(state: _State) -> str:
    """Serialize poll state into a cursor.

    Args:
        state: The state.

    Returns:
        Compact JSON with sorted keys.
    """
    body = {
        "version": CURSOR_VERSION,
        "synced_at": state.synced_at,
        "scopes": dict(sorted(state.scopes.items())),
        "issues": {
            issue_id: {
                "key": entry.key,
                "title": entry.title,
                "agents": list(entry.agents),
                "seen_at": None if entry.seen_at is None else entry.seen_at.isoformat(),
                "seen_ids": list(entry.seen_ids),
            }
            for issue_id, entry in sorted(state.issues.items())
        },
    }
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def decode_cursor(cursor: str) -> _State | None:
    """Parse a cursor, logging and discarding one that cannot be read.

    Args:
        cursor: The cursor.

    Returns:
        The state, or None if the cursor is unreadable or of another version.
    """
    try:
        return _decode_state(cursor)
    except CursorError as error:
        logger.warning("Discarding an unreadable Standupless poll cursor: %s", error)
        return None


def _decode_state(cursor: str) -> _State:
    """Parse a cursor strictly.

    Args:
        cursor: The cursor.

    Returns:
        The state.

    Raises:
        CursorError: If the cursor is not a valid cursor of this version.
    """
    try:
        body = _object(json.loads(cursor), "cursor")
        if body.get("version") != CURSOR_VERSION:
            msg = f"unsupported cursor version {body.get('version')!r}"
            raise CursorError(msg)
        scopes = {
            AgentId(agent_id): _text(digest, "scope digest")
            for agent_id, digest in _object(body.get("scopes"), "scopes").items()
        }
        issues = {
            issue_id: _decode_tracked(_object(raw, "issue"))
            for issue_id, raw in _object(body.get("issues"), "issues").items()
        }
        return _State(_text(body.get("synced_at"), "synced_at"), scopes, issues)
    except (ValueError, TypeError) as error:
        if isinstance(error, CursorError):
            raise
        msg = "cursor is malformed"
        raise CursorError(msg) from error


def _decode_tracked(raw: dict[str, object]) -> _Tracked:
    """Parse one tracked issue from a cursor.

    Args:
        raw: The issue's entry.

    Returns:
        The tracked issue.

    Raises:
        CursorError: If the entry is malformed.
    """
    seen_at = raw.get("seen_at")
    return _Tracked(
        key=IssueKey(_text(raw.get("key"), "key")),
        title=_text(raw.get("title"), "title"),
        agents=tuple(AgentId(_text(item, "agent")) for item in _list(raw.get("agents"))),
        seen_at=None if seen_at is None else _parse_time(_text(seen_at, "seen_at")),
        seen_ids=tuple(_text(item, "seen id") for item in _list(raw.get("seen_ids"))),
    )


def _object(value: object, what: str) -> dict[str, object]:
    """Narrow a decoded JSON value to an object.

    Args:
        value: The value.
        what: What it should be, for the error message.

    Returns:
        The object.

    Raises:
        CursorError: If the value is not an object.
    """
    if not isinstance(value, dict):
        msg = f"{what} must be an object"
        raise CursorError(msg)
    return cast("dict[str, object]", value)


def _list(value: object) -> list[object]:
    """Narrow a decoded JSON value to an array.

    Args:
        value: The value.

    Returns:
        The array.

    Raises:
        CursorError: If the value is not an array.
    """
    if not isinstance(value, list):
        msg = "expected an array"
        raise CursorError(msg)
    return cast("list[object]", value)


def _text(value: object, what: str) -> str:
    """Narrow a decoded JSON value to a string.

    Args:
        value: The value.
        what: What it should be, for the error message.

    Returns:
        The string.

    Raises:
        CursorError: If the value is not a string.
    """
    if not isinstance(value, str):
        msg = f"{what} must be a string"
        raise CursorError(msg)
    return value


def standupless_pushback(error: Exception) -> Pushback | None:
    """Say which errors from a Standupless poll are worth retrying.

    Args:
        error: The error the poll raised.

    Returns:
        Pushback carrying the API's `Retry-After` for a 429, plain pushback for a 5xx or
        a network failure, or None for a refusal that retrying will not fix, such as 401.
    """
    if isinstance(error, StanduplessRateLimitError):
        return Pushback(
            cause=str(error.status_code), retry_after=error.retry_after, retry_at=error.retry_at
        )
    if isinstance(error, StanduplessAPIError):
        if error.status_code < HTTPStatus.INTERNAL_SERVER_ERROR:
            return None
        return Pushback(cause=str(error.status_code))
    if isinstance(error, httpx.TransportError):
        return Pushback(cause=type(error).__name__)
    return None


def standupless_poll_loop(
    source: EventSource,
    cursors: CursorFile,
    sink: EventSink,
    *,
    schedule: PollSchedule | None = None,
    timing: PollTiming | None = None,
) -> PollLoop:
    """Build the poll loop for a Standupless poller.

    Rate limits, server errors and network failures back off and retry; any other
    failure propagates.

    Args:
        source: The event source to poll.
        cursors: Where the cursor is kept between polls and restarts.
        sink: Receives each poll's events, such as `lock_queue_sink`.
        schedule: The poll interval and backoff, or None for the defaults.
        timing: The clock and sleep to use, or None for the system's.

    Returns:
        The loop.
    """
    return PollLoop(
        source, cursors, sink, classify=standupless_pushback, schedule=schedule, timing=timing
    )
