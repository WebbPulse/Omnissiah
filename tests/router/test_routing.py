"""Tests for routing one ingress change through an org's routing table, and its codec."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.cloud.ingress.changes import ChangeKind
from omnissiah.cloud.ingress.normalize import normalize
from omnissiah.cloud.ingress.signatures import Provider, VerifiedDelivery
from omnissiah.cloud.router.routing import (
    AgentRoute,
    Routed,
    RoutingError,
    RoutingTable,
    decode_table,
    derived_hubs,
    encode_table,
    mentioned,
    mentions,
    needs_tracker,
    route,
    without_opted_out,
)
from omnissiah.core.manifest import (
    Autonomy,
    Manifest,
    Model,
    RepoRule,
    TrackerScope,
    TrackerScopeKind,
    parse_manifest,
)
from omnissiah.core.manifest import Scope as ManifestScope
from omnissiah.core.models import AgentId, IssueKey, Scope, StatusCategory, WakeReason
from omnissiah.core.pull_wakes import narrow_owners
from omnissiah.core.registry import ADHOC_AGENT_ID, sme_id
from tests.ingress.support import github_payload
from tests.router.support import (
    BUILDER,
    NOW,
    OMNISSIAH,
    ORG,
    REVIEWER,
    SCOPE_TABLE,
    TABLE,
    change,
    tracker_issue,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.cloud.ingress.changes import IngressChange
    from tests.adapters.test_normalizer_fuzz import Json

MONO: Final = "acme/mono"
OWNER: Final = AgentId("sme-owner")
PATHS: Final = RoutingTable(
    agents=(
        AgentRoute(
            BUILDER,
            repos=frozenset({"Acme/Mono"}),
            paths=frozenset({("Acme/Mono", "services/api/**")}),
        ),
        AgentRoute(
            REVIEWER,
            repos=frozenset({MONO}),
            paths=frozenset({(MONO, "web/**"), (MONO, "docs/*.md")}),
        ),
        AgentRoute(OWNER, repos=frozenset({"acme/other"})),
    ),
    repo_owners=frozenset({(MONO, OWNER)}),
)


_BODY_HOLDERS: Final = {
    "issue_comment": "comment",
    "pull_request_review_comment": "comment",
    "pull_request_review": "review",
}


def github_delivery(payload: Mapping[str, object], event: str) -> VerifiedDelivery:
    """Wrap a raw GitHub webhook body as if its signature held.

    Args:
        payload: The webhook body.
        event: The `X-GitHub-Event`.

    Returns:
        The delivery.
    """
    return VerifiedDelivery(
        provider=Provider.GITHUB,
        signature="0" * 64,
        payload=payload,
        event_name=event,
        delivery_id="d-1",
    )


def github_comment(
    body: str, *, repo: str = "acme/web", event: str = "issue_comment"
) -> IngressChange:
    """Normalize a raw GitHub pull request comment webhook as ingress does.

    Args:
        body: The comment's Markdown.
        repo: The pull request's repository, as `owner/name`.
        event: The `X-GitHub-Event` carrying the comment.

    Returns:
        The one change ingress makes of it.
    """
    payload = github_payload(event)
    holder_key = _BODY_HOLDERS[event]
    holder = payload[holder_key]
    assert isinstance(holder, dict)
    commented: dict[str, Json] = {**payload, holder_key: {**holder, "body": body}}
    commented["repository"] = {"full_name": repo}
    [change] = normalize(github_delivery(commented, event), ORG, NOW)
    return change


def woken(table: RoutingTable, files: tuple[str, ...] | None, repo: str = MONO) -> list[AgentId]:
    """Route a pull request change that touches some files.

    Args:
        table: The routing table.
        files: The files, or None when they are unknown.
        repo: The pull request's repository.

    Returns:
        The agents it wakes, in order.
    """
    routed = route(change(ChangeKind.PULL_REQUEST, repo=repo), table, files=files)
    return [event.agent_id for event in routed.events]


def test_a_pull_request_touching_one_agents_paths_wakes_only_that_agent() -> None:
    """A pull request touching only one agent's globs wakes only that agent."""
    assert woken(PATHS, ("services/api/main.py", "./services/api/tests/test_main.py")) == [BUILDER]


