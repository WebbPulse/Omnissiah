"""A replay contract for pagination, rate-limit backoff and idempotent writes.

The same scenarios drive the Standupless and Linear trackers through an
`httpx.MockTransport` that serves responses in each API's recorded shape. Nothing
reaches the network, and a rate-limit wait is recorded on an injected sleep and measured
on an injected clock, so no scenario waits on the wall clock.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import timedelta
from email.utils import format_datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, Protocol

import httpx
import pytest

from omnissiah.adapters.linear import LinearClient, LinearTracker
from omnissiah.adapters.linear.parse import as_object, field_str
from omnissiah.adapters.polling import PollTiming
from omnissiah.adapters.standupless import StanduplessConfig, StanduplessTracker
from omnissiah.core.models import IssueKey, Scope, Secret
from tests.adapters.test_linear_tracker import FakeLinear
from tests.adapters.test_standupless_tracker import FixedCredentials, issue_json, statuses_json
from tests.fakes import EPOCH, ManualClock

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    from omnissiah.core.interfaces import Tracker

pytestmark = [pytest.mark.anyio, pytest.mark.component]

API: Final = "https://api.example.test"
WS: Final = "ws1"
BASE: Final = f"/api/workspaces/{WS}"
TEAM: Final = "OMNI"
PAGE_SIZE: Final = 2
ISSUE_COUNT: Final = 5
PROJECT_COUNT: Final = 5
PAGES: Final = 3
WAIT_SECONDS: Final = 12.0
LINEAR_NOW: Final = 1_800_000_000.0
LINEAR_WRITES: Final = frozenset({"AttachmentLinkUrl"})
LINK: Final = "https://github.com/acme/repo/pull/1"

type Json = dict[str, object]


class ReplayHarness(Protocol):
    """One tracker wired to a replay server, with the controls the contract needs."""

    @property
    def tracker(self) -> Tracker:
        """The tracker under test."""
        ...

    @property
    def sleeps(self) -> list[float]:
        """The waits the tracker asked its injected sleep for, in seconds."""
        ...

    def seed_issues(self, count: int) -> list[str]:
        """Store open issues in the team.

        Args:
            count: How many issues to store.

        Returns:
            Their keys, in order.
        """
        ...

    def seed_projects(self, count: int) -> list[str]:
        """Store open projects.

        Args:
            count: How many projects to store.

        Returns:
            Their identifiers, in order.
        """
        ...

    def page_requests(self, listing: str) -> int:
        """Count the page requests sent for a listing.

        Args:
            listing: `issues` or `projects`.

        Returns:
            How many pages of it were requested.
        """
        ...

    def rate_limit_next_request(self, wait: float) -> None:
        """Answer the next request with a 429 whose reset header is `wait` seconds away.

        Args:
            wait: The seconds until the reset the header names, on the injected clock.
        """
        ...

    def rate_limit_next_write(self, wait: float) -> None:
        """Answer the next write with a 429 whose reset header is `wait` seconds away.

        Args:
            wait: The seconds until the reset the header names, on the injected clock.
        """
        ...

    def write_attempts(self) -> int:
        """Count the link writes the server received, throttled ones included.

        Returns:
            How many link writes arrived.
        """
        ...

    def links(self, key: str) -> list[str]:
        """List the URLs attached to an issue.

        Args:
            key: The issue's key.

        Returns:
            The attached URLs.
        """
        ...


def _paged(items: list[Json], cursor: str | None) -> tuple[list[Json], str | None]:
    """Slice one page of items after an index cursor.

    Args:
        items: Every item.
        cursor: The index to start at, or None for the first page.

    Returns:
        The page's items, and the next page's cursor or None after the last page.
    """
    start = int(cursor) if cursor else 0
    end = start + PAGE_SIZE
    return items[start:end], (str(end) if end < len(items) else None)


@dataclass
class FakeStandupless:
    """A Standupless workspace that answers the tracker's requests in the API's shape.

    Attributes:
        clock: The clock a rate-limit reset is measured on.
        issues: The workspace's issues.
        projects: The workspace's projects.
        attachments: Each issue's attached URLs, by issue id.
        requests: Each request's method and path, in arrival order.
        queued: Responses served before anything else, in order.
        throttled_writes: Responses served to the next writes, in order.
    """

    clock: ManualClock
    issues: list[Json] = field(default_factory=list[Json])
    projects: list[Json] = field(default_factory=list[Json])
    attachments: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    requests: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    queued: list[httpx.Response] = field(default_factory=list[httpx.Response])
    throttled_writes: list[httpx.Response] = field(default_factory=list[httpx.Response])

    def rate_limited(self, wait: float) -> httpx.Response:
        """Build a 429 whose `Retry-After` names a time `wait` seconds from now.

        Args:
            wait: The seconds until the named time.

        Returns:
            The response.
        """
        moment = self.clock() + timedelta(seconds=wait)
        return httpx.Response(
            HTTPStatus.TOO_MANY_REQUESTS,
            headers={"Retry-After": format_datetime(moment, usegmt=True)},
            json={"error_code": "RATE_LIMITED"},
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one request.

        Args:
            request: The request the tracker sent.

        Returns:
            The response.
        """
        path = request.url.path
        self.requests.append((request.method, path))
        if self.queued:
            return self.queued.pop(0)
        if request.method == "POST":
            if self.throttled_writes:
                return self.throttled_writes.pop(0)
            return self._post(path, as_object(json.loads(request.content), "body"))
        return self._get(path, request.url.params)

    def _get(self, path: str, params: httpx.QueryParams) -> httpx.Response:
        """Answer a GET.

        Args:
            path: The request's path.
            params: The request's query parameters.

        Returns:
            The response.
        """
        urls = self.attachments.get(params.get("issue_id", ""), [])
        listings: dict[str, tuple[str, list[Json]]] = {
            f"{BASE}/issues": ("issues", self.issues),
            f"{BASE}/projects": ("projects", self.projects),
            f"{BASE}/attachments": ("attachments", [{"url": url} for url in urls]),
        }
        if path in listings:
            name, items = listings[path]
            page, after = _paged(items, params.get("cursor"))
            return httpx.Response(200, json={name: page, "next_cursor": after})
        key = path.removeprefix(f"{BASE}/issues/by-key/")
        found = [issue for issue in self.issues if issue["key"] == key]
        static: dict[str, Json] = {
            BASE: {"id": WS, "slug": "acme", "name": "Acme"},
            f"{BASE}/teams": {"teams": [{"id": "team-omni", "key_prefix": TEAM}]},
            f"{BASE}/teams/team-omni/statuses": statuses_json(),
            f"{BASE}/teams/team-omni/labels": {"labels": []},
            f"{BASE}/members": {"members": []},
        }
        body = found[0] if found else static.get(path)
        if body is None:
            return httpx.Response(404, json={"error_code": "NOT_FOUND"})
        return httpx.Response(200, json=body)

    def _post(self, path: str, body: Mapping[str, object]) -> httpx.Response:
        """Answer a POST.

        Args:
            path: The request's path.
            body: The request's JSON body.

        Returns:
            The response.
        """
        if path == f"{BASE}/attachments/url":
            issue_id = field_str(body, "issue_id")
            self.attachments.setdefault(issue_id, []).append(field_str(body, "url"))
            return httpx.Response(201, json={"attachment_id": f"a{len(self.attachments)}"})
        return httpx.Response(404, json={"error_code": "NOT_FOUND"})


