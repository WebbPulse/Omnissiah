"""The local-mode `EventSource` for Standupless: polls the workspace and emits events.

Only a summons wakes an SME for an issue, so an issue entering a scope wakes nobody.
Each poll reads what changed in the workspace's open issues, through the issue list's
delta read (`updated_since`), the agent's `mentioned` notifications, and the new comments
on every issue it watches. It turns them into normalized events, each keyed by
`event_key` from upstream identifiers alone, so a later webhook path produces the same
keys:

- A summons, handed to the summons router, which picks the one SME it wakes: the scope
  SME whose scope holds the issue, or the ad-hoc SME. An issue anywhere in the workspace
  newly delegated to the agent's own user is a `delegation`; one newly assigned to it is
  an `assignment`; a `mentioned` notification in the agent's inbox is a `mention`. The
  issue's activity names who made a delegation or an assignment, and one made by the
  agent itself summons nobody. Either is keyed by the issue's key and its `updated_at`,
  as the cloud webhook keys it, never by the activity row the webhook cannot see.
- A person opening an agent session for the agent, from an @mention or a delegation, is
  a summons too, read from the agent's session list: a `mention` keyed by the session's
  thread root comment, or a `delegation` keyed by the session. A session opened on an
  issue this poll already summoned the agent to, by a handover or an inbox mention, is
  left to that summons, so one change wakes once. A session the agent opened itself
  summons nobody.
- A person's prompt in one of the agent's sessions, read from the activities of every
  session updated since the last poll, wakes the agents watching its issue, or the
  scope SMEs, or the ad-hoc SME, carrying the session's ID. It is a `comment` keyed by
  its source comment, so the same reply read as a watched comment wakes once, or by the
  activity when it has none; a stop is a `stop` keyed by the activity.
- A summons routed away from its issue's scope SMEs, as a cross-area @mention goes to
  the hub SME, wakes that SME alone: the watched comment it came in wakes no scope SME,
  on this poll or a later one, and every prompt in the agent session the same change
  opened wakes that SME instead of the issue's watchers
  (`omnissiah.core.summons.Reroutes`).
- `mention` or `comment` for a new comment on a watched issue, as
  `omnissiah.core.events.comment_reason` classifies it, keyed by comment ID. Omnissiah's
  own comments are dropped. Sign-off and advice requests never come from comment text;
  the SME tools deliver them as events. A comment that names one of the installation's
  mention aliases as text is a `mention` too, even where Standupless did not resolve the
  alias to the agent; where it did (STUP-970), the alias arrives as an ordinary mention.

A watched issue is an open issue inside an agent's scope, or one an SME was summoned to:
every scope SME holding it, and every SME summoned to it, gets its own copy of each
comment event. The ad-hoc SME's summoned issues are also read from the summons ledger,
so its follow-ups survive a lost cursor.

All poll state lives in the cursor the poll returns, an opaque versioned JSON string:
the delta read's `synced_at`, each agent's scope, what the agent holds of each open
issue, the inbox's read mark, the read marks of the agent's sessions and their prompts,
and for every watched issue its key, the agents watching
it and a `Mark` of the comments seen. `CursorFile` keeps it on disk and the loop from
`standupless_poll_loop` saves it only after the events are handed off, so a restart
neither replays nor misses events. The first poll, or a poll after a scope changes or
the API asks for a resync, reads the open issues in full; the first one treats the
delegations, assignments, mentions and comments already there as history rather than as
events. The exception is a delegation or assignment made after the poller was created:
the first poll of a freshly started process summons for it, so a handover made between
start-up and that poll is not lost.

Standupless stamps `created_at` and `updated_at` before a change is visible, so a change
stamped earlier than one already read can still appear. The delta read's `synced_at`
already trails the newest change by the API's overlap, and rereading an issue the agent
already holds summons nobody. A comment or inbox mark never passes `settle` before the
poll and keeps the IDs it returned from there on, so a comment or mention shown late
inside that window wakes its agents once.

An API key that cannot read its inbox, such as one without `notifications:read`, still
wakes on mentions in the comments of watched issues; the refusal is logged. So does one
that cannot read agent sessions.

The API key is resolved before every request and sent only in its header; it never
reaches the cursor, a log line or an error message.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Self, cast
from urllib.parse import quote

import httpx

from omnissiah.adapters.marks import Mark, MarkError
from omnissiah.adapters.polling import PollLoop, Pushback
from omnissiah.adapters.standupless._http import QueryValue, StanduplessRateLimitError
from omnissiah.adapters.standupless._summons import (
    Handover,
    Holding,
    MentionNotice,
    PromptNotice,
    SessionNotice,
    handover_from_activity,
    handover_upstream_id,
    mention_notice,
    prompt_notice,
    session_notice,
)
from omnissiah.adapters.standupless._wire import (
    JsonObject,
    StanduplessAPIError,
    flag,
    identifier,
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
from omnissiah.core.events import comment_reason, event_key
from omnissiah.core.mentions import mentions_any
from omnissiah.core.models import (
    Actor,
    AgentId,
    Event,
    EventPage,
    Issue,
    IssueKey,
    WakeReason,
)
from omnissiah.core.registry import ADHOC_AGENT_ID
from omnissiah.core.scheduling import event_order
from omnissiah.core.summons import Reroutes, Summons, SummonsKind, route_summons

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
    from types import TracebackType

    from omnissiah.adapters.polling import CursorFile, EventSink, PollSchedule, PollTiming
    from omnissiah.adapters.standupless.tracker import StanduplessConfig
    from omnissiah.core.interfaces import CredentialProvider, EventSource
    from omnissiah.core.mentions import AliasProvider
    from omnissiah.core.models import Comment, Scope
    from omnissiah.core.summons import SummonsRouter

SOURCE_PREFIX = "standupless:"
CURSOR_VERSION = 2
DEFAULT_SETTLE = timedelta(minutes=1)
MENTION_KINDS = ["mentioned"]
INBOX_PAGE_LIMIT = 100
INBOX_MAX_PAGES = 10
SESSION_MAX_PAGES = 10

type ScopeProvider = Callable[[], Awaitable[Mapping[AgentId, Scope]]]
type SummonedProvider = Callable[[], Awaitable[frozenset[IssueKey]]]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Tracked:
    """An issue whose comments are watched: inside an agent's scope, or summoned to.

    Attributes:
        key: The issue's key.
        title: The issue's title, used as its events' subject.
        agents: The agents whose scope holds the issue, sorted.
        seen: How far the issue's comments have been read, or None if none was.
        baseline: Whether the comments on the issue are history rather than events,
            as on the first poll. Never stored in the cursor.
        summoned: The agents summoned to the issue, sorted, who keep hearing its
            comments whether or not their scope holds it.
    """

    key: IssueKey
    title: str
    agents: tuple[AgentId, ...]
    seen: Mark | None = None
    baseline: bool = False
    summoned: tuple[AgentId, ...] = ()

    @property
    def watchers(self) -> tuple[AgentId, ...]:
        """The agents each new comment on the issue wakes, sorted."""
        return tuple(sorted({*self.agents, *self.summoned}))


@dataclass(frozen=True, slots=True)
class _State:
    """Everything a poll resumes from, which the cursor encodes.

    Attributes:
        synced_at: The delta read's cursor, as the API sent it.
        scopes: Each agent's scope, as a digest from `_scope_digest`.
        issues: The watched issues, by issue ID.
        held: What the agent holds of each open issue delegated or assigned to it, by
            issue ID.
        inbox: How far the agent's mention notifications have been read, or None if
            they never were.
        sessions: How far the agent's sessions have been read, by when each was
            opened, or None if they never were.
        prompts: How far the prompts in the agent's sessions have been read, or None
            if they never were.
    """

    synced_at: str
    scopes: dict[AgentId, str] = field(default_factory=dict[AgentId, str])
    issues: dict[str, _Tracked] = field(default_factory=dict[str, _Tracked])
    held: dict[str, Holding] = field(default_factory=dict[str, Holding])
    inbox: Mark | None = None
    sessions: Mark | None = None
    prompts: Mark | None = None


@dataclass(frozen=True, slots=True)
class _SessionRead:
    """What one poll read of the agent's sessions.

    Attributes:
        opened: The sessions newly opened, oldest first.
        prompts: The new prompts in the agent's sessions, oldest first.
        sessions: The sessions' new read mark.
        marks: The prompts' new read mark.
    """

    opened: tuple[SessionNotice, ...] = ()
    prompts: tuple[PromptNotice, ...] = ()
    sessions: Mark | None = None
    marks: Mark | None = None


@dataclass(frozen=True, slots=True)
class _Summoned:
    """A summons the router has routed, with what the poll needs to watch its issue.

    Attributes:
        issue_id: The ID of the issue the summons is on.
        issue: The issue.
        event: The event the router built for the SME it wakes.
    """

    issue_id: str
    issue: Issue
    event: Event


@dataclass(slots=True)
class _Watch:
    """The issues a poll watches and holds, updated row by row as it reads the issues.

    Attributes:
        previous: The last poll's state, or None on the first poll.
        scopes: Each agent's scope.
        followed: The issues the ad-hoc SME was summoned to, from the summons ledger.
        tracked: The watched issues, by ID.
        held: What the agent holds of each open issue, by ID.
        since: On the first poll, the time after which a handover is new rather than
            history, or None to treat every handover on it as history.
        issues: Every issue read this poll, by ID.
    """

    previous: _State | None
    scopes: Mapping[AgentId, Scope]
    followed: frozenset[IssueKey]
    tracked: dict[str, _Tracked]
    held: dict[str, Holding]
    since: datetime | None = None
    issues: dict[str, Issue] = field(default_factory=dict[str, Issue])

    async def absorb(
        self, row: JsonObject, issue: Issue, me: Actor
    ) -> tuple[str, Issue, SummonsKind, JsonObject] | None:
        """Record one issue read this poll, and say whether it was just handed to the agent.

        Args:
            row: The issue's row from the issue list.
            issue: The issue, read from the row.
            me: The actor Omnissiah acts as.

        Returns:
            The issue's ID, the issue, how it was handed to the agent and its row, when
            this row newly delegates or assigns it to the agent after the first poll, or
            on the first poll changed after `since`; else None.
        """
        issue_id = identifier(row, "id")
        self.issues[issue_id] = issue
        previous = self.previous
        known = previous.issues.get(issue_id) if previous is not None else None
        holding = Holding.of(row, me.actor_id)
        before = previous.held.get(issue_id) if previous is not None else None
        if holding:
            self.held[issue_id] = holding
        else:
            self.held.pop(issue_id, None)
        agents = _agents_holding(issue, self.scopes)
        summoned = _summoned_to(known, issue, self.followed)
        if agents or summoned:
            self.tracked[issue_id] = _track(issue, agents, summoned, known, previous)
        else:
            self.tracked.pop(issue_id, None)
        kind = holding.newly(before)
        if kind is None or (previous is None and not self._changed_since(row)):
            return None
        return issue_id, issue, kind, row

    def _changed_since(self, row: JsonObject) -> bool:
        """Say whether an issue changed after `since`, so a handover on it may be new.

        Args:
            row: The issue's row from the issue list.

        Returns:
            True if `since` is set and the row's `updated_at` is later.
        """
        return self.since is not None and _utc(timestamp(row, "updated_at")) > self.since


class StanduplessPoller:
    """An `EventSource` that polls one Standupless workspace for agents' events.

    A 429 is raised at once rather than retried in the request, so the poll loop's
    backoff is the only wait. Close the poller, or use it as an async context manager,
    to release its connections.
    """

    def __init__(  # noqa: PLR0913
        self,
        config: StanduplessConfig,
        credentials: CredentialProvider,
        scopes: ScopeProvider,
        *,
        router: SummonsRouter | None = None,
        summoned: SummonedProvider | None = None,
        aliases: AliasProvider | None = None,
        settle: timedelta = DEFAULT_SETTLE,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Create a poller for one workspace.

        Args:
            config: Where to reach Standupless.
            credentials: Resolves the Standupless API key before every request.
            scopes: Returns each agent's scope, read again on every poll.
            router: Routes each summons to the SME it wakes, such as
                `omnissiah.local.app.summons_router`, or None to route it by `scopes`
                alone, in agent order, without remembering it anywhere.
            summoned: Returns the issues the ad-hoc SME was summoned to, read again on
                every poll, whose comments keep waking it; or None for only those this
                poller's cursor remembers.
            aliases: Returns the installation's mention aliases, read again on every
                poll, whose mention in a watched issue's comment is a `mention`; or None
                for none.
            settle: How long before a poll each issue's comments, and the agent's mention
                notifications, are read again on the next one, so a change Standupless
                stamped earlier but showed late is still seen.
            clock: Returns the current time, timezone-aware. The time it reads when the
                poller is created counts as start-up: the first poll without a cursor
                summons for a delegation or assignment made after it and treats older
                ones as history.
        """
        self._tracker = StanduplessTracker(config, credentials, rate_limit_retries=0)
        self._http = self._tracker.http
        self._scopes = scopes
        self._router = router
        self._summoned = summoned
        self._aliases = aliases
        self._settle = settle
        self._clock = clock
        self._issues_path = f"{self._http.workspace_path}/issues"
        self._inbox_path = f"{self._http.workspace_path}/inbox"
        self._members_path = f"{self._http.workspace_path}/members"
        self._sessions_path = f"{self._http.workspace_path}/agent-sessions"
        self._names: dict[str, str] | None = None
        self._started_at: datetime | None = _utc(clock())
        self._reroutes = Reroutes()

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
        since = self._started_at if previous is None else None
        horizon = self._clock().astimezone(UTC) - self._settle
        scopes = dict(await self._scopes())
        digests = {agent_id: _scope_digest(scope) for agent_id, scope in scopes.items()}
        me = await self._tracker.whoami()
        followed = await self._summoned() if self._summoned is not None else frozenset[IssueKey]()
        router = self._router if self._router is not None else _scope_router(scopes)
        synced_at, tracked, held, rows = await self._resume(previous, digests)
        watch = _Watch(previous, scopes, followed, tracked, held, since)
        handed = [
            await watch.absorb(row, await self._tracker.issue_from_wire(row), me) for row in rows
        ]
        routed = [
            _Summoned(issue_id, issue, await router(summons))
            for issue_id, issue, kind, row in (hand for hand in handed if hand is not None)
            if (summons := await self._handover(issue_id, issue, kind, row, me)) is not None
            and (since is None or summons.occurred_at > since)
        ]
        notices, inbox = await self._mentions(
            previous.inbox if previous is not None else None, horizon
        )
        for notice in notices:
            summons = await self._mention(notice, watch.issues, me)
            if summons is not None:
                routed.append(_Summoned(notice.issue_id, summons.issue, await router(summons)))
        sessions = await self._agent_sessions(previous, horizon, me)
        claimed = {summoned.issue_id: summoned for summoned in routed}
        for opened in sessions.opened:
            if opened.creator_id == me.actor_id:
                continue
            answered = claimed.get(opened.issue_id)
            if answered is not None:
                self._reroutes.note_session(
                    opened.session_id, answered.event, _agents_holding(answered.issue, scopes)
                )
                continue
            summons = await self._session_summons(opened, watch.issues)
            if summons is not None:
                summoned = _Summoned(opened.issue_id, summons.issue, await router(summons))
                claimed[opened.issue_id] = summoned
                routed.append(summoned)
        for summoned in routed:
            self._reroutes.note(summoned.event, _agents_holding(summoned.issue, scopes))
            tracked[summoned.issue_id] = _follow(tracked.get(summoned.issue_id), summoned, previous)
        flat = [summoned.event for summoned in routed]
        flat.extend(
            self._reroutes.keep(
                await self._prompt_events(
                    [prompt for prompt in sessions.prompts if prompt.author_id != me.actor_id],
                    tracked,
                    watch.issues,
                    scopes,
                )
            )
        )
        aliases = await self._aliases() if self._aliases is not None else frozenset[str]()
        flat.extend(
            self._reroutes.keep(await self._watched_comments(tracked, horizon, me, aliases))
        )
        state = _State(
            synced_at=synced_at,
            scopes=digests,
            issues=tracked,
            held=held,
            inbox=inbox,
            sessions=sessions.sessions,
            prompts=sessions.marks,
        )
        self._started_at = None
        return EventPage(
            events=tuple(sorted(_unique(flat), key=event_order)), cursor=encode_cursor(state)
        )

    async def _resume(
        self, previous: _State | None, digests: Mapping[AgentId, str]
    ) -> tuple[str, dict[str, _Tracked], dict[str, Holding], list[JsonObject]]:
        """Read the open issues that changed since the last poll, or all of them.

        A delta read is used when the last poll's scopes match the current ones and the
        API does not ask for a resync; otherwise every open issue is read and the state
        is rebuilt from them.

        Args:
            previous: The last poll's state, or None on the first poll.
            digests: Each agent's current scope digest.

        Returns:
            The next delta cursor, the watched issues and holdings carried over with
            closed and deleted issues dropped, and the issue rows read.
        """
        delta = None
        if previous is not None and previous.scopes == digests:
            delta = await self._read_delta(previous.synced_at)
        if previous is None or delta is None:
            rows, synced_at = await self._read_all()
            return synced_at, {}, {}, rows
        rows, removed, synced_at = delta
        tracked = dict(previous.issues)
        held = dict(previous.held)
        for issue_id in removed:
            tracked.pop(issue_id, None)
            held.pop(issue_id, None)
        return synced_at, tracked, held, rows

    async def _mention(
        self, notice: MentionNotice, issues: Mapping[str, Issue], me: Actor
    ) -> Summons | None:
        """Describe a mention of the agent as a summons.

        Args:
            notice: The mention.
            issues: The issues this poll already read, by ID.
            me: The actor Omnissiah acts as.

        Returns:
            The summons, or None for the agent's own mention or one on an issue gone.
        """
        if notice.actor.actor_id == me.actor_id:
            return None
        issue = issues.get(notice.issue_id) or await self._issue(notice.issue_id)
        if issue is None:
            return None
        return Summons(
            kind=SummonsKind.MENTION,
            issue=issue,
            upstream_id=notice.upstream_id,
            occurred_at=_utc(notice.occurred_at),
            source=_source(issue.key),
            actor=notice.actor,
        )

    async def _session_summons(
        self, opened: SessionNotice, issues: Mapping[str, Issue]
    ) -> Summons | None:
        """Describe a person opening an agent session for the agent as a summons.

        Args:
            opened: The session.
            issues: The issues this poll already read, by ID.

        Returns:
            The summons, or None for a session on an issue gone.
        """
        issue = issues.get(opened.issue_id) or await self._issue(opened.issue_id)
        if issue is None:
            return None
        return Summons(
            kind=opened.kind,
            issue=issue,
            upstream_id=opened.upstream_id,
            occurred_at=_utc(opened.created_at),
            source=_source(issue.key),
            actor=Actor(opened.creator_id, await self._name(opened.creator_id)),
            agent_session_id=opened.session_id,
        )

    async def _prompt_events(
        self,
        prompts: Sequence[PromptNotice],
        tracked: Mapping[str, _Tracked],
        issues: Mapping[str, Issue],
        scopes: Mapping[AgentId, Scope],
    ) -> list[Event]:
        """Turn people's prompts in the agent's sessions into the events they wake.

        Args:
            prompts: The new prompts, oldest first.
            tracked: The watched issues, by ID.
            issues: The issues this poll already read, by ID.
            scopes: Each agent's scope.

        Returns:
            One event per prompt for each agent watching its issue, or else each agent
            whose scope holds it, or else the ad-hoc SME.
        """
        events: list[Event] = []
        for prompt in prompts:
            issue = issues.get(prompt.issue_id) or await self._issue(prompt.issue_id)
            if issue is None:
                continue
            entry = tracked.get(prompt.issue_id)
            watchers = entry.watchers if entry is not None else ()
            agents = watchers or _agents_holding(issue, scopes) or (ADHOC_AGENT_ID,)
            source = _source(issue.key)
            actor = Actor(prompt.author_id, await self._name(prompt.author_id))
            events.extend(
                Event(
                    event_id=event_key(prompt.reason, source, prompt.upstream_id),
                    agent_id=agent_id,
                    reason=prompt.reason,
                    occurred_at=_utc(prompt.created_at),
                    subject=prompt.body.strip().partition("\n")[0] or issue.title,
                    actor=actor,
                    issue=issue.key,
                    agent_session_id=prompt.session_id,
                    source=source,
                )
                for agent_id in agents
            )
        return events

    async def _agent_sessions(
        self, previous: _State | None, horizon: datetime, me: Actor
    ) -> _SessionRead:
        """Read the sessions people opened for the agent and their prompts since the last poll.

        Without marks, as on the first poll, the sessions and prompts already there are
        history: the newest page sets the marks and wakes nobody.

        Args:
            previous: The last poll's state, or None on the first poll.
            horizon: The latest time a mark may move to.
            me: The actor Omnissiah acts as.

        Returns:
            The new sessions and prompts and the new marks. A key the API refuses the
            sessions to answers none and keeps the marks.
        """
        opened = previous.sessions if previous is not None else None
        prompted = previous.prompts if previous is not None else None
        baseline = opened is None or prompted is None
        if opened is None or prompted is None:
            opened = prompted = Mark(at=horizon)
        try:
            rows = await self._sessions_since(
                me.actor_id, None if baseline else min(opened.at, prompted.at)
            )
        except StanduplessAPIError as error:
            if error.status_code != HTTPStatus.FORBIDDEN:
                raise
            logger.warning(
                "The Standupless key cannot read its agent sessions, so only handovers, "
                "mentions and watched comments wake agents: %s",
                error,
            )
            return _SessionRead() if baseline else _SessionRead(sessions=opened, marks=prompted)
        except KeyError:
            logger.warning("The Standupless workspace has no agent sessions for this key")
            return _SessionRead() if baseline else _SessionRead(sessions=opened, marks=prompted)
        found = [session_notice(row) for row in rows]
        stamped = [(notice.session_id, _utc(notice.created_at)) for notice in found]
        if baseline:
            return _SessionRead(
                sessions=opened.advance(stamped, horizon), marks=prompted.advance([], horizon)
            )
        fresh = [
            notice
            for notice, (session_id, stamp) in zip(found, stamped, strict=True)
            if opened.is_new(session_id, stamp)
        ]
        fresh.sort(key=lambda notice: (_utc(notice.created_at), notice.session_id))
        prompts, read = await self._new_prompts(found, prompted)
        return _SessionRead(
            opened=tuple(fresh),
            prompts=tuple(prompts),
            sessions=opened.advance(stamped, horizon),
            marks=prompted.advance(read, horizon),
        )

    async def _new_prompts(
        self, sessions: Sequence[SessionNotice], mark: Mark
    ) -> tuple[list[PromptNotice], list[tuple[str, datetime]]]:
        """Read the prompts the agent's sessions gained since a mark.

        Args:
            sessions: The agent's sessions read this poll.
            mark: How far the prompts were read.

        Returns:
            The new prompts, oldest first, and the ID and stamp of every activity read.
        """
        prompts: list[PromptNotice] = []
        read: list[tuple[str, datetime]] = []
        for session in sessions:
            if _utc(session.updated_at) < mark.at:
                continue
            path = f"{self._sessions_path}/{quote(session.session_id, safe='')}/activities"
            try:
                rows = await self._http.pages(path, "items", {"limit": PAGE_LIMIT})
            except KeyError:
                continue
            for row in rows:
                activity_id = identifier(row, "id")
                stamp = _utc(timestamp(row, "created_at"))
                read.append((activity_id, stamp))
                if mark.is_new(activity_id, stamp) and (prompt := prompt_notice(row)) is not None:
                    prompts.append(prompt)
        prompts.sort(key=lambda prompt: (_utc(prompt.created_at), prompt.activity_id))
        return prompts, read

    async def _sessions_since(self, agent_id: str, floor: datetime | None) -> list[JsonObject]:
        """Read the agent's sessions, most recently updated first, back to a time.

        Args:
            agent_id: The agent's own user ID.
            floor: The time to read back to, or None to read only the newest page.

        Returns:
            The sessions read, most recently updated first.
        """
        rows: list[JsonObject] = []
        page_cursor: str | None = None
        for _ in range(SESSION_MAX_PAGES):
            params: dict[str, QueryValue] = {"agent_id": agent_id, "limit": PAGE_LIMIT}
            if page_cursor is not None:
                params["cursor"] = page_cursor
            body = await self._http.request(
                "GET", self._sessions_path, params=params, missing=self._sessions_path
            )
            page = objects(body, "items")
            rows.extend(page)
            page_cursor = optional_string(body, "next_cursor")
            if floor is None or page_cursor is None:
                break
            if any(_utc(timestamp(row, "updated_at")) < floor for row in page):
                break
        return rows

    async def _watched_comments(
        self,
        tracked: dict[str, _Tracked],
        horizon: datetime,
        me: Actor,
        aliases: frozenset[str],
    ) -> list[Event]:
        """Read the new comments on every watched issue, advancing their marks in place.

        Args:
            tracked: The watched issues, by ID; an issue found gone is dropped.
            horizon: The latest time a comment mark may move to.
            me: The actor Omnissiah acts as.
            aliases: The installation's mention aliases.

        Returns:
            One event per new comment for each agent watching its issue.
        """
        events: list[Event] = []
        for issue_id, entry in sorted(tracked.items()):
            comments = await self._comments(issue_id, entry.key)
            if comments is None:
                del tracked[issue_id]
                continue
            found, tracked[issue_id] = _new_comments(entry, comments, horizon)
            if not entry.baseline:
                for comment in found:
                    events.extend(_flatten(_comment_events(entry, comment, me, aliases)))
        return events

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

    async def _issue(self, issue_id: str) -> Issue | None:
        """Read one issue by ID.

        Args:
            issue_id: The issue's ID.

        Returns:
            The issue, or None if it is gone.
        """
        path = f"{self._issues_path}/{quote(issue_id, safe='')}"
        try:
            row = await self._http.request("GET", path, missing=path)
        except KeyError:
            return None
        return await self._tracker.issue_from_wire(row)

    async def _handover(
        self, issue_id: str, issue: Issue, kind: SummonsKind, row: JsonObject, me: Actor
    ) -> Summons | None:
        """Describe an issue newly delegated or assigned to the agent as a summons.

        Args:
            issue_id: The issue's ID.
            issue: The issue.
            kind: Whether it was delegated or assigned.
            row: The issue's row from the issue list.
            me: The actor Omnissiah acts as.

        Returns:
            The summons, or None when the agent made the change itself.
        """
        updated_at = _utc(timestamp(row, "updated_at"))
        path = f"{self._issues_path}/{quote(issue_id, safe='')}/activity"
        fallback = Handover(occurred_at=updated_at)
        try:
            body = await self._http.request("GET", path, params={"limit": PAGE_LIMIT}, missing=path)
        except KeyError:
            handover = fallback
        else:
            handover = handover_from_activity(
                objects(body, "activity"), kind, me.actor_id, fallback
            )
        if handover.actor_id == me.actor_id:
            return None
        actor = None
        if handover.actor_id is not None:
            name = await self._name(handover.actor_id)
            actor = Actor(handover.actor_id, name, handover.actor_kind)
        return Summons(
            kind=kind,
            issue=issue,
            upstream_id=handover_upstream_id(kind, issue.key, updated_at),
            occurred_at=_utc(handover.occurred_at),
            source=_source(issue.key),
            actor=actor,
        )

    async def _name(self, user_id: str) -> str:
        """Name a workspace member, reading the member list once.

        Args:
            user_id: The member's user ID.

        Returns:
            The member's display name, or the ID when the workspace does not list them.
        """
        if self._names is None:
            body = await self._http.request("GET", self._members_path, missing=self._members_path)
            self._names = {
                identifier(member, "user_id"): string(member, "display_name")
                for member in objects(body, "members")
            }
        return self._names.get(user_id, user_id)

    async def _mentions(
        self, mark: Mark | None, horizon: datetime
    ) -> tuple[list[MentionNotice], Mark | None]:
        """Read the mentions of the agent its inbox gained since the last poll.

        Without a mark, as on the first poll, the mentions already there are history:
        the newest page sets the mark and wakes nobody.

        Args:
            mark: How far the inbox was read, or None if it never was.
            horizon: The latest time the mark may move to.

        Returns:
            The new mentions, oldest first, and the inbox's new mark. A key the API
            refuses the inbox to answers no mentions and keeps the mark.
        """
        try:
            rows = await self._inbox_since(mark)
        except StanduplessAPIError as error:
            if error.status_code != HTTPStatus.FORBIDDEN:
                raise
            logger.warning(
                "The Standupless key cannot read its inbox, so only mentions in watched "
                "issues' comments wake agents: %s",
                error,
            )
            return [], mark
        except KeyError:
            logger.warning("The Standupless workspace has no inbox for this key")
            return [], mark
        stamped = [
            (identifier(row, "notification_id"), _utc(timestamp(row, "created_at"))) for row in rows
        ]
        if mark is None:
            return [], Mark(at=horizon).advance(stamped, horizon)
        found = [
            notice
            for row, (notification_id, stamp) in zip(rows, stamped, strict=True)
            if mark.is_new(notification_id, stamp) and (notice := mention_notice(row)) is not None
        ]
        found.sort(key=lambda notice: (_utc(notice.occurred_at), notice.notification_id))
        return found, mark.advance(stamped, horizon)

    async def _inbox_since(self, mark: Mark | None) -> list[JsonObject]:
        """Read the agent's mention notifications, newest first, back to a mark.

        Args:
            mark: How far the inbox was read, or None to read only the newest page.

        Returns:
            The notifications read, newest first.
        """
        rows: list[JsonObject] = []
        page_cursor: str | None = None
        for _ in range(INBOX_MAX_PAGES):
            params: dict[str, QueryValue] = {
                "kind": MENTION_KINDS,
                "include_snoozed": True,
                "limit": INBOX_PAGE_LIMIT,
            }
            if page_cursor is not None:
                params["cursor"] = page_cursor
            body = await self._http.request(
                "GET", self._inbox_path, params=params, missing=self._inbox_path
            )
            page = objects(body, "notifications")
            rows.extend(page)
            page_cursor = optional_string(body, "next_cursor")
            if mark is None or page_cursor is None or _reaches(page, mark):
                break
        return rows