def test_a_pull_request_touching_several_agents_paths_wakes_each() -> None:
    """A pull request touching several agents' globs wakes each of them, once."""
    assert woken(PATHS, ("web/app.tsx", "services/api/main.py", "docs/intro.md")) == [
        BUILDER,
        REVIEWER,
    ]


@pytest.mark.parametrize("files", [("README.md",), ("docs/deep/page.md",), ()])
def test_a_pull_request_no_glob_owns_falls_back_to_the_repo_owner(
    files: tuple[str, ...],
) -> None:
    """A pull request whose files no agent's globs own reaches the repository's owner."""
    assert woken(PATHS, files) == [OWNER]


def test_without_a_repo_owner_an_unowned_pull_request_wakes_every_agent_on_its_repo() -> None:
    """With no owner set, a pull request no glob owns still reaches the repository's agents."""
    table = replace(PATHS, repo_owners=frozenset())

    assert woken(table, ("README.md",)) == [BUILDER, REVIEWER]


def test_a_pull_request_with_unknown_files_wakes_every_agent_on_its_repo() -> None:
    """Without its files, a pull request reaches every agent on its repository."""
    assert woken(PATHS, None) == [BUILDER, REVIEWER]


def test_a_pull_request_on_a_repo_with_only_an_owner_reaches_the_owner() -> None:
    """A pull request on a repository no agent is on reaches the repository's owner."""
    table = replace(PATHS, repo_owners=frozenset({("acme/lonely", OWNER)}))

    assert woken(table, None, repo="ACME/lonely") == [OWNER]


def test_the_most_specific_glob_owns_a_file() -> None:
    """An agent owning a whole repo loses a file to an agent with a more specific glob."""
    whole = AgentRoute(OWNER, repos=frozenset({MONO}))
    table = RoutingTable(agents=(PATHS.agents[0], whole))

    assert woken(table, ("services/api/main.py",)) == [BUILDER]
    assert woken(table, ("services/web/main.py",)) == [OWNER]


def test_agents_with_equally_specific_globs_co_own_a_file() -> None:
    """Agents whose matching globs tie in specificity both own the file."""
    table = RoutingTable(
        agents=(
            AgentRoute(BUILDER, repos=frozenset({MONO}), paths=frozenset({(MONO, "lib/*")})),
            AgentRoute(REVIEWER, repos=frozenset({MONO}), paths=frozenset({(MONO, "lib/*")})),
        )
    )

    assert woken(table, ("lib/x.py",)) == [BUILDER, REVIEWER]


def test_an_agents_globs_on_a_repo_default_to_the_whole_repo() -> None:
    """An agent on a repository with no globs for it owns all of it, and none elsewhere."""
    assert PATHS.agents[2].globs("ACME/OTHER") == ("**",)
    assert PATHS.agents[2].globs(MONO) == ()
    assert PATHS.agents[1].globs(MONO) == ("docs/*.md", "web/**")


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


def test_a_tracker_comment_is_parked_for_a_tracker_read() -> None:
    """A comment on a tracker issue is parked for a tracker read."""
    routed = route(change(ChangeKind.COMMENT), TABLE)

    assert routed.parked
    assert routed.events == ()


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


def test_a_raw_github_pr_comment_mentioning_an_agent_outside_its_scope_wakes_it() -> None:
    """A real `issue_comment` webhook mentioning an agent not on its repo wakes it."""
    source = github_comment("@omni-builder[bot] can you take this?")

    routed = route(source, TABLE)

    assert source.kind is ChangeKind.PULL_REQUEST
    assert [(e.agent_id, e.reason) for e in routed.events] == [
        (BUILDER, WakeReason.MENTION),
        (REVIEWER, WakeReason.COMMENT),
    ]
    assert {e.event_id for e in routed.events} == {source.event_id}


