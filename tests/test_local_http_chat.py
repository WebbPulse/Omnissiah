"""Tests for the local UI's chat routes, driven in-process through the ASGI test client."""

import asyncio
import json
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

import pytest
from fastapi.testclient import TestClient

from omnissiah.core.registry import SmeStatus
from omnissiah.local.http import create_app, new_token
from tests.test_local_chat import STREAMED, STREAMED_TYPES, fast_chat, install, serve

pytestmark = pytest.mark.component

PORT: Final = 8767
TOKEN: Final = new_token()
ORIGIN: Final = f"http://127.0.0.1:{PORT}"
PROBLEM_JSON: Final = "application/problem+json"
WAIT_SECONDS: Final = 10.0


@contextmanager
def _client(tmp_path: Path, status: SmeStatus = SmeStatus.DORMANT) -> Generator[TestClient]:
    """Open a signed-in test client over a fresh install whose chat polls quickly.

    Args:
        tmp_path: The directory to install into.
        status: The root SME's status.

    Yields:
        The client, holding a session cookie.
    """
    service = asyncio.run(install(tmp_path, status=status))
    app = create_app(
        service,
        token=TOKEN,
        port=PORT,
        bundle=tmp_path / "no-bundle",
        chat=fast_chat(service),
    )
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.get("/session", params={"token": TOKEN}, follow_redirects=False)
        assert response.status_code == 303
        yield client


def _events(body: str) -> list[dict[str, str]]:
    """Parse a Server-Sent Events body into its events' fields.

    Args:
        body: The response body.

    Returns:
        Each event's fields, comments dropped.
    """
    events: list[dict[str, str]] = []
    for block in body.strip().split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            name, _, value = line.partition(":")
            if name:
                fields[name] = value.removeprefix(" ")
        if fields:
            events.append(fields)
    return events


def test_threads_are_created_listed_and_renamed(tmp_path: Path) -> None:
    """Threads are created with or without a title, listed and renamed."""
    with _client(tmp_path) as client:
        untitled = client.post("/api/chat/threads")
        assert untitled.status_code == 201
        assert untitled.json()["title"] == "New chat"
        titled = client.post("/api/chat/threads", json={"title": "Plan"})
        assert titled.json()["title"] == "Plan"
        listed = client.get("/api/chat/threads").json()["threads"]
        assert {thread["id"] for thread in listed} == {untitled.json()["id"], titled.json()["id"]}
        thread_id = titled.json()["id"]
        renamed = client.patch(f"/api/chat/threads/{thread_id}", json={"title": "Roadmap"})
        assert renamed.status_code == 200
        assert renamed.json()["title"] == "Roadmap"
        assert client.get(f"/api/chat/threads/{thread_id}/messages").json() == {
            "messages": [],
            "queued": [],
        }
        stopped = client.post(f"/api/chat/threads/{thread_id}/stop")
        assert stopped.status_code == 202
        assert stopped.json() == {"turn_id": None}


def test_an_unknown_thread_is_a_problem(tmp_path: Path) -> None:
    """Every route over an unknown thread answers 404 as problem+json."""
    with _client(tmp_path) as client:
        for response in (
            client.get("/api/chat/threads/nope/messages"),
            client.post("/api/chat/threads/nope/messages", json={"text": "hi"}),
            client.get("/api/chat/threads/nope/events", params={"follow": "false"}),
            client.delete("/api/chat/threads/nope/queue/nope"),
        ):
            assert response.status_code == 404
            assert response.headers["content-type"].startswith(PROBLEM_JSON)
            assert response.json()["status"] == 404


