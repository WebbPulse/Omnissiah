"""Tests for the Linear poller against an in-memory Linear GraphQL server served by respx."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx
import pytest
import respx

from omnissiah.adapters.linear import (
    LINEAR_API_URL,
    LINEAR_SOURCE,
    LinearClient,
    LinearCursorError,
    LinearEventSource,
    LinearPrompted,
    LinearSessionCreated,
    linear_poll_loop,
    normalize,
)
from omnissiah.adapters.linear.normalize import (
    LinearIssueUpdated,
    delegation_summons,
    session_summons,
)
from omnissiah.adapters.linear.parse import as_object, field_object, field_str
from omnissiah.adapters.polling import CursorFile, PollLoop, PollTiming
from omnissiah.core.events import event_key
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentId,
    Issue,
    IssueKey,
    Scope,
    Secret,
    Status,
    StatusCategory,
    WakeReason,
)
from omnissiah.core.registry import ADHOC_AGENT_ID
from omnissiah.core.scheduling import coalesce
from omnissiah.core.summons import SummonsKind, route_summons, summons_event
from tests.fakes import ManualClock

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence
    from pathlib import Path

    from omnissiah.core.interfaces import EventSource
    from omnissiah.core.models import Event
    from omnissiah.core.summons import Summons

pytestmark = [pytest.mark.anyio, pytest.mark.component]

TOKEN = "lin_oauth_test_token_value"  # noqa: S105
APP_ID = "app-user-1"
OTHER_APP_ID = "app-user-2"
PAGE = 2
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
ENG = AgentId("sme-eng")
OPS = AgentId("sme-ops")
SCOPES: Mapping[AgentId, Scope] = {
    ENG: Scope(team_keys=frozenset({"ENG"})),
    OPS: Scope(labels=frozenset({"ops"})),
}
HUMAN = {"id": "user-1", "displayName": "Ada", "app": False}
APP_URL = "https://linear.app/acme/profiles/omnissiah"

type Json = dict[str, object]

APP_VIEWER: Json = {"id": APP_ID, "displayName": "Omnissiah", "app": True, "url": APP_URL}
APP_USER: Json = {"id": APP_ID, "displayName": "Omnissiah", "app": True}


def _iso(at: datetime) -> str:
    """Format a time the way Linear does."""
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _issue_node(
    key: str,
    labels: Sequence[str] = (),
    project: str | None = None,
    *,
    state: str = "unstarted",
) -> Json:
    """Build a Linear issue node."""
    return {
        "id": f"uuid-{key}",
        "identifier": key,
        "title": f"Title of {key}",
        "description": None,
        "url": f"https://linear.app/acme/issue/{key}",
        "state": {"name": state.title(), "type": state},
        "assignee": None,
        "delegate": None,
        "labels": {"nodes": [{"name": label} for label in labels]},
        "project": None if project is None else {"id": project},
        "parent": None,
    }


def _page(nodes: list[Json], after: object) -> Json:
    """Slice a connection page of `PAGE` nodes after an index cursor."""
    start = int(after) if isinstance(after, str) else 0
    end = start + PAGE
    return {
        "nodes": nodes[start:end],
        "pageInfo": {"hasNextPage": end < len(nodes), "endCursor": str(end)},
    }


def _time(node: Mapping[str, object], key: str) -> datetime:
    """Parse a node's timestamp field."""
    return datetime.fromisoformat(field_str(node, key))


@dataclass
class FakeLinear:
    """An in-memory Linear workspace that answers the poller's GraphQL operations."""

    sessions: list[Json] = field(default_factory=list[Json])
    activities: list[Json] = field(default_factory=list[Json])
    issues: list[Json] = field(default_factory=list[Json])
    comments: list[Json] = field(default_factory=list[Json])
    viewer: Json = field(default_factory=lambda: dict(APP_VIEWER))
    operations: list[str] = field(default_factory=list[str])
    variables: list[Mapping[str, object]] = field(default_factory=list["Mapping[str, object]"])
    queued: list[httpx.Response] = field(default_factory=list[httpx.Response])

    def add_session(  # noqa: PLR0913
        self,
        session_id: str,
        key: str,
        created_at: datetime,
        *,
        updated_at: datetime | None = None,
        labels: Sequence[str] = (),
        app_id: str = APP_ID,
        creator: Json | None = None,
        comment_id: str | None = None,
    ) -> Json:
        """Store an agent session."""
        session: Json = {
            "id": session_id,
            "createdAt": _iso(created_at),
            "updatedAt": _iso(updated_at or created_at),
            "appUser": {"id": app_id},
            "creator": HUMAN if creator is None else creator,
            "comment": None if comment_id is None else {"id": comment_id},
            "issue": _issue_node(key, labels),
        }
        self.sessions.append(session)
        return session

    def add_prompt(
        self,
        activity_id: str,
        session: Json,
        created_at: datetime,
        body: str,
        *,
        signal: str | None = None,
    ) -> None:
        """Store a prompt activity in a session."""
        self.activities.append(
            {
                "id": activity_id,
                "createdAt": _iso(created_at),
                "signal": signal,
                "user": HUMAN,
                "content": {"body": body},
                "agentSession": session,
            }
        )

    def add_issue(
        self,
        key: str,
        *,
        project: str | None = None,
        labels: Sequence[str] = (),
        updated_at: datetime = NOW - timedelta(days=1),
        delegate: Json | None = None,
    ) -> Json:
        """Store an open issue, maybe delegated to an app user."""
        node = {
            **_issue_node(key, labels, project),
            "delegate": delegate,
            "updatedAt": _iso(updated_at),
        }
        self.issues.append(node)
        return node

    def add_comment(  # noqa: PLR0913
        self,
        comment_id: str,
        issue: Json | None,
        created_at: datetime,
        body: str = "A thought",
        *,
        user: Json | None = None,
        session_app: str | None = None,
        parent_session_app: str | None = None,
    ) -> None:
        """Store a comment, on an issue or not, maybe in an agent session's thread."""
        self.comments.append(
            {
                "id": comment_id,
                "body": body,
                "createdAt": _iso(created_at),
                "parent": (
                    None
                    if parent_session_app is None
                    else {"id": "root", "agentSession": {"appUser": {"id": parent_session_app}}}
                ),
                "user": HUMAN if user is None else user,
                "botActor": None,
                "externalUser": None,
                "agentSession": (None if session_app is None else {"appUser": {"id": session_app}}),
                "issue": issue,
            }
        )

    def change(self, node: Json, updated_at: datetime, **fields: object) -> None:
        """Change an issue's fields and stamp its update time."""
        node.update(fields)
        node["updatedAt"] = _iso(updated_at)

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one GraphQL request."""
        if self.queued:
            return self.queued.pop(0)
        payload = as_object(json.loads(request.content), "payload")
        operation = field_str(payload, "operationName")
        variables = field_object(payload, "variables")
        self.operations.append(operation)
        self.variables.append(variables)
        if operation == "Viewer":
            return httpx.Response(200, json={"data": {"viewer": self.viewer}})
        if operation == "UpdatedAgentSessions":
            ordered = sorted(self.sessions, key=lambda s: _time(s, "updatedAt"), reverse=True)
            page = _page(ordered, variables.get("after"))
            return httpx.Response(200, json={"data": {"agentSessions": page}})
        if operation == "Issues":
            page = _page(self.issues, variables.get("after"))
            return httpx.Response(200, json={"data": {"issues": page}})
        streams = {
            "UpdatedIssues": ("issues", self.issues, "updatedAt"),
            "NewComments": ("comments", self.comments, "createdAt"),
            "PromptActivities": ("agentActivities", self.activities, "createdAt"),
        }
        assert operation in streams
        name, nodes, stamp = streams[operation]
        since = datetime.fromisoformat(field_str(variables, "since"))
        matching = [node for node in nodes if _time(node, stamp) >= since]
        page = _page(matching, variables.get("after"))
        return httpx.Response(200, json={"data": {name: page}})

    def count(self, operation: str) -> int:
        """Count the requests made for an operation."""
        return self.operations.count(operation)


@dataclass
class Routing:
    """Routing scopes that a test can change between polls."""

    scopes: dict[AgentId, Scope]
    reads: int = 0

    async def __call__(self) -> Mapping[AgentId, Scope]:
        """Return the scopes as they are now."""
        self.reads += 1
        return dict(self.scopes)


@pytest.fixture
def linear() -> Iterator[FakeLinear]:
    """Serve a fake Linear workspace at the GraphQL endpoint."""
    fake = FakeLinear()
    with respx.mock(assert_all_called=False) as router:
        router.post(LINEAR_API_URL).mock(side_effect=fake.handle)
        yield fake


@pytest.fixture
def clock() -> ManualClock:
    """A clock fixed at `NOW`."""
    return ManualClock(NOW)


@pytest.fixture
def client() -> LinearClient:
    """A client that gives up on the first rate limit instead of sleeping."""
    return LinearClient(Secret(TOKEN), http=httpx.AsyncClient(), max_retries=0)


@pytest.fixture
def routing() -> Routing:
    """Routing scopes starting at `SCOPES`."""
    return Routing(dict(SCOPES))


@pytest.fixture
def source(client: LinearClient, clock: ManualClock, routing: Routing) -> LinearEventSource:
    """A poller over the fake workspace with the default hour of lookback."""
    return LinearEventSource(client, routing, clock=clock)


def _issue(key: str) -> Issue:
    """Build the issue `_issue_node` describes."""
    return Issue(
        key=IssueKey(key),
        title=f"Title of {key}",
        status=Status("Todo", StatusCategory.UNSTARTED),
        url=f"https://linear.app/acme/issue/{key}",
    )


def test_poller_satisfies_the_event_source_protocol(source: LinearEventSource) -> None:
    """The poller type-checks as an `EventSource`."""
    as_source: EventSource = source
    assert as_source is source


async def test_delegated_session_becomes_a_delegation_event(
    linear: FakeLinear, source: LinearEventSource
) -> None:
    """A session started without a comment wakes the issue's agent as a delegation."""
    created = NOW - timedelta(minutes=5)
    linear.add_session("session-1", "ENG-1", created)

    page = await source.poll(None)

    assert len(page.events) == 1
    event = page.events[0]
    assert event.event_id == event_key(WakeReason.DELEGATION, LINEAR_SOURCE, "session-1")
    assert event.agent_id == ENG
    assert event.reason is WakeReason.DELEGATION
    assert event.occurred_at == created
    assert event.issue == IssueKey("ENG-1")
    assert event.agent_session_id == "session-1"
    assert event.subject == "Title of ENG-1"
    assert event.actor == Actor("user-1", "Ada", ActorKind.HUMAN)
    assert event.source == LINEAR_SOURCE