@pytest.mark.parametrize(
    ("event", "reason"),
    [
        ("issue_comment", WakeReason.COMMENT),
        ("pull_request_review_comment", WakeReason.PR_REVIEW),
        ("pull_request_review", WakeReason.PR_REVIEW),
    ],
)
def test_every_github_pr_comment_event_can_mention_an_agent(event: str, reason: WakeReason) -> None:
    """A comment, review comment or review body mentioning an agent wakes it."""
    source = github_comment("@omni-builder[bot] please look", event=event)

    assert [(e.agent_id, e.reason) for e in route(source, TABLE).events] == [
        (BUILDER, WakeReason.MENTION),
        (REVIEWER, reason),
    ]


def test_an_in_scope_github_mention_is_upgraded_not_duplicated() -> None:
    """A mention of an agent the comment already reaches upgrades its one event."""
    source = github_comment("cc @Omni-Reviewer", repo="acme/api")

    assert [(e.agent_id, e.reason) for e in route(source, TABLE).events] == [
        (BUILDER, WakeReason.COMMENT),
        (REVIEWER, WakeReason.MENTION),
    ]


def test_a_github_pr_comment_still_routes_by_the_paths_it_touches() -> None:
    """A mention wakes its agent while the rest still follow the pull request's paths."""
    builder = replace(PATHS.agents[0], handles=frozenset({(Provider.GITHUB, "omni-builder")}))
    table = replace(PATHS, agents=(builder, *PATHS.agents[1:]))

    routed = route(github_comment("@omni-builder ping", repo=MONO), table, files=("web/app.tsx",))

    assert [(e.agent_id, e.reason) for e in routed.events] == [
        (BUILDER, WakeReason.MENTION),
        (REVIEWER, WakeReason.COMMENT),
    ]


def test_a_handle_only_mentions_on_its_own_provider() -> None:
    """A Standupless handle written in a GitHub comment mentions no one."""
    source = github_comment("@builder look")

    assert [(e.agent_id, e.reason) for e in route(source, TABLE).events] == [
        (REVIEWER, WakeReason.COMMENT)
    ]


def test_a_pull_request_change_without_a_comment_is_never_a_mention() -> None:
    """A pull request change that carries no comment mentions no one."""
    payload = {**github_payload("pull_request"), "repository": {"full_name": "acme/web"}}
    [source] = normalize(github_delivery(payload, "pull_request"), ORG, NOW)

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


def test_an_issue_entering_a_scope_wakes_no_one() -> None:
    """An issue change that is no summons, as an older ingress queued it, wakes no one."""
    source = replace(change(ChangeKind.ISSUE, event_id=None), reason=WakeReason.ISSUE_ENTERED_SCOPE)

    assert not needs_tracker(source, SCOPE_TABLE)
    assert route(source, SCOPE_TABLE) == Routed()
    assert route(source, SCOPE_TABLE, issue=tracker_issue("ENG-1", labels=("review",))) == Routed()


def test_a_summons_names_the_issue_by_the_key_the_tracker_reads() -> None:
    """A summons carrying only the issue's ID names it by the tracker's key."""
    source = replace(session_change(ChangeKind.ISSUE), issue=None, upstream_issue_id="u1")

    (event,) = route(source, ONE_APP, issue=tracker_issue("ENG-9")).events

    assert (event.agent_id, event.issue) == (BUILDER, IssueKey("ENG-9"))


def test_a_summons_to_a_user_no_agent_answers_wakes_no_one() -> None:
    """An issue delegated or assigned to someone other than the apps wakes no one, unread."""
    source = change(ChangeKind.ISSUE, app_user_id="a-person")

    assert not needs_tracker(source, ONE_APP)
    assert route(source, ONE_APP) == Routed()