def test_a_paused_root_locks_the_chat(tmp_path: Path) -> None:
    """A message to a paused root answers 423 as problem+json."""
    with _client(tmp_path, SmeStatus.PAUSED) as client:
        thread_id = client.post("/api/chat/threads").json()["id"]
        response = client.post(f"/api/chat/threads/{thread_id}/messages", json={"text": "hi"})
        assert response.status_code == 423
        assert response.headers["content-type"].startswith(PROBLEM_JSON)
        assert "is paused" in response.json()["detail"]
        messages = client.get(f"/api/chat/threads/{thread_id}/messages").json()["messages"]
        assert [message["role"] for message in messages] == ["user", "system"]
        assert "is paused" in messages[1]["text"]


def test_a_message_streams_its_turn_as_server_sent_events(tmp_path: Path) -> None:
    """A posted message's turn is replayed as events with IDs and resumes after one."""
    with _client(tmp_path) as client:
        thread_id = client.post("/api/chat/threads").json()["id"]
        base = f"/api/chat/threads/{thread_id}"
        posted = client.post(f"{base}/messages", json={"text": "what changed?"})
        assert posted.status_code == 202
        assert posted.json()["state"] == "delivered"
        assert posted.json()["queued_id"] is None
        turn_id = posted.json()["turn_id"]
        asyncio.run(serve(tmp_path / "data", STREAMED, "All clear."))
        deadline = time.monotonic() + WAIT_SECONDS
        roles: list[str] = []
        while time.monotonic() < deadline:
            messages = client.get(f"{base}/messages").json()["messages"]
            roles = [message["role"] for message in messages]
            if roles[-1] == "assistant":
                break
            time.sleep(0.02)
        assert roles == ["user", "tool", "tool", "assistant"]
        replay = client.get(
            f"{base}/events", params={"follow": "false"}, headers={"Last-Event-ID": "0"}
        )
        assert replay.headers["content-type"].startswith("text/event-stream")
        events = _events(replay.text)
        assert tuple(event["event"] for event in events) == STREAMED_TYPES
        assert all(json.loads(event["data"])["turn_id"] == turn_id for event in events)
        first = events[0]["id"]
        resumed = client.get(f"{base}/events", params={"follow": "false", "last_event_id": first})
        assert [event["id"] for event in _events(resumed.text)] == [
            event["id"] for event in events[1:]
        ]
        fresh = client.get(f"{base}/events", params={"follow": "false"})
        assert _events(fresh.text) == []


def test_a_message_posted_during_a_turn_is_queued_and_can_be_cancelled(tmp_path: Path) -> None:
    """A message posted while a turn runs answers 202 queued, and cancels only once."""
    with _client(tmp_path) as client:
        thread_id = client.post("/api/chat/threads").json()["id"]
        base = f"/api/chat/threads/{thread_id}"
        first = client.post(f"{base}/messages", json={"text": "long job"})
        assert first.status_code == 202
        queued = client.post(f"{base}/messages", json={"text": "again"})
        assert queued.status_code == 202
        body = queued.json()
        assert (body["state"], body["turn_id"]) == ("queued", None)
        queued_id = body["queued_id"]
        listed = client.get(f"{base}/messages").json()["queued"]
        assert [(message["id"], message["text"], message["state"]) for message in listed] == [
            (queued_id, "again", "queued")
        ]
        cancelled = client.delete(f"{base}/queue/{queued_id}")
        assert cancelled.status_code == 200
        assert (cancelled.json()["id"], cancelled.json()["state"]) == (queued_id, "cancelled")
        for response, status in (
            (client.delete(f"{base}/queue/{queued_id}"), 409),
            (client.delete(f"{base}/queue/nope"), 404),
        ):
            assert response.status_code == status
            assert response.headers["content-type"].startswith(PROBLEM_JSON)
        assert client.get(f"{base}/messages").json()["queued"] == []
        replay = client.get(
            f"{base}/events", params={"follow": "false"}, headers={"Last-Event-ID": "0"}
        )
        events = _events(replay.text)
        assert [event["event"] for event in events] == [
            "turn.started",
            "message.queued",
            "message.cancelled",
        ]
        assert [json.loads(event["data"]).get("queued_id") for event in events] == [
            None,
            queued_id,
            queued_id,
        ]