@dataclass
class ReplayLinear(FakeLinear):
    """The adapter tests' fake Linear workspace, able to throttle the next write.

    Attributes:
        throttled_writes: Responses served to the next writes, in order.
        writes: The write operations received, throttled ones included.
    """

    throttled_writes: list[httpx.Response] = field(default_factory=list[httpx.Response])
    writes: list[str] = field(default_factory=list[str])

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one GraphQL request, throttling a write while any are queued.

        Args:
            request: The request the client sent.

        Returns:
            The response.
        """
        operation = field_str(as_object(json.loads(request.content), "payload"), "operationName")
        if operation in LINEAR_WRITES:
            self.writes.append(operation)
            if self.throttled_writes:
                self.requests.append(request)
                return self.throttled_writes.pop(0)
        return super().handle(request)


def _linear_rate_limited(wait: float) -> httpx.Response:
    """Build a 429 whose reset header names a time `wait` seconds after `LINEAR_NOW`.

    Args:
        wait: The seconds until the reset.

    Returns:
        The response.
    """
    reset_ms = int((LINEAR_NOW + wait) * 1000)
    return httpx.Response(
        HTTPStatus.TOO_MANY_REQUESTS, headers={"X-RateLimit-Requests-Reset": str(reset_ms)}
    )


@dataclass
class StanduplessHarness:
    """The Standupless tracker wired to a `FakeStandupless` through a mock transport.

    Attributes:
        tracker: The tracker under test.
        server: The replay server.
        sleeps: The waits the tracker asked for, in seconds.
    """

    tracker: StanduplessTracker
    server: FakeStandupless
    sleeps: list[float]

    def seed_issues(self, count: int) -> list[str]:
        """Store open issues in the team.

        Args:
            count: How many issues to store.

        Returns:
            Their keys, in order.
        """
        keys = [f"{TEAM}-{number}" for number in range(1, count + 1)]
        self.server.issues.extend(issue_json(key) for key in keys)
        return keys

    def seed_projects(self, count: int) -> list[str]:
        """Store open projects.

        Args:
            count: How many projects to store.

        Returns:
            Their identifiers, in order.
        """
        ids = [f"pr-{number}" for number in range(1, count + 1)]
        self.server.projects.extend(
            {"project_id": project_id, "name": project_id, "status": "started"}
            for project_id in ids
        )
        return ids

    def page_requests(self, listing: str) -> int:
        """Count the page requests sent for a listing.

        Args:
            listing: `issues` or `projects`.

        Returns:
            How many pages of it were requested.
        """
        return self.server.requests.count(("GET", f"{BASE}/{listing}"))

    def rate_limit_next_request(self, wait: float) -> None:
        """Answer the next request with a 429 whose reset is `wait` seconds away.

        Args:
            wait: The seconds until the reset, on the injected clock.
        """
        self.server.queued.append(self.server.rate_limited(wait))

    def rate_limit_next_write(self, wait: float) -> None:
        """Answer the next write with a 429 whose reset is `wait` seconds away.

        Args:
            wait: The seconds until the reset, on the injected clock.
        """
        self.server.throttled_writes.append(self.server.rate_limited(wait))

    def write_attempts(self) -> int:
        """Count the link writes the server received, throttled ones included.

        Returns:
            How many link writes arrived.
        """
        return self.server.requests.count(("POST", f"{BASE}/attachments/url"))

    def links(self, key: str) -> list[str]:
        """List the URLs attached to an issue.

        Args:
            key: The issue's key.

        Returns:
            The attached URLs.
        """
        return self.server.attachments.get(f"id-{key}", [])


@dataclass
class LinearHarness:
    """The Linear tracker wired to a `ReplayLinear` through a mock transport.

    Attributes:
        tracker: The tracker under test.
        server: The replay server.
        sleeps: The waits the client asked for, in seconds.
    """

    tracker: LinearTracker
    server: ReplayLinear
    sleeps: list[float]

    def seed_issues(self, count: int) -> list[str]:
        """Store open issues in the team.

        Args:
            count: How many issues to store.

        Returns:
            Their keys, in order.
        """
        keys = [f"{TEAM}-{number}" for number in range(1, count + 1)]
        for key in keys:
            self.server.add_issue(key)
        return keys

    def seed_projects(self, count: int) -> list[str]:
        """Store open projects.

        Args:
            count: How many projects to store.

        Returns:
            Their identifiers, in order.
        """
        ids = [f"p{number}" for number in range(1, count + 1)]
        self.server.projects.extend(
            {
                "id": project_id,
                "name": project_id,
                "archivedAt": None,
                "status": {"type": "started"},
            }
            for project_id in ids
        )
        return ids

    def page_requests(self, listing: str) -> int:
        """Count the page requests sent for a listing.

        Args:
            listing: `issues` or `projects`.

        Returns:
            How many pages of it were requested.
        """
        return self.server.operations.count(listing.capitalize())

    def rate_limit_next_request(self, wait: float) -> None:
        """Answer the next request with a 429 whose reset is `wait` seconds away.

        Args:
            wait: The seconds until the reset, on the injected clock.
        """
        self.server.queued.append(_linear_rate_limited(wait))

    def rate_limit_next_write(self, wait: float) -> None:
        """Answer the next write with a 429 whose reset is `wait` seconds away.

        Args:
            wait: The seconds until the reset, on the injected clock.
        """
        self.server.throttled_writes.append(_linear_rate_limited(wait))

    def write_attempts(self) -> int:
        """Count the link writes the server received, throttled ones included.

        Returns:
            How many link writes arrived.
        """
        return len(self.server.writes)

    def links(self, key: str) -> list[str]:
        """List the URLs attached to an issue.

        Args:
            key: The issue's key.

        Returns:
            The attached URLs.
        """
        return self.server.attachments.get(key, [])


@pytest.fixture(params=["standupless", "linear"])
async def harness(request: pytest.FixtureRequest) -> AsyncIterator[ReplayHarness]:
    """Each tracker, wired to its replay server with a recording sleep and fixed clock."""
    sleeps: list[float] = []

    async def record(seconds: float) -> None:
        """Record a wait instead of sleeping."""
        sleeps.append(seconds)

    if request.param == "standupless":
        clock = ManualClock(EPOCH)
        server = FakeStandupless(clock)
        tracker = StanduplessTracker(
            StanduplessConfig(workspace_id=WS, api_url=API),
            FixedCredentials(Secret("sk-replay")),
            transport=httpx.MockTransport(server.handle),
            timing=PollTiming(clock=clock, sleep=record),
        )
        async with tracker:
            yield StanduplessHarness(tracker, server, sleeps)
        return
    linear = ReplayLinear()
    client = LinearClient(
        Secret("lin_replay"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(linear.handle)),
        sleep=record,
        clock=lambda: LINEAR_NOW,
    )
    yield LinearHarness(LinearTracker(client), linear, sleeps)
    await client.aclose()


async def test_list_scope_reads_every_page(harness: ReplayHarness) -> None:
    """A scope spanning several pages lists every issue once, in order."""
    keys = harness.seed_issues(ISSUE_COUNT)

    issues = await harness.tracker.list_scope(Scope(team_keys=frozenset({TEAM})))

    assert [issue.key for issue in issues] == keys
    assert harness.page_requests("issues") == PAGES
    assert harness.sleeps == []


async def test_list_projects_reads_every_page(harness: ReplayHarness) -> None:
    """Projects spanning several pages are listed once each, in order."""
    ids = harness.seed_projects(PROJECT_COUNT)

    projects = await harness.tracker.list_projects()

    assert [project.project_id for project in projects] == ids
    assert harness.page_requests("projects") == PAGES


async def test_a_rate_limit_waits_for_the_reset_then_succeeds(harness: ReplayHarness) -> None:
    """A 429 waits until its reset header's time on the injected clock, then retries."""
    ids = harness.seed_projects(PROJECT_COUNT)
    harness.rate_limit_next_request(WAIT_SECONDS)

    projects = await harness.tracker.list_projects()

    assert [project.project_id for project in projects] == ids
    assert harness.sleeps == [WAIT_SECONDS]


async def test_a_retried_link_write_is_not_duplicated(harness: ReplayHarness) -> None:
    """A throttled write is resent once, and attaching the same link again adds nothing."""
    harness.seed_issues(1)
    key = IssueKey(f"{TEAM}-1")
    harness.rate_limit_next_write(WAIT_SECONDS)

    await harness.tracker.attach_link(key, LINK, "PR #1")
    await harness.tracker.attach_link(key, LINK, "PR #1")

    assert harness.links(key) == [LINK]
    assert harness.write_attempts() == 2
    assert harness.sleeps == [WAIT_SECONDS]