@pytest.mark.parametrize("category", [StatusCategory.COMPLETED, StatusCategory.CANCELLED])
def test_a_closed_issue_reaches_no_scope(category: StatusCategory) -> None:
    """A comment on a completed or cancelled issue wakes no agent, and is not parked."""
    source = change(ChangeKind.COMMENT)

    routed = route(source, SCOPE_TABLE, issue=tracker_issue(category=category))

    assert routed.events == ()
    assert not routed.parked


def test_an_issue_outside_every_scope_wakes_no_one() -> None:
    """An issue in no agent's scope wakes no one, and is not parked."""
    routed = route(change(ChangeKind.COMMENT), SCOPE_TABLE, issue=tracker_issue("OPS-1"))

    assert routed == Routed()


def test_a_tracker_comment_goes_to_the_scope_and_keeps_its_mention() -> None:
    """A tracker comment keeps its own key, and a mentioned agent in scope wakes as mentioned."""
    source = change(ChangeKind.COMMENT, provider=Provider.STANDUPLESS, body="@builder look")

    routed = route(source, SCOPE_TABLE, issue=tracker_issue("ENG-1", labels=("review",)))

    assert not routed.parked
    assert [(e.agent_id, e.event_id, e.reason) for e in routed.events] == [
        (BUILDER, "evt-1", WakeReason.MENTION),
        (REVIEWER, "evt-1", WakeReason.COMMENT),
    ]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (change(ChangeKind.ISSUE, event_id=None), False),
        (change(ChangeKind.ISSUE, app_user_id="app-b"), False),
        (change(ChangeKind.COMMENT), True),
        (change(ChangeKind.COMMENT, repo="acme/api"), False),
        (change(ChangeKind.COMMENT, session_apps=("app-b",)), False),
        (change(ChangeKind.PULL_REQUEST, repo="acme/api"), False),
        (change(ChangeKind.SESSION, app_user_id="app-b"), False),
    ],
)
def test_only_issue_changes_and_tracker_comments_need_a_tracker_read(
    source: IngressChange,
    expected: bool,  # noqa: FBT001
) -> None:
    """Only comments on tracker issues, and changes several agents could own, need a read."""
    assert needs_tracker(source, TABLE) is expected


APP: Final = "app-1"
APP_HANDLES: Final = frozenset({(Provider.STANDUPLESS, "omni")})
ONE_APP: Final = RoutingTable(
    agents=(
        AgentRoute(
            BUILDER,
            app_user_ids=frozenset({APP}),
            handles=APP_HANDLES,
            scope=Scope(team_keys=frozenset({"ENG"})),
        ),
        AgentRoute(
            REVIEWER,
            app_user_ids=frozenset({APP}),
            handles=APP_HANDLES,
            scope=Scope(team_keys=frozenset({"OPS"})),
        ),
        AgentRoute(ADHOC_AGENT_ID, app_user_ids=frozenset({APP}), handles=APP_HANDLES),
    ),
)


def session_change(kind: ChangeKind) -> IngressChange:
    """Build a change inside an agent session of the shared app, or a summons to it.

    Args:
        kind: A session, a prompt, a comment, or an issue's delegation.

    Returns:
        The change.
    """
    if kind is ChangeKind.COMMENT:
        return change(kind, session_apps=(APP,))
    return change(kind, app_user_id=APP)


SESSION_KINDS: Final = [ChangeKind.SESSION, ChangeKind.PROMPT, ChangeKind.COMMENT, ChangeKind.ISSUE]


@pytest.mark.parametrize("kind", SESSION_KINDS)
def test_a_session_change_several_agents_could_own_waits_for_its_issue(kind: ChangeKind) -> None:
    """With several agents on one app, a session's change needs its issue and parks without it."""
    source = session_change(kind)

    assert needs_tracker(source, ONE_APP)
    assert route(source, ONE_APP) == Routed(parked=True)


@pytest.mark.parametrize("kind", SESSION_KINDS)
def test_a_session_on_an_issue_in_one_scope_wakes_only_that_scopes_agent(kind: ChangeKind) -> None:
    """A session on an issue in scope A wakes only A's SME, not every agent on the app."""
    routed = route(session_change(kind), ONE_APP, issue=tracker_issue("OPS-3"))

    assert [e.agent_id for e in routed.events] == [REVIEWER]
    assert not routed.parked


