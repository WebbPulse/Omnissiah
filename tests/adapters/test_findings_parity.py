"""Parity tests: exploratory QA findings file the same ticket through Standupless and Linear."""

from __future__ import annotations

import json
import struct
import zlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import httpx
import pytest
import respx

from omnissiah.adapters.linear import LINEAR_API_URL, LinearClient, LinearTracker
from omnissiah.adapters.standupless import StanduplessConfig, StanduplessTracker
from omnissiah.core import IssueKey, Secret, StatusCategory
from omnissiah.core.findings import (
    QA_LABEL,
    FilingAction,
    Finding,
    FindingFiler,
    PngScreenshotRedactor,
    Screenshot,
    Severity,
)
from tests.adapters.test_linear_tracker import STORE_URL, FakeLinear
from tests.adapters.test_standupless_tracker import (
    API,
    BASE,
    TOKEN,
    WEB,
    WS,
    FixedCredentials,
    issue_json,
    statuses_json,
)

if TYPE_CHECKING:
    from omnissiah.core.findings import FilingOutcome
    from omnissiah.core.interfaces import Tracker
    from omnissiah.core.models import Issue

pytestmark = [pytest.mark.anyio, pytest.mark.component]

Json = dict[str, object]
ROOT = f"{API}{BASE}"
STANDUPLESS_STORE = "https://store.example.test/bucket"


