"""A turn's progress and audit trail on Standupless, through the real tracker over a mocked API.

Session progress and the audit mirror drive `StanduplessTracker` exactly as a turn does.
With agent sessions, every step lands in the issue's session and no audit comment is
written; on a deployment without the session routes, the mirror falls back to its comment.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import TYPE_CHECKING

import httpx
import pytest
import respx

from omnissiah.adapters.standupless import StanduplessConfig, StanduplessTracker
from omnissiah.core.models import (
    Actor,
    AgentId,
    AuditEvent,
    AuditOutcome,
    Event,
    IssueKey,
    Secret,
    TrackerCapability,
    Wake,
    WakeReason,
)
from omnissiah.core.progress import SessionProgress
from omnissiah.observability import TrackerAuditMirror
from tests.adapters.test_standupless_tracker import FixedCredentials, issue_json
from tests.fakes import EPOCH, InMemoryAuditSink

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

pytestmark = [pytest.mark.anyio, pytest.mark.component]

API = "https://api.example.test"
WS = "ws1"
BASE = f"/api/workspaces/{WS}"
TOKEN = "sk-standupless-agent"  # noqa: S105
SME = AgentId("project-OMNI")
ISSUE = IssueKey("OMNI-1")
WAKE = Wake(
    SME,
    (
        Event(
            event_id="comment:abc",
            agent_id=SME,
            reason=WakeReason.COMMENT,
            occurred_at=EPOCH,
            actor=Actor("u-ada", "ada"),
            issue=ISSUE,
        ),
    ),
)
ACTION = AuditEvent(
    agent_id=SME,
    tool="set_issue_status",
    outcome=AuditOutcome.DONE,
    at=EPOCH + timedelta(minutes=1),
    target=ISSUE,
    detail="",
    writes=True,
    shadow=False,
    issue=ISSUE,
)

type Json = dict[str, object]


def session_json() -> Json:
    """Build a new agent session on OMNI-1 as Standupless returns it.

    Returns:
        The session body.
    """
    return {
        "id": "ses-1",
        "workspace_id": WS,
        "issue_id": "id-OMNI-1",
        "agent_id": "u-omni",
        "creator_id": "u-omni",
        "state": "pending",
        "plan": [],
        "external_urls": [],
        "created_at": "2026-12-10T10:00:00+00:00",
        "updated_at": "2026-12-10T10:00:00+00:00",
    }


@pytest.fixture
def api() -> Iterator[respx.MockRouter]:
    """Mock the Standupless API with OMNI-1 and an agent key's user."""
    with respx.mock(base_url=API, assert_all_called=False) as router:
        router.get("/api/users/me").respond(
            json={"id": "u-omni", "display_name": "Omnissiah", "kind": "app"}
        )
        router.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
        router.get(f"{BASE}/issues/id-OMNI-1/comments", name="list_comments").respond(
            json={"comments": [], "next_cursor": None}
        )
        router.post(f"{BASE}/issues/id-OMNI-1/comments", name="comment").respond(
            201,
            json={
                "comment_id": "c1",
                "author": {"user_id": "u-omni"},
                "body": "audit",
                "created_at": "2026-12-10T10:00:00+00:00",
            },
        )
        router.patch(url__regex=rf"{BASE}/issues/id-OMNI-1/comments/.*", name="edit")
        router.post(f"{BASE}/agent-sessions/ses-1/activities", name="activities").respond(
            201, json={"id": "act"}
        )
        yield router


@pytest.fixture
async def tracker() -> AsyncIterator[StanduplessTracker]:
    """A tracker for the mocked workspace, holding an agent key."""
    config = StanduplessConfig(workspace_id=WS, api_url=API)
    async with StanduplessTracker(config, FixedCredentials(Secret(TOKEN))) as subject:
        yield subject


async def _run_turn(tracker: StanduplessTracker) -> InMemoryAuditSink:
    """Run one turn's session and audit steps: open, acknowledge, act, then fail.

    Args:
        tracker: The tracker the turn reports to.

    Returns:
        The local audit sink the mirror wraps.
    """
    progress = SessionProgress(tracker)
    inner = InMemoryAuditSink()
    mirror = TrackerAuditMirror(inner, tracker, live=progress.live)
    session = await progress.open(WAKE)
    if session is not None:
        await progress.acknowledge(session)
    async with mirror.turn(WAKE):
        await mirror.record(ACTION)
    if session is not None:
        await progress.close(SME, session, None)
    return inner


async def test_a_turn_reports_into_the_session_and_writes_no_audit_comment(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Acknowledgement, action and closing error are activities; comments carry nothing."""
    api.post(f"{BASE}/issues/id-OMNI-1/agent-sessions").respond(201, json=session_json())
    kinds: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        """Keep the type of each recorded activity."""
        kinds.append(json.loads(request.read())["content"]["type"])
        return httpx.Response(201, json={"id": "act"})

    api.post(f"{BASE}/agent-sessions/ses-1/activities", name="activities").mock(side_effect=record)

    inner = await _run_turn(tracker)

    assert kinds == ["thought", "action", "error"]
    assert not api.routes["comment"].called
    assert not api.routes["edit"].called
    assert [(event.tool, event.cause) for event in inner.events] == [
        ("set_issue_status", ("comment:abc",))
    ]


async def test_without_session_routes_the_audit_falls_back_to_a_comment(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A deployment without STUP-903 withdraws the capability and keeps the audit comment."""
    api.post(f"{BASE}/issues/id-OMNI-1/agent-sessions").respond(404, json={"detail": "Not Found"})

    inner = await _run_turn(tracker)

    assert TrackerCapability.AGENT_SESSIONS not in tracker.capabilities
    assert not api.routes["activities"].called
    assert api.routes["comment"].call_count == 1
    assert (
        "`set_issue_status`" in json.loads(api.routes["comment"].calls.last.request.read())["body"]
    )
    assert [event.tool for event in inner.events] == ["set_issue_status"]