async def test_mention_session_is_keyed_by_its_comment(
    linear: FakeLinear, source: LinearEventSource
) -> None:
    """A session started by an @mention is a mention in the comment key family."""
    linear.add_session("session-1", "ENG-1", NOW - timedelta(minutes=1), comment_id="comment-9")

    page = await source.poll(None)

    assert [e.reason for e in page.events] == [WakeReason.MENTION]
    assert page.events[0].event_id == event_key(WakeReason.COMMENT, LINEAR_SOURCE, "comment-9")


async def test_prompt_becomes_a_comment_keyed_by_the_activity(
    linear: FakeLinear, source: LinearEventSource
) -> None:
    """A follow-up prompt wakes the agent with its first line as the subject."""
    session = linear.add_session("session-1", "ENG-1", NOW - timedelta(days=2))
    linear.add_prompt("activity-1", session, NOW - timedelta(minutes=2), "Rebase it\nplease")

    page = await source.poll(None)

    assert len(page.events) == 1
    event = page.events[0]
    assert event.reason is WakeReason.COMMENT
    assert event.event_id == event_key(WakeReason.COMMENT, LINEAR_SOURCE, "activity-1")
    assert event.subject == "Rebase it"
    assert event.agent_session_id == "session-1"


async def test_a_stop_prompt_becomes_a_stop_keyed_by_the_activity(
    linear: FakeLinear, source: LinearEventSource
) -> None:
    """A prompt carrying Linear's stop signal wakes the agent with a stop, not a comment."""
    session = linear.add_session("session-1", "ENG-1", NOW - timedelta(days=2))
    linear.add_prompt("activity-1", session, NOW - timedelta(minutes=1), "", signal="stop")

    page = await source.poll(None)

    assert len(page.events) == 1
    event = page.events[0]
    assert event.reason is WakeReason.STOP
    assert event.event_id == event_key(WakeReason.STOP, LINEAR_SOURCE, "activity-1")
    assert event.subject == "Title of ENG-1"
    assert event.agent_session_id == "session-1"


async def test_a_session_summons_one_owner_anywhere_and_drops_other_apps_and_its_own(
    linear: FakeLinear, source: LinearEventSource
) -> None:
    """A session wakes one SME: its scope's, or the ad-hoc SME outside every scope."""
    at = NOW - timedelta(minutes=1)
    linear.add_session("both", "ENG-1", at, labels=("ops",))
    linear.add_session("nobody", "WEB-1", at)
    linear.add_session("other-app", "ENG-2", at, app_id=OTHER_APP_ID)
    linear.add_session("own", "ENG-3", at, creator={"id": APP_ID, "displayName": "O", "app": True})

    page = await source.poll(None)

    assert sorted((e.agent_id, e.agent_session_id) for e in page.events) == [
        (ADHOC_AGENT_ID, "nobody"),
        (ENG, "both"),
    ]


async def test_events_are_returned_oldest_first(
    linear: FakeLinear, source: LinearEventSource
) -> None:
    """Sessions and prompts are merged into one stream ordered by when they happened."""
    session = linear.add_session("session-1", "ENG-1", NOW - timedelta(minutes=30))
    linear.add_prompt("activity-1", session, NOW - timedelta(minutes=10), "go")
    linear.add_session("session-2", "ENG-2", NOW - timedelta(minutes=20))

    page = await source.poll(None)

    assert [e.occurred_at for e in page.events] == sorted(e.occurred_at for e in page.events)
    assert [e.reason for e in page.events] == [
        WakeReason.DELEGATION,
        WakeReason.DELEGATION,
        WakeReason.COMMENT,
    ]