@pytest.mark.parametrize("kind", SESSION_KINDS)
def test_a_session_outside_every_scope_wakes_the_adhoc_sme(kind: ChangeKind) -> None:
    """A session on an issue no scope holds wakes the ad-hoc SME."""
    routed = route(session_change(kind), ONE_APP, issue=tracker_issue("SALES-1"))

    assert [e.agent_id for e in routed.events] == [ADHOC_AGENT_ID]


def test_the_first_scope_in_table_order_owns_a_session() -> None:
    """When two scopes hold the issue, the one listed first, the most specific, owns it."""
    wide = AgentRoute(
        OWNER, app_user_ids=frozenset({APP}), scope=Scope(team_keys=frozenset({"ENG"}))
    )
    table = replace(ONE_APP, agents=(*ONE_APP.agents, wide))

    routed = route(session_change(ChangeKind.SESSION), table, issue=tracker_issue("ENG-2"))

    assert [e.agent_id for e in routed.events] == [BUILDER]


def test_without_an_adhoc_route_an_unscoped_session_wakes_no_one() -> None:
    """With no ad-hoc SME in the table, a session outside every scope wakes no one."""
    table = replace(ONE_APP, agents=ONE_APP.agents[:2])

    assert (
        route(session_change(ChangeKind.SESSION), table, issue=tracker_issue("SALES-1")) == Routed()
    )


def mention(body: str = "@omni look") -> IngressChange:
    """Build a Standupless comment mentioning the shared app.

    Args:
        body: The comment's text.

    Returns:
        The change.
    """
    return change(ChangeKind.COMMENT, provider=Provider.STANDUPLESS, body=body)


def test_a_mention_several_agents_answer_waits_for_its_issue() -> None:
    """A tracker comment mentioning a handle every SME shares wakes none of them unread."""
    assert route(mention(), ONE_APP) == Routed(parked=True)
    assert mentioned(mention(), ONE_APP) == frozenset()


def test_a_mention_summons_only_the_scope_holding_the_issue() -> None:
    """A mention on an issue in scope A wakes only A's SME, as mentioned."""
    routed = route(mention(), ONE_APP, issue=tracker_issue("OPS-3"))

    assert [(e.agent_id, e.reason) for e in routed.events] == [(REVIEWER, WakeReason.MENTION)]


def test_a_mention_outside_every_scope_summons_the_adhoc_sme() -> None:
    """A mention on an issue no scope holds wakes the ad-hoc SME, as mentioned."""
    routed = route(mention(), ONE_APP, issue=tracker_issue("SALES-1"))

    assert [(e.agent_id, e.reason) for e in routed.events] == [(ADHOC_AGENT_ID, WakeReason.MENTION)]


def test_a_tracker_comment_without_a_mention_still_skips_the_adhoc_sme() -> None:
    """A plain comment outside every scope wakes no one."""
    routed = route(mention("no handle here"), ONE_APP, issue=tracker_issue("SALES-1"))

    assert routed == Routed()


def test_a_session_one_agent_owns_needs_no_issue() -> None:
    """A session whose app user only one agent owns goes to it without a read."""
    table = replace(ONE_APP, agents=ONE_APP.agents[:1])
    source = session_change(ChangeKind.SESSION)

    assert not needs_tracker(source, table)
    assert [e.agent_id for e in route(source, table).events] == [BUILDER]


SCOPED: Final = RoutingTable(
    agents=(
        AgentRoute(
            BUILDER, scope=Scope(team_keys=frozenset({"ENG"}), labels=frozenset({"a", "b"}))
        ),
        AgentRoute(REVIEWER, scope=Scope(project_ids=frozenset({"p1"}))),
    ),
    standupless_workspace_id="ws-1",
)