def png() -> bytes:
    """Build a minimal valid 1x1 PNG."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        """Build one PNG chunk."""
        crc = struct.pack(">I", zlib.crc32(kind + body))
        return struct.pack(">I", len(body)) + kind + body + crc

    header = chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    pixels = chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
    return b"\x89PNG\r\n\x1a\n" + header + pixels + chunk(b"IEND", b"")


FINDING = Finding(
    title="Saving an issue crashes the page",
    route="/issues/ENG-12",
    error_class="TypeError",
    message="Cannot read properties of undefined",
    severity=Severity.HIGH,
    steps=("Open an issue", "Press Save"),
    expected="The issue saves.",
    actual="The page goes blank.",
    screenshots=(Screenshot(png()),),
)


@dataclass
class FakeStandupless:
    """An in-memory Standupless workspace that stores issues created through the API."""

    issues: list[Json] = field(default_factory=list[Json])
    comments: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    stored: list[bytes] = field(default_factory=list[bytes])
    committed: list[Json] = field(default_factory=list[Json])

    def create(self, request: httpx.Request) -> httpx.Response:
        """Store a created issue and echo it back."""
        payload = json.loads(request.content)
        issue = issue_json(
            f"ENG-{len(self.issues) + 1}",
            title=payload["title"],
            body=payload["body"],
            label_ids=payload["label_ids"],
            in_triage=payload["triage"],
        )
        self.issues.append(issue)
        return httpx.Response(201, json=issue)

    def listing(self, _: httpx.Request) -> httpx.Response:
        """List every stored issue on one page."""
        return httpx.Response(200, json={"issues": self.issues})

    def by_key(self, request: httpx.Request) -> httpx.Response:
        """Answer a lookup by issue key."""
        key = request.url.path.rpartition("/")[2]
        issue = next((issue for issue in self.issues if issue["key"] == key), None)
        return httpx.Response(404) if issue is None else httpx.Response(200, json=issue)

    def comment(self, request: httpx.Request) -> httpx.Response:
        """Store a comment."""
        issue_id = request.url.path.split("/")[-2]
        body = json.loads(request.content)["body"]
        self.comments.setdefault(issue_id, []).append(body)
        return httpx.Response(
            201,
            json={
                "comment_id": f"c{len(self.comments[issue_id])}",
                "author": {"user_id": "u-ada", "display_name": "ada"},
                "body": body,
                "created_at": "2026-12-08T10:00:00+00:00",
            },
        )

    def store(self, request: httpx.Request) -> httpx.Response:
        """Accept bytes at the presigned URL."""
        self.stored.append(request.content)
        return httpx.Response(200)

    def commit(self, request: httpx.Request) -> httpx.Response:
        """Commit an upload."""
        self.committed.append(json.loads(request.content))
        return httpx.Response(201, json={"attachment_id": f"att-{len(self.committed)}"})


def serve_standupless(router: respx.MockRouter, fake: FakeStandupless) -> None:
    """Route the Standupless endpoints the filer touches to the fake."""
    router.get(ROOT).respond(json={"id": WS, "slug": "acme", "name": "Acme"})
    router.get(f"{ROOT}/teams").respond(json={"teams": [{"id": "team-omni", "key_prefix": "ENG"}]})
    router.get(f"{ROOT}/teams/team-omni/statuses").respond(json=statuses_json())
    router.get(f"{ROOT}/teams/team-omni/labels").respond(json={"labels": []})
    router.post(f"{ROOT}/teams/team-omni/labels").respond(
        201, json={"id": "lb-qa", "name": QA_LABEL, "color": "#8b5cf6"}
    )
    router.get(f"{ROOT}/members").respond(json={"members": []})
    router.get(f"{ROOT}/issues").mock(side_effect=fake.listing)
    router.post(f"{ROOT}/issues").mock(side_effect=fake.create)
    router.get(url__regex=rf"{ROOT}/issues/by-key/.+").mock(side_effect=fake.by_key)
    router.post(url__regex=rf"{ROOT}/issues/[^/]+/comments").mock(side_effect=fake.comment)
    router.post(f"{ROOT}/attachments/uploads").respond(
        201,
        json={"upload_id": "up", "ticket": "t", "url": STANDUPLESS_STORE, "headers": {}},
    )
    router.put(STANDUPLESS_STORE).mock(side_effect=fake.store)
    router.post(f"{ROOT}/attachments").mock(side_effect=fake.commit)


async def file_twice(tracker: Tracker) -> tuple[FilingOutcome, FilingOutcome, Issue]:
    """File the finding in two runs and read back the ticket."""
    filer = FindingFiler(tracker, "ENG", redactor=PngScreenshotRedactor())
    (first,) = await filer.file([FINDING, FINDING])
    (second,) = await filer.file([FINDING])
    return first, second, await tracker.get_issue(first.issue)


async def test_both_adapters_file_the_same_ticket_then_comment() -> None:
    """Title, body, label, triage and screenshot match across trackers; a repeat comments."""
    standupless = FakeStandupless()
    linear = FakeLinear()
    linear.add_team("ENG")
    with respx.mock(assert_all_called=False) as router:
        serve_standupless(router, standupless)
        router.post(LINEAR_API_URL).mock(side_effect=linear.handle)
        router.put(url__startswith=STORE_URL).mock(side_effect=linear.store)
        config = StanduplessConfig(workspace_id=WS, api_url=API, web_url=WEB)
        async with StanduplessTracker(config, FixedCredentials(Secret(TOKEN))) as tracker:
            on_standupless = await file_twice(tracker)
        lin = LinearTracker(LinearClient(Secret("lin_parity_token"), http=httpx.AsyncClient()))
        on_linear = await file_twice(lin)

    shapes = [
        (issue.title, issue.body, issue.labels, issue.status.category)
        for _, _, issue in (on_standupless, on_linear)
    ]
    assert shapes[0] == shapes[1]
    assert shapes[0][2] == (QA_LABEL,)
    assert shapes[0][3] is StatusCategory.TRIAGE
    for first, second, _ in (on_standupless, on_linear):
        assert first.action is FilingAction.FILED
        assert first.occurrences == 2
        assert first.screenshots_attached == 1
        assert second.action is FilingAction.COMMENTED
        assert second.issue == first.issue == IssueKey("ENG-1")
    assert standupless.stored == [png()]
    assert [request.content for request in linear.stored] == [png()]
    assert len(standupless.comments["id-ENG-1"]) == 1
