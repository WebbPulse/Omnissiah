"""Tests for routing one ingress change through an org's routing table, and its codec."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from omnissiah.cloud.ingress.changes import ChangeKind
from omnissiah.cloud.ingress.signatures import Provider
from omnissiah.cloud.router.routing import (
    AgentRoute,
    RoutingError,
    RoutingTable,
    decode_table,
    encode_table,
    mentions,
    route,
)
from omnissiah.core.models import AgentId, IssueKey, WakeReason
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


def test_a_comment_mentioning_an_agent_outside_its_scope_wakes_it_with_a_mention() -> None:
    """A pull request comment mentioning an agent not on its repo wakes it with a mention."""
    source = change(
        ChangeKind.COMMENT,
        repo="acme/web",
        provider=Provider.GITHUB,
        body="@omni-builder[bot] can you take this?",
    )

    routed = route(source, TABLE)

    assert [(e.agent_id, e.reason) for e in routed.events] == [
        (BUILDER, WakeReason.MENTION),
        (REVIEWER, WakeReason.COMMENT),
    ]
    assert {e.event_id for e in routed.events} == {"evt-1"}


def test_an_in_scope_mention_is_upgraded_not_duplicated() -> None:
    """A mention of an agent the comment already reaches upgrades its one event."""
    source = change(
        ChangeKind.COMMENT, repo="acme/api", provider=Provider.GITHUB, body="cc @Omni-Reviewer"
    )

    routed = route(source, TABLE)

    assert [(e.agent_id, e.reason) for e in routed.events] == [
        (BUILDER, WakeReason.COMMENT),
        (REVIEWER, WakeReason.MENTION),
    ]


def test_a_tracker_comment_mentioning_an_agent_wakes_it_and_is_still_parked() -> None:
    """A Standupless issue comment wakes the agent it mentions and waits for scope routing."""
    source = change(ChangeKind.COMMENT, provider=Provider.STANDUPLESS, body="@builder look")

    routed = route(source, TABLE)

    assert routed.parked
    assert [(e.agent_id, e.reason) for e in routed.events] == [(BUILDER, WakeReason.MENTION)]


def test_a_linear_profile_link_mentions_the_agent() -> None:
    """A Linear comment mentions an agent by a link to its profile."""
    source = change(
        ChangeKind.COMMENT,
        provider=Provider.LINEAR,
        body="Over to https://linear.app/acme/profiles/builder-app for this.",
    )

    assert [e.agent_id for e in route(source, TABLE).events] == [BUILDER]


def test_a_handle_only_mentions_on_its_own_provider() -> None:
    """A Standupless handle written in a GitHub comment mentions no one."""
    source = change(
        ChangeKind.COMMENT, repo="acme/web", provider=Provider.GITHUB, body="@builder look"
    )

    assert [(e.agent_id, e.reason) for e in route(source, TABLE).events] == [
        (REVIEWER, WakeReason.COMMENT)
    ]


def test_a_pull_request_change_is_never_a_mention() -> None:
    """Only a comment can mention an agent."""
    source = change(
        ChangeKind.PULL_REQUEST, repo="acme/web", provider=Provider.GITHUB, body="@omni-builder"
    )

    assert [e.agent_id for e in route(source, TABLE).events] == [REVIEWER]


@pytest.mark.parametrize(
    ("provider", "body", "expected"),
    [
        (Provider.STANDUPLESS, "@Ada and @bob-2, see @ada", {"ada", "bob-2"}),
        (Provider.GITHUB, "thanks @omni-sme[bot].", {"omni-sme"}),
        (Provider.LINEAR, "@ada and https://linear.app/acme/profiles/Bo.b", {"ada", "bo.b"}),
        (Provider.GITHUB, "https://linear.app/acme/profiles/bob", set[str]()),
        (Provider.STANDUPLESS, "mail ada@example.com or see a/@b", set[str]()),
        (Provider.GITHUB, "`@inline` and\n```py\n@decorator\n```\n@real", {"real"}),
        (Provider.GITHUB, "```\n@unclosed fence", set[str]()),
    ],
)
def test_mentions_reads_each_providers_syntax_outside_code(
    provider: Provider, body: str, expected: set[str]
) -> None:
    """Mentions reads each provider's syntax and ignores code, emails and paths."""
    assert mentions(provider, body) == expected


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


def test_an_agent_without_handles_decodes() -> None:
    """A table written before handles existed still decodes."""
    data = (
        '{"version":1,"own_actor_ids":[],'
        '"agents":[{"agent_id":"a","app_user_ids":[],"repos":["acme/api"]}]}'
    )

    assert decode_table(data) == RoutingTable(
        agents=(AgentRoute(AgentId("a"), repos=frozenset({"acme/api"})),)
    )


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
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"a","app_user_ids":[],"repos":[],"handles":[]}]}',
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"a","app_user_ids":[],"repos":[],"handles":{"slack":["x"]}}]}',
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"a","app_user_ids":[],"repos":[],"handles":{"github":[""]}}]}',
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
    assert body["agents"][0]["handles"] == {
        "github": ["omni-builder[bot]"],
        "linear": ["builder-app"],
        "standupless": ["Builder"],
    }