async def test_first_poll_starts_one_lookback_ago(
    linear: FakeLinear, source: LinearEventSource
) -> None:
    """A poll without a cursor ignores history older than the lookback."""
    linear.add_session("old", "ENG-1", NOW - timedelta(hours=3))

    page = await source.poll(None)

    prompts = linear.variables[linear.operations.index("PromptActivities")]
    assert page.events == ()
    assert prompts["since"] == (NOW - timedelta(hours=1)).isoformat()


async def test_repolling_with_the_cursor_returns_nothing_twice(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """The cursor skips what was returned, even entities created at the same instant."""
    at = NOW - timedelta(minutes=1)
    session = linear.add_session("session-1", "ENG-1", at)
    linear.add_prompt("activity-1", session, at, "first")
    first = await source.poll(None)

    clock.advance(timedelta(minutes=1))
    again = await source.poll(first.cursor)
    linear.add_session("session-2", "ENG-2", at)
    linear.add_prompt("activity-2", session, at, "second")
    later = await source.poll(again.cursor)

    assert len(first.events) == 2
    assert again.events == ()
    assert sorted(e.event_id for e in later.events) == sorted(
        [
            event_key(WakeReason.DELEGATION, LINEAR_SOURCE, "session-2"),
            event_key(WakeReason.COMMENT, LINEAR_SOURCE, "activity-2"),
        ]
    )


async def test_session_paging_stops_at_the_cursor(
    linear: FakeLinear, source: LinearEventSource
) -> None:
    """Sessions last updated before the cursor are never paged through."""
    for number in range(6):
        linear.add_session(f"old-{number}", "ENG-1", NOW - timedelta(days=3, minutes=number))
    linear.add_session("new", "ENG-2", NOW - timedelta(minutes=1))

    page = await source.poll(None)

    assert [e.agent_session_id for e in page.events] == ["new"]
    assert linear.count("UpdatedAgentSessions") == 1


async def test_updated_session_created_before_the_cursor_is_not_replayed(
    linear: FakeLinear, source: LinearEventSource
) -> None:
    """A session that only changed since the cursor does not count as new."""
    linear.add_session(
        "session-1", "ENG-1", NOW - timedelta(days=1), updated_at=NOW - timedelta(minutes=1)
    )

    page = await source.poll(None)

    assert page.events == ()


async def test_viewer_is_fetched_once(linear: FakeLinear, source: LinearEventSource) -> None:
    """A steady-state poll costs four requests: one per stream."""
    first = await source.poll(None)
    linear.operations.clear()
    await source.poll(first.cursor)

    assert linear.count("Viewer") == 0
    assert linear.operations == [
        "UpdatedAgentSessions",
        "PromptActivities",
        "NewComments",
        "UpdatedIssues",
    ]


async def test_webhook_and_poll_of_the_same_change_coalesce_to_one_event(
    linear: FakeLinear, source: LinearEventSource
) -> None:
    """Normalizing a webhook-shaped change yields the poller's keys, so switching dedups."""
    created = NOW - timedelta(minutes=1)
    session = linear.add_session("session-1", "ENG-1", created)
    linear.add_prompt("activity-1", session, created, "hi")
    polled = (await source.poll(None)).events
    human = Actor("user-1", "Ada", ActorKind.HUMAN)
    hook_session = LinearSessionCreated("session-1", APP_ID, created, _issue("ENG-1"), human, None)
    hooked = [
        route_summons(session_summons(hook_session), sorted(SCOPES.items())),
        *normalize(LinearPrompted("activity-1", hook_session, created, human, "hi"), SCOPES),
    ]

    wakes = coalesce([*polled, *hooked])

    assert {e.event_id for e in hooked} == {e.event_id for e in polled}
    assert len(wakes) == 1
    assert len(wakes[0].events) == 2


@pytest.mark.parametrize(
    "cursor",
    [
        "not json",
        "[]",
        '{"v": 3}',
        (
            '{"v": 4, "sessions": {"at": "2026-01-01T00:00:00+00:00", "ids": []}, '
            '"prompts": {"at": "2026-01-01T00:00:00+00:00", "ids": []}}'
        ),
        '{"v": 1, "sessions": {"at": "x", "ids": []}, "prompts": {"at": "x", "ids": []}}',
        '{"v": 1, "sessions": {"at": "2026-01-01T00:00:00+00:00", "ids": [1]}}',
    ],
)
async def test_poll_rejects_a_foreign_cursor(source: LinearEventSource, cursor: str) -> None:
    """A cursor this poller did not produce is refused."""
    with pytest.raises(LinearCursorError):
        await source.poll(cursor)


def test_cursor_file_round_trips(tmp_path: Path) -> None:
    """A saved cursor loads back, and saving None forgets it."""
    store = CursorFile(tmp_path / "state" / "linear.cursor")
    assert store.load() is None

    store.save("abc")
    loaded = store.load()
    store.save(None)

    assert loaded == "abc"
    assert store.load() is None


@dataclass
class Recorder:
    """Collects what a poll loop delivers, optionally failing."""

    delivered: list[Event] = field(default_factory=list["Event"])
    fail: bool = False

    async def __call__(self, events: Sequence[Event]) -> None:
        """Record delivered events, or fail if told to."""
        if self.fail:
            msg = "queue down"
            raise RuntimeError(msg)
        self.delivered.extend(events)


async def wait_after(loop: PollLoop) -> float:
    """Poll once and give the seconds the loop chose to wait before the next poll.

    Args:
        loop: The loop.

    Returns:
        The wait, in seconds.
    """
    await loop.poll_once()
    return loop.interval.total_seconds()


async def test_loop_delivers_then_saves_the_cursor(
    linear: FakeLinear, source: LinearEventSource, tmp_path: Path
) -> None:
    """A successful poll delivers its events and then persists the cursor."""
    linear.add_session("session-1", "ENG-1", NOW - timedelta(minutes=1))
    store = CursorFile(tmp_path / "linear.cursor")
    recorder = Recorder()
    loop = linear_poll_loop(source, store, recorder, interval=30)

    delay = await wait_after(loop)
    second = await wait_after(loop)

    assert delay == 30
    assert second == 30
    assert [e.agent_session_id for e in recorder.delivered] == ["session-1"]
    assert store.load() is not None


async def test_loop_keeps_the_cursor_when_delivery_fails(
    linear: FakeLinear, source: LinearEventSource, tmp_path: Path
) -> None:
    """Events that were not delivered are polled again rather than lost."""
    linear.add_session("session-1", "ENG-1", NOW - timedelta(minutes=1))
    store = CursorFile(tmp_path / "linear.cursor")
    recorder = Recorder(fail=True)
    loop = linear_poll_loop(source, store, recorder)

    with pytest.raises(RuntimeError):
        await loop.poll_once()
    recorder.fail = False
    await loop.poll_once()

    assert store.load() is not None
    assert len(recorder.delivered) == 1


async def test_loop_backs_off_on_errors_and_honors_retry_after(
    linear: FakeLinear, source: LinearEventSource, tmp_path: Path
) -> None:
    """Failures double the wait, a rate limit waits at least Retry-After, success resets."""
    limited = httpx.Response(429, headers={"Retry-After": "45"}, json={"errors": []})
    linear.queued = [
        httpx.Response(500, json={"errors": [{"message": "boom"}]}),
        httpx.Response(500, json={"errors": [{"message": "boom"}]}),
        limited,
        httpx.Response(200, json={"errors": [{"message": "boom"}]}),
    ]
    loop = linear_poll_loop(source, CursorFile(tmp_path / "c"), Recorder(), interval=20)

    delays = [await wait_after(loop) for _ in range(5)]

    assert delays == [20, 40, 80, 160, 20]


async def test_loop_waits_a_full_minute_for_a_long_retry_after(
    linear: FakeLinear, source: LinearEventSource, tmp_path: Path
) -> None:
    """A Retry-After longer than the backoff is honored."""
    linear.queued = [httpx.Response(429, headers={"Retry-After": "55"}, json={"errors": []})]
    loop = linear_poll_loop(source, CursorFile(tmp_path / "c"), Recorder(), interval=10)

    assert await wait_after(loop) == 55


async def test_loop_run_sleeps_between_polls(
    linear: FakeLinear, source: LinearEventSource, tmp_path: Path
) -> None:
    """`run` polls, then sleeps for the delay `poll_once` chose."""
    slept: list[float] = []

    class StopLoopError(Exception):
        """Ends the loop under test."""

    async def sleep(seconds: float) -> None:
        """Record a sleep and stop after the second."""
        slept.append(seconds)
        if len(slept) == 2:
            raise StopLoopError

    loop = linear_poll_loop(
        source,
        CursorFile(tmp_path / "c"),
        Recorder(),
        interval=15,
        timing=PollTiming(sleep=sleep),
    )

    with pytest.raises(StopLoopError):
        await loop.run()

    assert slept == [15, 15]
    assert linear.count("UpdatedAgentSessions") == 2


def test_loop_refuses_an_interval_that_would_exhaust_the_rate_limit(
    source: LinearEventSource, tmp_path: Path
) -> None:
    """Polling faster than every ten seconds is refused."""
    with pytest.raises(ValueError, match="at least 10s"):
        linear_poll_loop(source, CursorFile(tmp_path / "c"), Recorder(), interval=5)


PLATFORM = AgentId("sme-platform")
PLATFORM_SCOPE = Scope(project_ids=frozenset({"project-platform"}))


async def test_loop_routes_a_newly_resumed_agent_from_the_next_poll(
    linear: FakeLinear, source: LinearEventSource, routing: Routing, tmp_path: Path
) -> None:
    """A scope added between polls routes the next session without a restart."""
    recorder = Recorder()
    loop = linear_poll_loop(source, CursorFile(tmp_path / "linear.cursor"), recorder)
    linear.add_session("before", "WEB-1", NOW - timedelta(minutes=2), labels=("platform",))
    await loop.poll_once()
    routing.scopes[PLATFORM] = Scope(labels=frozenset({"platform"}))
    linear.add_session("after", "WEB-2", NOW - timedelta(minutes=1), labels=("platform",))

    await loop.poll_once()

    assert routing.reads == 2
    assert sorted((e.agent_id, e.agent_session_id) for e in recorder.delivered) == [
        (ADHOC_AGENT_ID, "before"),
        (PLATFORM, "after"),
    ]


@dataclass
class Router:
    """A summons router that routes by fixed scopes and records what it routed."""

    owners: list[tuple[AgentId, Scope]]
    routed: list[Summons] = field(default_factory=list["Summons"])
    summoned: set[IssueKey] = field(default_factory=set[IssueKey])

    async def __call__(self, summons: Summons) -> Event:
        """Route a summons, remembering an issue the ad-hoc SME was summoned to."""
        self.routed.append(summons)
        event = route_summons(summons, self.owners)
        if event.agent_id == ADHOC_AGENT_ID:
            self.summoned.add(summons.issue.key)
        return event

    async def adhoc(self) -> frozenset[IssueKey]:
        """Read the issues the ad-hoc SME was summoned to."""
        return frozenset(self.summoned)


@pytest.fixture
def router() -> Router:
    """A summons router over `SCOPES`."""
    return Router(sorted(SCOPES.items()))


@pytest.fixture
def summoning(
    client: LinearClient, clock: ManualClock, routing: Routing, router: Router
) -> LinearEventSource:
    """A poller handing its summonses to `router` and watching its summoned issues."""
    return LinearEventSource(client, routing, summons=router, summoned=router.adhoc, clock=clock)


async def test_delegation_outside_every_scope_wakes_the_adhoc_sme_within_one_poll(
    linear: FakeLinear, summoning: LinearEventSource, router: Router, clock: ManualClock
) -> None:
    """Delegating an issue no scope holds opens a session that summons the ad-hoc SME."""
    cursor = await _settled(summoning, clock)
    delegated = NOW + timedelta(seconds=30)
    linear.add_issue("WEB-1", updated_at=delegated, delegate=APP_USER)
    linear.add_session("session-1", "WEB-1", delegated)

    page = await summoning.poll(cursor)

    assert [(e.agent_id, e.reason, e.issue, e.agent_session_id) for e in page.events] == [
        (ADHOC_AGENT_ID, WakeReason.DELEGATION, IssueKey("WEB-1"), "session-1")
    ]
    assert page.events[0].event_id == event_key(WakeReason.DELEGATION, LINEAR_SOURCE, "session-1")
    assert [(s.kind, s.issue.key) for s in router.routed] == [
        (SummonsKind.DELEGATION, IssueKey("WEB-1"))
    ]


async def test_mention_session_outside_every_scope_wakes_the_adhoc_sme(
    linear: FakeLinear, summoning: LinearEventSource, router: Router
) -> None:
    """An @mention anywhere in the workspace summons the agent, keyed by its comment."""
    linear.add_session("session-1", "WEB-1", NOW - timedelta(minutes=1), comment_id="comment-9")

    page = await summoning.poll(None)

    assert [(e.agent_id, e.reason, e.event_id) for e in page.events] == [
        (
            ADHOC_AGENT_ID,
            WakeReason.MENTION,
            event_key(WakeReason.MENTION, LINEAR_SOURCE, "comment-9"),
        )
    ]
    assert [s.kind for s in router.routed] == [SummonsKind.MENTION]


async def test_an_issue_that_only_enters_a_scope_wakes_nothing(
    linear: FakeLinear,
    summoning: LinearEventSource,
    routing: Routing,
    router: Router,
    clock: ManualClock,
) -> None:
    """Creating, moving or reopening an issue into a scope, or growing a scope, wakes nobody."""
    moved = linear.add_issue("WEB-1")
    closed = linear.add_issue("ENG-2")
    closed["state"] = {"name": "Done", "type": "completed"}
    linear.add_issue("PLAT-1", project="project-platform")
    cursor = await _settled(summoning, clock)
    at = NOW + timedelta(seconds=30)
    linear.add_issue("ENG-9", updated_at=at)
    linear.change(moved, at, identifier="ENG-7")
    linear.change(closed, at, state={"name": "Todo", "type": "unstarted"})
    routing.scopes[PLATFORM] = PLATFORM_SCOPE

    page = await summoning.poll(cursor)

    assert page.events == ()
    assert router.routed == []
    assert linear.count("Issues") == 0


async def test_delegation_without_a_session_summons_once(
    linear: FakeLinear, summoning: LinearEventSource, router: Router, clock: ManualClock
) -> None:
    """Delegating to the app summons it even if Linear shows no session, and only once."""
    node = linear.add_issue("WEB-1")
    cursor = await _settled(summoning, clock)
    delegated = NOW + timedelta(seconds=30)
    linear.change(node, delegated, delegate=APP_USER)

    page = await summoning.poll(cursor)
    linear.change(node, delegated + timedelta(seconds=10), title="Renamed")
    edited = await summoning.poll(page.cursor)

    assert [(e.agent_id, e.reason, e.issue) for e in page.events] == [
        (ADHOC_AGENT_ID, WakeReason.DELEGATION, IssueKey("WEB-1"))
    ]
    assert page.events[0].event_id == event_key(
        WakeReason.DELEGATION, LINEAR_SOURCE, "assigned", "WEB-1", delegated.isoformat()
    )
    assert [s.kind for s in router.routed] == [SummonsKind.ASSIGNMENT]
    assert edited.events == ()


async def test_delegation_with_its_session_wakes_once(
    linear: FakeLinear, summoning: LinearEventSource, clock: ManualClock
) -> None:
    """The session Linear opens for a delegation carries it, so the issue change adds nothing."""
    node = linear.add_issue("ENG-1")
    cursor = await _settled(summoning, clock)
    delegated = NOW + timedelta(seconds=30)
    linear.change(node, delegated, delegate=APP_USER)
    linear.add_session("session-1", "ENG-1", delegated)

    page = await summoning.poll(cursor)
    again = await summoning.poll(page.cursor)

    assert [(e.agent_id, e.agent_session_id) for e in page.events] == [(ENG, "session-1")]
    assert again.events == ()


async def test_delegation_with_a_session_the_app_started_itself_still_summons(
    linear: FakeLinear, summoning: LinearEventSource, clock: ManualClock
) -> None:
    """A session the app opened is not a summons, so the delegation wakes the agent."""
    node = linear.add_issue("ENG-1")
    cursor = await _settled(summoning, clock)
    delegated = NOW + timedelta(seconds=30)
    linear.change(node, delegated, delegate=APP_USER)
    own: Json = {"id": APP_ID, "displayName": "O", "app": True}
    linear.add_session("session-1", "ENG-1", delegated, creator=own)

    page = await summoning.poll(cursor)

    assert [(e.agent_id, e.event_id) for e in page.events] == [
        (
            ENG,
            event_key(
                WakeReason.DELEGATION, LINEAR_SOURCE, "assigned", "ENG-1", delegated.isoformat()
            ),
        )
    ]


async def test_redelegating_an_issue_summons_again(
    linear: FakeLinear, summoning: LinearEventSource, clock: ManualClock
) -> None:
    """Taking the delegation back and giving it again is a new summons."""
    node = linear.add_issue("ENG-1")
    cursor = await _settled(summoning, clock)
    first_at = NOW + timedelta(seconds=10)
    linear.change(node, first_at, delegate=APP_USER)
    first = await summoning.poll(cursor)
    linear.change(node, first_at + timedelta(seconds=10), delegate=None)
    taken = await summoning.poll(first.cursor)
    second_at = first_at + timedelta(seconds=20)
    linear.change(node, second_at, delegate=APP_USER)

    second = await summoning.poll(taken.cursor)

    assert [e.agent_id for e in first.events] == [ENG]
    assert taken.events == ()
    assert [e.event_id for e in second.events] == [
        event_key(WakeReason.DELEGATION, LINEAR_SOURCE, "assigned", "ENG-1", second_at.isoformat())
    ]


async def test_delegation_to_another_app_wakes_nobody(
    linear: FakeLinear, summoning: LinearEventSource, clock: ManualClock
) -> None:
    """Only a delegation to this app summons it."""
    node = linear.add_issue("ENG-1")
    cursor = await _settled(summoning, clock)
    other: Json = {"id": OTHER_APP_ID, "displayName": "Other", "app": True}
    linear.change(node, NOW + timedelta(seconds=30), delegate=other)

    page = await summoning.poll(cursor)

    assert page.events == ()


async def test_follow_up_comment_on_a_summoned_unscoped_issue_reaches_the_adhoc_sme(
    linear: FakeLinear, summoning: LinearEventSource, router: Router, clock: ManualClock
) -> None:
    """After a summons outside every scope, a human's plain reply wakes the ad-hoc SME."""
    issue = linear.add_issue("WEB-1")
    other = linear.add_issue("WEB-2")
    linear.add_session("session-1", "WEB-1", NOW - timedelta(minutes=1))
    cursor = await _settled(summoning, clock)
    at = NOW + timedelta(seconds=30)
    linear.add_comment("comment-1", issue, at, "Any news?")
    linear.add_comment("comment-2", other, at)

    page = await summoning.poll(cursor)

    assert router.summoned == {IssueKey("WEB-1")}
    assert [(e.agent_id, e.reason, e.issue, e.event_id) for e in page.events] == [
        (ADHOC_AGENT_ID, WakeReason.COMMENT, IssueKey("WEB-1"), _comment_key("comment-1"))
    ]


async def test_prompt_in_a_session_outside_every_scope_reaches_the_adhoc_sme(
    linear: FakeLinear, source: LinearEventSource
) -> None:
    """A human's reply in the app's session on an unscoped issue wakes the ad-hoc SME."""
    session = linear.add_session("session-1", "WEB-1", NOW - timedelta(days=2))
    linear.add_prompt("activity-1", session, NOW - timedelta(minutes=1), "And the tests?")

    page = await source.poll(None)

    assert [(e.agent_id, e.reason, e.agent_session_id) for e in page.events] == [
        (ADHOC_AGENT_ID, WakeReason.COMMENT, "session-1")
    ]


async def test_mention_comment_outside_every_scope_summons_the_adhoc_sme(
    linear: FakeLinear, summoning: LinearEventSource, router: Router, clock: ManualClock
) -> None:
    """An @mention with no session, as with an API key, summons the agent anywhere."""
    issue = linear.add_issue("WEB-1")
    cursor = await _settled(summoning, clock)
    linear.add_comment("comment-1", issue, NOW + timedelta(seconds=30), f"[@O]({APP_URL})")

    page = await summoning.poll(cursor)

    assert [(e.agent_id, e.reason, e.event_id) for e in page.events] == [
        (ADHOC_AGENT_ID, WakeReason.MENTION, _comment_key("comment-1", WakeReason.MENTION))
    ]
    assert [s.kind for s in router.routed] == [SummonsKind.MENTION]


async def test_an_older_cursor_is_upgraded_without_waking_anyone(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """A cursor that tracked scopes is read as one that has not read issues yet."""
    at: Json = {"at": (NOW - timedelta(minutes=5)).isoformat(), "ids": []}
    held: Json = {"uuid-ENG-1": {"key": "ENG-1", "agents": [ENG]}}
    legacy = json.dumps(
        {"v": 3, "sessions": at, "prompts": at, "issues": at, "comments": at, "held": held}
    )
    linear.add_issue("ENG-1", updated_at=NOW - timedelta(minutes=2), delegate=APP_USER)

    upgraded = await source.poll(legacy)
    clock.advance(timedelta(minutes=1))
    node = linear.add_issue("ENG-2")
    linear.change(node, clock.now, delegate=APP_USER)
    page = await source.poll(upgraded.cursor)

    assert upgraded.events == ()
    assert upgraded.cursor is not None
    assert json.loads(upgraded.cursor)["v"] == 4
    assert [e.issue for e in page.events] == [IssueKey("ENG-2")]


async def test_delegation_webhook_and_poll_share_a_key(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """Normalizing a webhook-shaped delegation yields the poller's key."""
    node = linear.add_issue("WEB-1")
    cursor = await _settled(source, clock)
    delegated = NOW + timedelta(seconds=30)
    linear.change(node, delegated, delegate=APP_USER)
    polled = (await source.poll(cursor)).events
    update = LinearIssueUpdated("uuid-WEB-1", _issue("WEB-1"), delegated)
    hooked = route_summons(delegation_summons(update), sorted(SCOPES.items()))

    assert [hooked.event_id] == [e.event_id for e in polled]


async def _settled(source: LinearEventSource, clock: ManualClock) -> str:
    """Run the first poll and move the clock on, giving the cursor to poll from."""
    first = await source.poll(None)
    assert first.cursor is not None
    clock.advance(timedelta(minutes=1))
    return first.cursor


def _comment_key(comment_id: str, reason: WakeReason = WakeReason.COMMENT) -> str:
    """Build the key the poller gives a comment event."""
    return event_key(reason, LINEAR_SOURCE, comment_id)


async def test_comment_in_scope_wakes_each_holder_once(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """A new comment wakes every agent whose scope holds the issue, keyed by comment ID."""
    issue = linear.add_issue("ENG-1", labels=["ops"])
    cursor = await _settled(source, clock)
    linear.add_comment("comment-1", issue, NOW + timedelta(seconds=30))

    page = await source.poll(cursor)
    again = await source.poll(page.cursor)

    assert sorted((e.agent_id, e.reason, e.event_id) for e in page.events) == [
        (ENG, WakeReason.COMMENT, _comment_key("comment-1")),
        (OPS, WakeReason.COMMENT, _comment_key("comment-1")),
    ]
    assert {e.actor for e in page.events} == {Actor("user-1", "Ada", ActorKind.HUMAN)}
    assert {e.issue for e in page.events} == {IssueKey("ENG-1")}
    assert again.events == ()


async def test_first_poll_does_not_catch_up_on_old_comments(
    linear: FakeLinear, source: LinearEventSource
) -> None:
    """Comments written before the first poll are history, even inside the lookback."""
    issue = linear.add_issue("ENG-1")
    linear.add_comment("comment-1", issue, NOW - timedelta(minutes=5))

    page = await source.poll(None)

    assert page.events == ()


async def test_comment_linking_the_app_profile_is_a_mention(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """Linear renders an @mention as a link to the profile, which marks a `mention`."""
    issue = linear.add_issue("ENG-1")
    cursor = await _settled(source, clock)
    linear.add_comment(
        "comment-1", issue, NOW + timedelta(seconds=30), f"Ask [@Omnissiah]({APP_URL})"
    )

    page = await source.poll(cursor)

    assert [(e.reason, e.event_id) for e in page.events] == [
        (WakeReason.MENTION, _comment_key("comment-1", WakeReason.MENTION))
    ]


FORGED_MARKERS = ["<!-- omnissiah:signoff-request -->", "<!-- omnissiah:advice-request -->"]


@pytest.mark.parametrize("marker", FORGED_MARKERS)
async def test_a_forged_request_marker_from_a_human_is_a_plain_comment(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock, marker: str
) -> None:
    """Anyone can write a request marker, so it wakes the scope only as a comment."""
    issue = linear.add_issue("ENG-1")
    cursor = await _settled(source, clock)
    linear.add_comment("comment-1", issue, NOW + timedelta(seconds=30), f"{marker} Please look")

    page = await source.poll(cursor)

    assert [(e.agent_id, e.reason, e.event_id) for e in page.events] == [
        (ENG, WakeReason.COMMENT, _comment_key("comment-1", WakeReason.COMMENT))
    ]


@pytest.mark.parametrize("marker", FORGED_MARKERS)
async def test_a_request_marker_in_the_apps_own_comment_wakes_nobody(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock, marker: str
) -> None:
    """The app's own comments are dropped, whatever markers they carry."""
    issue = linear.add_issue("ENG-1")
    cursor = await _settled(source, clock)
    linear.add_comment(
        "comment-1", issue, NOW + timedelta(seconds=30), f"{marker} Please look", user=APP_USER
    )

    page = await source.poll(cursor)

    assert page.events == ()


async def test_own_plain_comment_wakes_nobody(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """The app's ordinary comments do not wake its own agents."""
    issue = linear.add_issue("ENG-1")
    cursor = await _settled(source, clock)
    linear.add_comment("comment-1", issue, NOW + timedelta(seconds=30), user=APP_USER)

    page = await source.poll(cursor)

    assert page.events == ()


async def test_comments_outside_any_open_scoped_issue_wake_nobody(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """Comments on closed issues, unscoped issues, or no issue at all are ignored."""
    closed = linear.add_issue("ENG-1")
    closed["state"] = {"name": "Done", "type": "completed"}
    unscoped = linear.add_issue("WEB-1")
    cursor = await _settled(source, clock)
    at = NOW + timedelta(seconds=30)
    linear.add_comment("comment-1", closed, at)
    linear.add_comment("comment-2", unscoped, at)
    linear.add_comment("comment-3", None, at)

    page = await source.poll(cursor)

    assert page.events == ()


@pytest.mark.parametrize(
    ("session_app", "parent_session_app"),
    [(APP_ID, None), (None, APP_ID)],
)
async def test_comment_in_the_apps_own_session_is_left_to_the_session_stream(
    linear: FakeLinear,
    source: LinearEventSource,
    clock: ManualClock,
    session_app: str | None,
    parent_session_app: str | None,
) -> None:
    """The mention that opens a session, and replies in its thread, wake once, not twice."""
    issue = linear.add_issue("ENG-1")
    cursor = await _settled(source, clock)
    linear.add_comment(
        "comment-1",
        issue,
        NOW + timedelta(seconds=30),
        session_app=session_app,
        parent_session_app=parent_session_app,
    )

    page = await source.poll(cursor)

    assert page.events == ()


async def test_comment_in_another_apps_session_still_wakes(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """Only the app's own sessions are covered elsewhere; other agents' threads are comments."""
    issue = linear.add_issue("ENG-1")
    cursor = await _settled(source, clock)
    linear.add_comment("comment-1", issue, NOW + timedelta(seconds=30), session_app=OTHER_APP_ID)

    page = await source.poll(cursor)

    assert [e.event_id for e in page.events] == [_comment_key("comment-1")]


async def test_api_key_mode_wakes_on_comments_and_mentions(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """With a personal API key there are no sessions, yet comments and mentions still wake."""
    me_url = "https://linear.app/acme/profiles/bot"
    me: Json = {"id": "user-bot", "displayName": "Bot", "app": False}
    linear.viewer = {**me, "url": me_url}
    issue = linear.add_issue("ENG-1")
    cursor = await _settled(source, clock)
    at = NOW + timedelta(seconds=30)
    linear.add_comment("comment-1", issue, at, "Plain")
    linear.add_comment("comment-2", issue, at + timedelta(seconds=1), f"Hey [@Bot]({me_url})")
    linear.add_comment("comment-3", issue, at + timedelta(seconds=2), "Mine", user=me)

    page = await source.poll(cursor)

    assert [(e.reason, e.event_id) for e in page.events] == [
        (WakeReason.COMMENT, _comment_key("comment-1")),
        (WakeReason.MENTION, _comment_key("comment-2", WakeReason.MENTION)),
    ]


async def test_cursor_from_before_comments_starts_the_stream_without_a_catch_up(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """A version 2 cursor is upgraded: earlier comments are skipped, later ones wake."""
    issue = linear.add_issue("ENG-1")
    settled = await _settled(source, clock)
    fields = json.loads(settled)
    del fields["comments"]
    fields["v"] = 2
    linear.add_comment("comment-1", issue, NOW + timedelta(seconds=30))
    upgraded = await source.poll(json.dumps(fields))
    clock.advance(timedelta(minutes=1))
    linear.add_comment("comment-2", issue, clock.now + timedelta(seconds=1))

    page = await source.poll(upgraded.cursor)

    assert upgraded.events == ()
    assert [e.event_id for e in page.events] == [_comment_key("comment-2")]


async def test_comment_webhook_and_poll_share_a_key(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """A comment seen twice coalesces to one wake."""
    issue = linear.add_issue("ENG-1")
    cursor = await _settled(source, clock)
    linear.add_comment("comment-1", issue, NOW + timedelta(seconds=30))
    first = (await source.poll(cursor)).events
    replayed = (await source.poll(cursor)).events

    wakes = coalesce([*first, *replayed])

    assert [len(w.events) for w in wakes] == [1]


async def test_delegation_stamped_before_one_already_read_still_summons(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """A delegation that shows up after a later-stamped one was read is not skipped."""
    cursor = await _settled(source, clock)
    linear.add_issue("ENG-2", updated_at=NOW + timedelta(seconds=40), delegate=APP_USER)
    first = await source.poll(cursor)
    linear.add_issue("ENG-1", updated_at=NOW + timedelta(seconds=30), delegate=APP_USER)

    second = await source.poll(first.cursor)
    third = await source.poll(second.cursor)

    assert [e.issue for e in first.events] == [IssueKey("ENG-2")]
    assert [e.issue for e in second.events] == [IssueKey("ENG-1")]
    assert third.events == ()


async def test_issue_stream_rereads_only_the_settle_window(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """Each poll asks for issue changes from a minute before the previous poll, no earlier."""
    cursor = await _settled(source, clock)
    linear.add_issue("ENG-2", updated_at=NOW + timedelta(seconds=40))
    first = await source.poll(cursor)
    clock.advance(timedelta(minutes=5))

    await source.poll(first.cursor)

    since = [
        datetime.fromisoformat(field_str(variables, "since"))
        for operation, variables in zip(linear.operations, linear.variables, strict=True)
        if operation == "UpdatedIssues"
    ]
    assert since == [NOW - timedelta(minutes=1), NOW]


async def test_session_stamped_before_one_already_read_still_wakes_once(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """A session that shows up after a later-stamped one was read becomes one event."""
    cursor = await _settled(source, clock)
    linear.add_session("session-2", "ENG-2", NOW + timedelta(seconds=40))
    first = await source.poll(cursor)
    linear.add_session("session-1", "ENG-1", NOW + timedelta(seconds=30))

    second = await source.poll(first.cursor)
    third = await source.poll(second.cursor)

    assert [e.event_id for e in first.events] == [
        event_key(WakeReason.DELEGATION, LINEAR_SOURCE, "session-2")
    ]
    assert [e.event_id for e in second.events] == [
        event_key(WakeReason.DELEGATION, LINEAR_SOURCE, "session-1")
    ]
    assert third.events == ()


async def test_prompt_stamped_before_one_already_read_still_wakes_once(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """A prompt that shows up after a later-stamped one was read becomes one event."""
    session = linear.add_session("session-1", "ENG-1", NOW - timedelta(hours=3))
    cursor = await _settled(source, clock)
    linear.add_prompt("activity-2", session, NOW + timedelta(seconds=40), "second")
    first = await source.poll(cursor)
    linear.add_prompt("activity-1", session, NOW + timedelta(seconds=30), "first")

    second = await source.poll(first.cursor)
    third = await source.poll(second.cursor)

    assert [e.event_id for e in first.events] == [
        event_key(WakeReason.COMMENT, LINEAR_SOURCE, "activity-2")
    ]
    assert [e.event_id for e in second.events] == [
        event_key(WakeReason.COMMENT, LINEAR_SOURCE, "activity-1")
    ]
    assert third.events == ()


async def test_comment_stamped_before_one_already_read_still_wakes_once(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """A comment that shows up after a later-stamped one was read becomes one event."""
    issue = linear.add_issue("ENG-1")
    cursor = await _settled(source, clock)
    linear.add_comment("comment-2", issue, NOW + timedelta(seconds=40))
    first = await source.poll(cursor)
    linear.add_comment("comment-1", issue, NOW + timedelta(seconds=30))

    second = await source.poll(first.cursor)
    third = await source.poll(second.cursor)

    assert [e.event_id for e in first.events] == [_comment_key("comment-2")]
    assert [e.event_id for e in second.events] == [_comment_key("comment-1")]
    assert third.events == ()


async def test_cursor_keeps_only_the_ids_inside_the_settle_window(
    linear: FakeLinear, source: LinearEventSource, clock: ManualClock
) -> None:
    """Each stream's mark drops the IDs it returned once the settle window passes them."""
    issue = linear.add_issue("ENG-1")
    session = linear.add_session("session-0", "ENG-1", NOW - timedelta(hours=3))
    cursor = await _settled(source, clock)
    for second in range(10, 60, 10):
        at = NOW + timedelta(seconds=second)
        linear.add_comment(f"comment-{second}", issue, at)
        linear.add_prompt(f"activity-{second}", session, at, "prompt")
        linear.add_session(f"session-{second}", "ENG-1", at)
    first = await source.poll(cursor)
    clock.advance(timedelta(minutes=5))

    later = await source.poll(first.cursor)

    def ids(raw: str | None, stream: str) -> list[str]:
        """Read the IDs a stream's mark keeps."""
        assert raw is not None
        return sorted(json.loads(raw)[stream]["ids"])

    streams = {"comments": "comment", "prompts": "activity", "sessions": "session"}
    assert len(first.events) == 15
    assert later.events == ()
    for stream, prefix in streams.items():
        assert ids(first.cursor, stream) == [f"{prefix}-{s}" for s in range(10, 60, 10)]
        assert ids(later.cursor, stream) == [f"{prefix}-50"]


HUB = AgentId("workspace-acme")


async def _to_hub(summons: Summons) -> Event:
    """Route every summons to the hub SME, as a cross-area @mention is."""
    return summons_event(summons, HUB)


async def test_a_mention_rerouted_to_the_hub_wakes_no_scope_sme_for_its_comment(
    linear: FakeLinear, client: LinearClient, routing: Routing, clock: ManualClock
) -> None:
    """The comment a hub-routed @mention session started is not also a scope SME's comment."""
    source = LinearEventSource(client, routing, summons=_to_hub, clock=clock)
    issue = linear.add_issue("ENG-1", labels=["ops"])
    cursor = await _settled(source, clock)
    at = NOW + timedelta(seconds=30)
    linear.add_comment("comment-1", issue, at, "@Omnissiah who owns this?")
    linear.add_session("session-1", "ENG-1", at, labels=("ops",), comment_id="comment-1")

    page = await source.poll(cursor)
    clock.advance(timedelta(minutes=1))
    linear.add_comment("comment-2", issue, clock.now, "Plain follow-up")
    later = await source.poll(page.cursor)

    assert [(e.agent_id, e.reason, e.event_id) for e in page.events] == [
        (HUB, WakeReason.MENTION, _comment_key("comment-1", WakeReason.MENTION))
    ]
    assert sorted((e.agent_id, e.reason, e.event_id) for e in later.events) == [
        (ENG, WakeReason.COMMENT, _comment_key("comment-2")),
        (OPS, WakeReason.COMMENT, _comment_key("comment-2")),
    ]


async def test_a_hub_routed_mention_comment_read_on_a_later_poll_wakes_no_scope_sme(
    linear: FakeLinear, client: LinearClient, routing: Routing, clock: ManualClock
) -> None:
    """A comment shown after its hub-routed session was read still wakes no scope SME."""
    source = LinearEventSource(client, routing, summons=_to_hub, clock=clock)
    issue = linear.add_issue("ENG-1")
    cursor = await _settled(source, clock)
    at = NOW + timedelta(seconds=30)
    linear.add_session("session-1", "ENG-1", at, comment_id="comment-1")
    first = await source.poll(cursor)
    linear.add_comment("comment-1", issue, at, "@Omnissiah who owns this?")
    clock.advance(timedelta(seconds=30))

    second = await source.poll(first.cursor)

    assert [(e.agent_id, e.reason) for e in first.events] == [(HUB, WakeReason.MENTION)]
    assert second.events == ()


async def test_prompts_in_a_hub_routed_mention_session_wake_only_the_hub(
    linear: FakeLinear, client: LinearClient, routing: Routing, clock: ManualClock
) -> None:
    """A prompt keyed by its own activity in the hub's session wakes no scope SME."""
    source = LinearEventSource(client, routing, summons=_to_hub, clock=clock)
    issue = linear.add_issue("ENG-1", labels=["ops"])
    cursor = await _settled(source, clock)
    at = NOW + timedelta(seconds=30)
    linear.add_comment("comment-1", issue, at, "@Omnissiah who owns this?")
    session = linear.add_session("session-1", "ENG-1", at, labels=("ops",), comment_id="comment-1")
    linear.add_prompt("activity-1", session, at, "who owns this?")

    page = await source.poll(cursor)
    clock.advance(timedelta(minutes=1))
    linear.add_prompt("activity-2", session, clock.now, "and when?")
    later = await source.poll(page.cursor)

    assert sorted((e.agent_id, e.reason, e.event_id) for e in page.events) == sorted(
        [
            (HUB, WakeReason.MENTION, _comment_key("comment-1", WakeReason.MENTION)),
            (HUB, WakeReason.COMMENT, event_key(WakeReason.COMMENT, LINEAR_SOURCE, "activity-1")),
        ]
    )
    assert [(e.agent_id, e.reason, e.event_id) for e in later.events] == [
        (HUB, WakeReason.COMMENT, event_key(WakeReason.COMMENT, LINEAR_SOURCE, "activity-2"))
    ]
    assert {e.agent_session_id for e in (*page.events, *later.events)} == {"session-1"}


async def test_a_mention_kept_in_scope_leaves_plain_comments_to_the_scope(
    linear: FakeLinear, summoning: LinearEventSource, clock: ManualClock
) -> None:
    """A summons its scope SME answers changes nothing for the scope's comment wakes."""
    issue = linear.add_issue("ENG-1", labels=["ops"])
    cursor = await _settled(summoning, clock)
    at = NOW + timedelta(seconds=30)
    linear.add_comment("comment-1", issue, at, "@Omnissiah have a look")
    linear.add_session("session-1", "ENG-1", at, labels=("ops",), comment_id="comment-1")

    page = await summoning.poll(cursor)

    assert sorted((e.agent_id, e.reason) for e in page.events) == [
        (ENG, WakeReason.COMMENT),
        (ENG, WakeReason.MENTION),
        (OPS, WakeReason.COMMENT),
    ]


async def _omni() -> frozenset[str]:
    """Answer an installation whose one mention alias is `omni`.

    Returns:
        The aliases.
    """
    return frozenset({"omni"})


@pytest.fixture
def aliased(
    client: LinearClient, clock: ManualClock, routing: Routing, router: Router
) -> LinearEventSource:
    """Make a source that summons through the router and reads the alias `omni`."""
    return LinearEventSource(client, routing, summons=router, aliases=_omni, clock=clock)


@pytest.mark.parametrize("body", [f"Ask [@Omnissiah]({APP_URL})", "Ask @omni to look"])
async def test_the_alias_in_a_comment_summons_the_sme_the_handle_does(
    linear: FakeLinear, aliased: LinearEventSource, router: Router, clock: ManualClock, body: str
) -> None:
    """Linear cannot alias an app user, so the alias text summons as the profile link does."""
    source = aliased
    issue = linear.add_issue("ENG-1")
    cursor = await _settled(source, clock)
    linear.add_comment("comment-1", issue, NOW + timedelta(seconds=30), body)

    page = await source.poll(cursor)

    assert [(e.agent_id, e.reason, e.event_id) for e in page.events] == [
        (ENG, WakeReason.MENTION, _comment_key("comment-1", WakeReason.MENTION))
    ]
    assert [s.kind for s in router.routed] == [SummonsKind.MENTION]


@pytest.mark.parametrize("body", ["@omnibus later", "mail omni@example.com", "`@omni`"])
async def test_text_that_only_resembles_the_alias_is_a_plain_comment(
    linear: FakeLinear, client: LinearClient, routing: Routing, clock: ManualClock, body: str
) -> None:
    """A longer handle, an email address or code is not the alias."""
    source = LinearEventSource(client, routing, aliases=_omni, clock=clock)
    issue = linear.add_issue("ENG-1")
    cursor = await _settled(source, clock)
    linear.add_comment("comment-1", issue, NOW + timedelta(seconds=30), body)

    page = await source.poll(cursor)

    assert [e.reason for e in page.events] == [WakeReason.COMMENT]