@pytest.mark.parametrize("table", [TABLE, PATHS, SCOPED])
def test_a_table_survives_a_round_trip(table: RoutingTable) -> None:
    """A table survives a round trip."""
    assert decode_table(encode_table(table)) == table


def test_paths_and_repo_owners_encode_as_sorted_lists_by_repo() -> None:
    """Paths and repository owners encode as sorted lists keyed by repository."""
    body = json.loads(encode_table(PATHS))

    assert body["agents"][1]["paths"] == {MONO: ["docs/*.md", "web/**"]}
    assert body["agents"][2]["paths"] == {}
    assert body["repo_owners"] == {MONO: [OWNER]}


def test_a_scope_encodes_only_the_lists_it_names() -> None:
    """A scope encodes its non-empty lists, sorted, and the workspace is written when set."""
    body = json.loads(encode_table(SCOPED))

    assert body["agents"][0]["scope"] == {"team_keys": ["ENG"], "labels": ["a", "b"]}
    assert body["agents"][1]["scope"] == {"project_ids": ["p1"]}
    assert body["standupless_workspace_id"] == "ws-1"
    assert "scope" not in json.loads(encode_table(TABLE))["agents"][0]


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
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"a","app_user_ids":[],"repos":["acme/api"],"paths":{"acme/web":["**"]}}]}',
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"a","app_user_ids":[],"repos":["acme/api"],"paths":["**"]}]}',
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"a","app_user_ids":[],"repos":["acme/api"],"paths":{"acme/api":[""]}}]}',
        '{"version":1,"own_actor_ids":[],"agents":[],"repo_owners":{"acme/api":["ghost"]}}',
        '{"version":1,"own_actor_ids":[],"agents":[],"repo_owners":{"":[]}}',
        '{"version":1,"own_actor_ids":[],"agents":[],"repo_owners":[]}',
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"a","app_user_ids":[],"repos":[],"scope":{}}]}',
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"a","app_user_ids":[],"repos":[],"scope":[]}]}',
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"a","app_user_ids":[],"repos":[],"scope":{"teams":["ENG"]}}]}',
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"a","app_user_ids":[],"repos":[],"scope":{"labels":[""]}}]}',
        '{"version":1,"own_actor_ids":[],"agents":[{"agent_id":"a","app_user_ids":[],"repos":[],"scope":{"labels":[]}}]}',
        '{"version":1,"own_actor_ids":[],"agents":[],"standupless_workspace_id":""}',
        '{"version":1,"own_actor_ids":[],"agents":[],"standupless_workspace_id":7}',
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


OPT_MANIFEST: Final = """\
version: 1
scopes:
  - id: eng
    enabled: false
    tracker: {kind: project, id: ENG}
    repos: [{repo: acme/api, paths: ["**"]}]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
  - id: review-docs
    enabled: false
    tracker: {kind: project, id: REVIEW}
    repos: [{repo: acme/api, paths: ["docs/**"]}]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
  - id: review-code
    tracker: {kind: project, id: REVIEW}
    repos: [{repo: acme/api, paths: ["src/**"]}]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
"""
OPTED_OUT: Final = AgentId("project-ENG")
SHARED: Final = AgentId("project-REVIEW")
UNNAMED: Final = AgentId("adhoc-summons")
OPT_TABLE: Final = RoutingTable(
    agents=(
        AgentRoute(
            OPTED_OUT, repos=frozenset({"acme/api"}), scope=Scope(team_keys=frozenset({"ENG"}))
        ),
        AgentRoute(
            SHARED, repos=frozenset({"acme/api"}), scope=Scope(labels=frozenset({"review"}))
        ),
        AgentRoute(UNNAMED, app_user_ids=frozenset({"app-adhoc"})),
    ),
    repo_owners=frozenset({("acme/api", OPTED_OUT), ("acme/api", SHARED)}),
)


