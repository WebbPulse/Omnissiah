"""Tests for routing one ingress change through an org's routing table, and its codec."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from omnissiah.cloud.ingress.changes import ChangeKind
from omnissiah.cloud.router.routing import (
    AgentRoute,
    RoutingError,
    RoutingTable,
    decode_table,
    encode_table,
    route,
)
from omnissiah.core.models import AgentId, IssueKey
from tests.router.support import BUILDER, OMNISSIAH, REVIEWER, TABLE, change


def test_a_session_goes_to_the_agent_that_owns_its_app_user() -> None:
    """A session goes to the agent that owns its app user."""
    routed = route(change(ChangeKind.SESSION, app_user_id="app-r"), TABLE)

    assert [e.agent_id for e in routed.events] == [REVIEWER]
    assert not routed.parked


def test_a_prompt_for_an_unknown_app_user_wakes_no_one() -> None:
    """A prompt for an unknown app user wakes no one."""
    assert route(change(ChangeKind.PROMPT, app_user_id="app-x"), TABLE).events == ()


def test_a_pull_request_goes_to_every_agent_on_its_repo_ignoring_case() -> None:
    """A pull request goes to every agent on its repo ignoring case."""
    routed = route(change(ChangeKind.PULL_REQUEST, repo="ACME/API"), TABLE)

    assert [e.agent_id for e in routed.events] == [BUILDER, REVIEWER]


def test_a_pull_request_on_another_repo_wakes_no_one() -> None:
    """A pull request on another repo wakes no one."""
    assert route(change(ChangeKind.PULL_REQUEST, repo="acme/other"), TABLE) == route(
        change(ChangeKind.PULL_REQUEST, repo=None), TABLE
    )


def test_a_session_comment_goes_to_the_session_owners() -> None:
    """A session comment goes to the session owners."""
    routed = route(change(ChangeKind.COMMENT, session_apps=("app-b",)), TABLE)

    assert [e.agent_id for e in routed.events] == [BUILDER]


def test_a_pull_request_comment_goes_to_the_agents_on_its_repo() -> None:
    """A pull request comment goes to the agents on its repo."""
    routed = route(change(ChangeKind.COMMENT, repo="acme/web"), TABLE)

    assert [e.agent_id for e in routed.events] == [REVIEWER]


@pytest.mark.parametrize("kind", [ChangeKind.ISSUE, ChangeKind.COMMENT])
def test_a_tracker_issue_change_is_parked_for_a_tracker_read(kind: ChangeKind) -> None:
    """A tracker issue change is parked for a tracker read."""
    event_id = None if kind is ChangeKind.ISSUE else "evt-1"

    routed = route(change(kind, event_id=event_id), TABLE)

    assert routed.parked
    assert routed.events == ()


def test_omnissiahs_own_changes_wake_no_one() -> None:
    """Omnissiahs own changes wake no one."""
    routed = route(
        replace(change(ChangeKind.PULL_REQUEST, repo="acme/api"), actor=OMNISSIAH), TABLE
    )

    assert routed.events == ()
    assert not routed.parked


def test_each_event_carries_the_change() -> None:
    """Each event carries the change."""
    source = change(ChangeKind.PULL_REQUEST, repo="acme/web")

    (event,) = route(source, TABLE).events

    assert event.event_id == "evt-1"
    assert event.reason == source.reason
    assert event.occurred_at == source.occurred_at
    assert event.subject == source.subject
    assert event.actor == source.actor
    assert event.issue == IssueKey("ENG-1")
    assert event.pull_request == 7
    assert event.source == "linear"


def test_a_table_survives_a_round_trip() -> None:
    """A table survives a round trip."""
    assert decode_table(encode_table(TABLE)) == TABLE


def test_an_empty_table_decodes() -> None:
    """An empty table decodes."""
    assert decode_table('{"version":1,"own_actor_ids":[],"agents":[]}') == RoutingTable()


@pytest.mark.parametrize(
    "data",
    [
        "not json",
        "[]",
        '{"version":2,"own_actor_ids":[],"agents":[]}',
        '{"version":true,"own_actor_ids":[],"agents":[]}',
        '{"version":1,"own_actor_ids":[],"agents":{}}',
        '{"version":1,"own_actor_ids":[""],"agents":[]}',
        '{"version":1,"own_actor_ids":[],"agents":[],"extra":1}',
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"","app_user_ids":[],"repos":[]}]}',
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"a","app_user_ids":"x","repos":[]}]}',
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"a","app_user_ids":[]}]}',
        '{"version":1,"own_actor_ids":[],"agents":[1]}',
    ],
)
def test_a_malformed_table_is_refused(data: str) -> None:
    """A malformed table is refused."""
    with pytest.raises(RoutingError):
        decode_table(data)


def test_a_table_naming_an_agent_twice_is_refused() -> None:
    """A table naming an agent twice is refused."""
    twice = RoutingTable(agents=(AgentRoute(AgentId("a")), AgentRoute(AgentId("a"))))

    with pytest.raises(RoutingError, match="twice"):
        decode_table(encode_table(twice))


def test_encoding_sorts_every_list() -> None:
    """Encoding sorts every list."""
    body = json.loads(encode_table(TABLE))

    assert body["agents"][1]["repos"] == ["acme/api", "acme/web"]