def _reaches(page: Sequence[JsonObject], mark: Mark) -> bool:
    """Report whether a page of notifications reaches back past a mark.

    Args:
        page: The notifications, newest first.
        mark: How far the inbox was read.

    Returns:
        True if any notification on the page is stamped before the mark.
    """
    return any(_utc(timestamp(row, "created_at")) < mark.at for row in page)


def _scope_router(scopes: Mapping[AgentId, Scope]) -> SummonsRouter:
    """Build a router that routes each summons by the agents' scopes alone.

    Args:
        scopes: Each agent's scope.

    Returns:
        A router waking the first agent, in agent order, whose scope holds the issue,
        or the ad-hoc SME.
    """
    owners = sorted(scopes.items())

    async def route(summons: Summons) -> Event:
        """Route one summons.

        Args:
            summons: The summons.

        Returns:
            The event for the SME it wakes.
        """
        return route_summons(summons, owners)

    return route


@dataclass(frozen=True, slots=True)
class _Pending:
    """One upstream change, to be copied to every agent watching its issue.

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


def _unique(events: Iterable[Event]) -> list[Event]:
    """Keep the first event of each key for each agent.

    A mention seen both in the inbox and in a watched issue's comments shares its key, so
    the summons, listed first, is the copy kept.

    Args:
        events: The events, summonses first.

    Returns:
        The events without repeats, in the same order.
    """
    seen: set[tuple[str, AgentId]] = set()
    kept: list[Event] = []
    for event in events:
        if (event.event_id, event.agent_id) not in seen:
            seen.add((event.event_id, event.agent_id))
            kept.append(event)
    return kept


def _comment_events(
    entry: _Tracked,
    found: tuple[Comment, JsonObject],
    me: Actor,
    aliases: frozenset[str] = frozenset(),
) -> _Pending | None:
    """Describe a new comment, or drop it.

    Args:
        entry: The watched issue the comment is on.
        found: The comment and its raw row.
        me: The actor Omnissiah acts as.
        aliases: The installation's mention aliases, which mention the agent as text.

    Returns:
        The change, or None for Omnissiah's own comment.
    """
    comment, row = found
    mentioned = strings(row, "mentions")
    if mentions_any(comment.body, aliases):
        mentioned = (*mentioned, me.actor_id)
    reason = comment_reason(comment, mentioned, me)
    if reason is None:
        return None
    return _Pending(
        agents=entry.watchers,
        reason=reason,
        key_parts=(comment.comment_id,),
        occurred_at=_utc(comment.created_at),
        subject=entry.title,
        issue=entry.key,
        source=_source(entry.key),
        actor=comment.author,
    )


def _new_comments(
    entry: _Tracked, comments: Sequence[tuple[Comment, JsonObject]], horizon: datetime
) -> tuple[list[tuple[Comment, JsonObject]], _Tracked]:
    """Pick out the comments not seen before and advance the issue's comment mark.

    Args:
        entry: The watched issue.
        comments: Every comment on it.
        horizon: The latest time the mark may move to.

    Returns:
        The new comments, oldest first, and the issue with its mark moved past them.
    """
    stamped = [(comment.comment_id, _utc(comment.created_at)) for comment, _ in comments]
    seen = entry.seen
    if seen is None:
        if not stamped:
            return [], replace(entry, baseline=False)
        seen = Mark(at=min([horizon, *(stamp for _, stamp in stamped)]))
    found = [
        (comment, row)
        for (comment, row), (comment_id, stamp) in zip(comments, stamped, strict=True)
        if seen.is_new(comment_id, stamp)
    ]
    mark = seen.advance(stamped, horizon)
    return found, replace(entry, seen=mark, baseline=False)


def _summoned_to(
    known: _Tracked | None, issue: Issue, followed: frozenset[IssueKey]
) -> tuple[AgentId, ...]:
    """Find the agents summoned to an issue.

    Args:
        known: What the last poll recorded for the issue, if anything.
        issue: The issue.
        followed: The issues the ad-hoc SME was summoned to, from the summons ledger.

    Returns:
        The agents the cursor remembers summoning to it, and the ad-hoc SME if the
        ledger holds it, sorted.
    """
    agents = set(known.summoned) if known is not None else set[AgentId]()
    if issue.key in followed:
        agents.add(ADHOC_AGENT_ID)
    return tuple(sorted(agents))


def _track(
    issue: Issue,
    agents: tuple[AgentId, ...],
    summoned: tuple[AgentId, ...],
    known: _Tracked | None,
    previous: _State | None,
) -> _Tracked:
    """Record who watches an issue, keeping its comment high-water mark.

    An issue watched for the first time on the first poll has its comments treated as
    history. One watched for the first time later counts every comment written since
    the last poll's read as new, so a request posted just as the issue came into view
    still wakes its agents.

    Args:
        issue: The issue.
        agents: The agents whose scope holds it.
        summoned: The agents summoned to it.
        known: What the last poll recorded for it, if anything.
        previous: The last poll's state, or None on the first poll.

    Returns:
        The issue's new tracking record.
    """
    if known is not None:
        return _Tracked(issue.key, issue.title, agents, known.seen, summoned=summoned)
    if previous is None:
        return _Tracked(issue.key, issue.title, agents, baseline=True, summoned=summoned)
    since = _parse_time(previous.synced_at)
    return _Tracked(issue.key, issue.title, agents, seen=Mark(at=since), summoned=summoned)


def _follow(entry: _Tracked | None, summoned: _Summoned, previous: _State | None) -> _Tracked:
    """Watch the issue a summons was routed to on behalf of the SME it woke.

    Args:
        entry: The issue's tracking record, if it is already watched.
        summoned: The routed summons.
        previous: The last poll's state, or None on the first poll.

    Returns:
        The issue's tracking record, with the SME among those summoned to it.
    """
    agent_id = summoned.event.agent_id
    if entry is None:
        return _track(summoned.issue, (), (agent_id,), None, previous)
    return replace(entry, summoned=tuple(sorted({*entry.summoned, agent_id})))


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
                "summoned": list(entry.summoned),
                "seen_at": None if entry.seen is None else entry.seen.at.isoformat(),
                "seen_ids": {} if entry.seen is None else entry.seen.ids_body(),
            }
            for issue_id, entry in sorted(state.issues.items())
        },
        "held": {
            issue_id: {"delegated": holding.delegated, "assigned": holding.assigned}
            for issue_id, holding in sorted(state.held.items())
        },
        "inbox": _mark_body(state.inbox),
        "sessions": _mark_body(state.sessions),
        "prompts": _mark_body(state.prompts),
    }
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _mark_body(mark: Mark | None) -> dict[str, object] | None:
    """Convert a read mark into its cursor body.

    Args:
        mark: The mark, or None if nothing was read.

    Returns:
        The mark's time under `at` and its kept IDs under `ids`, or None.
    """
    return None if mark is None else {"at": mark.at.isoformat(), "ids": mark.ids_body()}


def _optional_mark(raw: object, what: str) -> Mark | None:
    """Parse a read mark a cursor may lack.

    Args:
        raw: The mark's body, or None.
        what: What the mark is of, for the error message.

    Returns:
        The mark, or None if there is none.

    Raises:
        CursorError: If the mark is malformed.
    """
    return None if raw is None else _decode_mark(_object(raw, what))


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
        held = {
            issue_id: _decode_holding(_object(raw, "holding"))
            for issue_id, raw in _object(body.get("held"), "held").items()
        }
        return _State(
            _text(body.get("synced_at"), "synced_at"),
            scopes,
            issues,
            held,
            _optional_mark(body.get("inbox"), "inbox"),
            _optional_mark(body.get("sessions"), "sessions"),
            _optional_mark(body.get("prompts"), "prompts"),
        )
    except (ValueError, TypeError, OverflowError) as error:
        if isinstance(error, CursorError):
            raise
        msg = "cursor is malformed"
        raise CursorError(msg) from error


def _decode_tracked(raw: dict[str, object]) -> _Tracked:
    """Parse one watched issue from a cursor.

    Args:
        raw: The issue's entry.

    Returns:
        The watched issue.

    Raises:
        CursorError: If the entry is malformed.
    """
    seen_at = raw.get("seen_at")
    seen = None
    if seen_at is not None:
        seen = _decode_mark({"at": seen_at, "ids": raw.get("seen_ids")})
    return _Tracked(
        key=IssueKey(_text(raw.get("key"), "key")),
        title=_text(raw.get("title"), "title"),
        agents=tuple(AgentId(_text(item, "agent")) for item in _list(raw.get("agents"))),
        seen=seen,
        summoned=tuple(AgentId(_text(item, "agent")) for item in _list(raw.get("summoned"))),
    )


def _decode_holding(raw: dict[str, object]) -> Holding:
    """Parse what the agent holds of one issue from a cursor.

    Args:
        raw: The holding's entry.

    Returns:
        The holding.

    Raises:
        CursorError: If the entry is malformed.
    """
    delegated = raw.get("delegated")
    assigned = raw.get("assigned")
    if not isinstance(delegated, bool) or not isinstance(assigned, bool):
        msg = "a holding must name two booleans"
        raise CursorError(msg)
    return Holding(delegated=delegated, assigned=assigned)


def _decode_mark(raw: dict[str, object]) -> Mark:
    """Parse a read mark from a cursor.

    Args:
        raw: The mark's time under `at` and its kept IDs under `ids`.

    Returns:
        The mark.

    Raises:
        CursorError: If the mark is malformed.
    """
    try:
        return Mark.parse(_parse_time(_text(raw.get("at"), "mark time")), raw.get("ids"))
    except MarkError as error:
        raise CursorError(str(error)) from error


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