def test_an_opted_out_scope_gets_no_routing_entry() -> None:
    """An opted-out scope's agent leaves the table, its routes and its repository ownership."""
    table = without_opted_out(OPT_TABLE, parse_manifest(OPT_MANIFEST))

    assert [agent.agent_id for agent in table.agents] == [SHARED, UNNAMED]
    assert table.repo_owners == frozenset({("acme/api", SHARED)})
    assert decode_table(encode_table(table)) == table


def test_a_change_in_an_opted_out_scope_wakes_no_sme() -> None:
    """A comment in an opted-out scope wakes nothing; an opted-in agent is still woken."""
    table = without_opted_out(OPT_TABLE, parse_manifest(OPT_MANIFEST))
    source = change(ChangeKind.COMMENT)

    assert route(source, OPT_TABLE, issue=tracker_issue("ENG-1")).events
    assert route(source, table, issue=tracker_issue("ENG-1")) == Routed()
    (event,) = route(source, table, issue=tracker_issue("ENG-1", labels=("review",))).events
    assert event.agent_id == SHARED
    pull_request = route(change(ChangeKind.PULL_REQUEST, repo="acme/api"), table)
    assert [event.agent_id for event in pull_request.events] == [SHARED]


def test_a_manifest_with_every_scope_opted_in_keeps_the_table() -> None:
    """Without an opted-out scope the table is unchanged."""
    manifest = parse_manifest(OPT_MANIFEST.replace("    enabled: false\n", ""))

    assert without_opted_out(OPT_TABLE, manifest) == OPT_TABLE


TEAM: Final = TrackerScope(TrackerScopeKind.TEAM, "OMNI")
PROJECT: Final = TrackerScope(TrackerScopeKind.PROJECT, "p1")
UNRELATED: Final = TrackerScope(TrackerScopeKind.PROJECT, "WEB")
HUB: Final = sme_id(TEAM)
PROJECT_SME: Final = sme_id(PROJECT)
UNRELATED_SME: Final = sme_id(UNRELATED)


def manifest_scope(
    scope_id: str, tracker: TrackerScope, derived_from: str | None = None
) -> ManifestScope:
    """Build a manifest scope owning all of the monorepo.

    Args:
        scope_id: The scope's id.
        tracker: The tracker scope it covers.
        derived_from: The team scope it was derived from, if any.

    Returns:
        The scope.
    """
    return ManifestScope(
        id=scope_id,
        tracker=tracker,
        repos=(RepoRule(MONO, ("**",)),),
        checks=(),
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        derived_from=derived_from,
    )


DERIVED: Final = Manifest(
    version=1,
    scopes=(
        manifest_scope("omni", TEAM),
        manifest_scope("omni--p1", PROJECT, derived_from="omni"),
        manifest_scope("web", UNRELATED),
    ),
)
HUBS: Final = RoutingTable(
    agents=(
        AgentRoute(
            HUB,
            repos=frozenset({MONO}),
            paths=frozenset({(MONO, "**")}),
            handles=frozenset({(Provider.GITHUB, "omni-hub")}),
        ),
        AgentRoute(PROJECT_SME, repos=frozenset({MONO}), paths=frozenset({(MONO, "services/**")})),
        AgentRoute(UNRELATED_SME, repos=frozenset({MONO}), paths=frozenset({(MONO, "web/**")})),
    ),
    hubs=frozenset({(PROJECT_SME, HUB)}),
)


def test_derived_hubs_follows_the_local_narrowing_rule() -> None:
    """The table's derivation narrows every owner set as `narrow_owners` does."""
    hubs = derived_hubs(DERIVED, (HUB, PROJECT_SME, UNRELATED_SME))
    table = replace(HUBS, hubs=hubs)
    agents = (HUB, PROJECT_SME, UNRELATED_SME)
    owner_sets = [
        frozenset(agent for bit, agent in enumerate(agents) if mask >> bit & 1)
        for mask in range(1 << len(agents))
    ]

    assert hubs == HUBS.hubs
    for owners in owner_sets:
        assert table.narrow(owners) == narrow_owners(DERIVED, owners)


def test_derived_hubs_leaves_out_an_agent_the_table_does_not_route() -> None:
    """A pair naming an agent outside the table is left out."""
    assert derived_hubs(DERIVED, (PROJECT_SME, UNRELATED_SME)) == frozenset()
    assert derived_hubs(DERIVED, (HUB,)) == frozenset()


def test_a_pull_request_owned_by_a_hub_and_its_project_wakes_only_the_project() -> None:
    """A team hub is not woken alongside the project agent derived from it."""
    assert woken(HUBS, ("services/api/main.py", "docs/index.md")) == [PROJECT_SME]


def test_a_pull_request_only_the_hub_owns_still_wakes_the_hub() -> None:
    """A team hub alone still owns the pull request."""
    assert woken(HUBS, ("docs/index.md",)) == [HUB]


def test_unrelated_owners_of_a_pull_request_all_wake() -> None:
    """A hub beside an agent not derived from it is not narrowed away."""
    assert set(woken(HUBS, ("docs/index.md", "web/app.tsx"))) == {HUB, UNRELATED_SME}
    assert set(woken(HUBS, ("services/api/main.py", "web/app.tsx"))) == {
        PROJECT_SME,
        UNRELATED_SME,
    }


def test_the_fallback_owners_of_a_pull_request_are_narrowed_too() -> None:
    """With the files unknown, every agent on the repo but the covered hub wakes."""
    assert set(woken(HUBS, None)) == {PROJECT_SME, UNRELATED_SME}
    assert set(woken(replace(HUBS, hubs=frozenset()), None)) == {HUB, PROJECT_SME, UNRELATED_SME}


def test_a_hub_its_pull_request_comment_mentions_still_wakes() -> None:
    """Narrowing never drops an agent a mention reached."""
    routed = route(
        github_comment("@omni-hub can you look?", repo=MONO),
        HUBS,
        files=("services/api/main.py", "docs/index.md"),
    )

    assert {(e.agent_id, e.reason) for e in routed.events} == {
        (HUB, WakeReason.MENTION),
        (PROJECT_SME, WakeReason.COMMENT),
    }


def test_a_table_with_hubs_survives_a_round_trip() -> None:
    """The hubs encode as sorted lists by derived agent and decode back."""
    body = json.loads(encode_table(HUBS))

    assert body["hubs"] == {PROJECT_SME: [HUB]}
    assert decode_table(encode_table(HUBS)) == HUBS


def test_a_table_without_hubs_omits_the_field_and_still_decodes() -> None:
    """A table written before hubs existed decodes with none, and none encodes as absent."""
    assert "hubs" not in json.loads(encode_table(PATHS))
    assert decode_table('{"version":1,"own_actor_ids":[],"agents":[]}').hubs == frozenset()


@pytest.mark.parametrize(
    "hubs",
    [
        '{"ghost":["a"]}',
        '{"a":["ghost"]}',
        '{"a":"b"}',
        "[]",
        '{"a":[""]}',
    ],
)
def test_a_table_whose_hubs_are_malformed_or_unknown_is_refused(hubs: str) -> None:
    """Hubs naming an agent the table does not route, or of the wrong shape, are refused."""
    data = (
        '{"version":1,"own_actor_ids":[],"agents":['
        '{"agent_id":"a","app_user_ids":[],"repos":[]},'
        '{"agent_id":"b","app_user_ids":[],"repos":[]}'
        f'],"hubs":{hubs}}}'
    )

    with pytest.raises(RoutingError):
        decode_table(data)


def test_opting_out_drops_the_hubs_naming_the_agent() -> None:
    """An opted-out agent leaves the hubs with its routes."""
    manifest = Manifest(
        version=1,
        scopes=(replace(DERIVED.scopes[0], enabled=False), *DERIVED.scopes[1:]),
    )

    table = without_opted_out(HUBS, manifest)

    assert table.hubs == frozenset()
    assert without_opted_out(HUBS, DERIVED).hubs == HUBS.hubs
