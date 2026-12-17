"""Tests for the Standupless tracker adapter against a mocked Standupless API."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import httpx
import pytest
import respx

from omnissiah.adapters.polling import PollTiming
from omnissiah.adapters.standupless import (
    AgentSessionsUnavailableError,
    MissingCredentialError,
    StanduplessAPIError,
    StanduplessConfig,
    StanduplessProtocolError,
    StanduplessRateLimitError,
    StanduplessTracker,
)
from omnissiah.core import (
    ActivityKind,
    Actor,
    ActorKind,
    AgentActivity,
    AgentSessionRef,
    AuthMode,
    Document,
    FileUpload,
    IssueDraft,
    IssueKey,
    IssuePriority,
    PlanStep,
    PlanStepStatus,
    ProjectDraft,
    ProjectMilestone,
    ProjectStatus,
    RelationKind,
    Scope,
    Secret,
    SessionLink,
    Status,
    StatusCategory,
    Tracker,
    TrackerCapability,
)
from omnissiah.core.registry import TrackerInitiative, TrackerProject, TrackerScopeState
from omnissiah.core.team_scopes import ProjectPhase

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

pytestmark = [pytest.mark.anyio, pytest.mark.component]

API = "https://api.example.test"
WEB = "https://app.example.test"
WS = "ws1"
BASE = f"/api/workspaces/{WS}"
TOKEN = "sk-standupless-very-secret"  # noqa: S105

type Json = dict[str, object]


@dataclass(slots=True)
class FixedCredentials:
    """A credential provider that returns one Standupless API key, or none."""

    secret: Secret | None

    @property
    def auth_mode(self) -> AuthMode:
        """The auth mode, which the tracker does not read."""
        return AuthMode.API_KEY

    async def resolve(self) -> Secret | None:
        """Return the configured key.

        Returns:
            The key, or None.
        """
        return self.secret


@dataclass(slots=True)
class RotatingCredentials:
    """A provider that holds one key until told to forget it, then holds the next."""

    keys: list[str]
    invalidations: int = 0

    @property
    def auth_mode(self) -> AuthMode:
        """The auth mode, which the tracker does not read."""
        return AuthMode.API_KEY

    async def resolve(self) -> Secret | None:
        """Return the held key.

        Returns:
            The key.
        """
        return Secret(self.keys[0])

    def invalidate(self) -> None:
        """Forget the held key, moving on to the next one if there is one."""
        self.invalidations += 1
        if len(self.keys) > 1:
            self.keys.pop(0)


def issue_json(key: str = "OMNI-1", **overrides: object) -> Json:
    """Build an issue as the Standupless API returns it.

    Args:
        key: The issue's key.
        **overrides: Fields to replace.

    Returns:
        The issue body.
    """
    body: Json = {
        "id": f"id-{key}",
        "key": key,
        "title": f"Title of {key}",
        "team_id": "team-omni",
        "status_id": "st-todo",
        "body": "Body",
        "label_ids": [],
        "assignee_id": None,
        "project_id": None,
        "parent_key": None,
        "in_triage": False,
    }
    body.update(overrides)
    return body


def statuses_json() -> Json:
    """Build the OMNI team's statuses.

    Returns:
        The status listing body.
    """
    return {
        "statuses": [
            {"id": "st-backlog", "name": "Backlog", "category": "backlog", "position": 0},
            {"id": "st-todo", "name": "Todo", "category": "unstarted", "position": 1},
            {"id": "st-review", "name": "In Review", "category": "started", "position": 3},
            {"id": "st-progress", "name": "In Progress", "category": "started", "position": 2},
            {
                "id": "st-hidden",
                "name": "Hidden",
                "category": "started",
                "position": 0,
                "hidden": True,
            },
            {"id": "st-done", "name": "Done", "category": "completed", "position": 4},
        ]
    }


@pytest.fixture
def api() -> Iterator[respx.MockRouter]:
    """Mock the Standupless API, with the workspace, team statuses and labels in place."""
    with respx.mock(base_url=API, assert_all_called=False) as router:
        router.get(BASE).respond(json={"id": WS, "slug": "acme", "name": "Acme"})
        router.get(f"{BASE}/teams/team-omni/statuses", name="statuses").respond(
            json=statuses_json()
        )
        router.get(f"{BASE}/teams/team-omni/labels").respond(
            json={"labels": [{"id": "lb-bug", "name": "bug"}, {"id": "lb-ui", "name": "ui"}]}
        )
        router.get(f"{BASE}/members").respond(
            json={"members": [{"user_id": "u-ada", "display_name": "ada"}]}
        )
        router.get(f"{BASE}/teams").respond(
            json={
                "teams": [
                    {"id": "team-omni", "key_prefix": "OMNI"},
                    {"id": "team-car", "key_prefix": "CAR"},
                ]
            }
        )
        yield router


@pytest.fixture
async def tracker() -> AsyncIterator[StanduplessTracker]:
    """A tracker for the mocked workspace, holding a valid key."""
    config = StanduplessConfig(workspace_id=WS, api_url=API, web_url=WEB)
    async with StanduplessTracker(config, FixedCredentials(Secret(TOKEN))) as subject:
        yield subject


def test_satisfies_the_tracker_protocol() -> None:
    """The adapter is a Tracker and advertises native agent sessions, but no delegation."""
    subject: Tracker = StanduplessTracker(
        StanduplessConfig(workspace_id=WS), FixedCredentials(Secret(TOKEN))
    )
    assert subject.capabilities == {TrackerCapability.AGENT_SESSIONS}


async def test_whoami_returns_the_person_behind_a_personal_key(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A personal key acts as its person, and the key travels as a bearer token."""
    route = api.get("/api/users/me").respond(json={"id": "u-ada", "display_name": "ada"})

    assert await tracker.whoami() == Actor("u-ada", "ada", ActorKind.HUMAN)
    assert await tracker.whoami() == Actor("u-ada", "ada", ActorKind.HUMAN)
    assert route.call_count == 1
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {TOKEN}"


async def test_whoami_reports_an_agent_key_as_an_app(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An agent key's user carries `kind = "app"`, so it is an app actor, not a person."""
    api.get("/api/users/me").respond(
        json={"id": "u-omni", "display_name": "Omnissiah", "kind": "app"}
    )

    assert await tracker.whoami() == Actor("u-omni", "Omnissiah", ActorKind.APP)


async def test_whoami_returns_the_service_principal_for_a_workspace_key(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A workspace key acts as the workspace's app actor."""
    api.get("/api/users/me").respond(
        403, json={"detail": {"error_code": "WORKSPACE_KEY_HAS_NO_USER", "message": "no"}}
    )

    assert await tracker.whoami() == Actor(f"svc#{WS}", "Acme", ActorKind.APP)


async def test_whoami_raises_other_refusals(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A refusal that is not the workspace-key one surfaces without leaking the key."""
    api.get("/api/users/me").respond(401, json={"detail": "bad token"})

    with pytest.raises(StanduplessAPIError) as caught:
        await tracker.whoami()

    assert caught.value.status_code == 401
    assert caught.value.error_code is None
    assert TOKEN not in str(caught.value)


async def test_a_refused_key_is_renewed_once_and_the_request_resent(
    api: respx.MockRouter,
) -> None:
    """A 401 makes a renewable provider forget its key, and the resend uses the new one."""
    rotated = "sk-standupless-rotated"
    route = api.get("/api/users/me")
    route.side_effect = [
        httpx.Response(401, json={"detail": "bad token"}),
        httpx.Response(200, json={"id": "u-ada", "display_name": "ada"}),
    ]
    credentials = RotatingCredentials([TOKEN, rotated])
    config = StanduplessConfig(workspace_id=WS, api_url=API)
    async with StanduplessTracker(config, credentials) as subject:
        assert await subject.whoami() == Actor("u-ada", "ada", ActorKind.HUMAN)

    assert credentials.invalidations == 1
    assert route.call_count == 2
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {rotated}"


async def test_a_key_refused_again_after_renewal_raises(api: respx.MockRouter) -> None:
    """A key still refused after one renewal surfaces the 401 without another resend."""
    route = api.get("/api/users/me").respond(401, json={"detail": "bad token"})
    credentials = RotatingCredentials([TOKEN])
    config = StanduplessConfig(workspace_id=WS, api_url=API)
    async with StanduplessTracker(config, credentials) as subject:
        with pytest.raises(StanduplessAPIError) as caught:
            await subject.whoami()

    assert caught.value.status_code == 401
    assert credentials.invalidations == 1
    assert route.call_count == 2


async def test_a_missing_credential_is_refused_before_any_request(
    api: respx.MockRouter,
) -> None:
    """Without a key the tracker sends nothing."""
    route = api.get("/api/users/me")
    config = StanduplessConfig(workspace_id=WS, api_url=API)
    async with StanduplessTracker(config, FixedCredentials(None)) as subject:
        with pytest.raises(MissingCredentialError):
            await subject.whoami()

    assert not route.called


async def test_get_issue_maps_every_field(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An issue arrives with its status, labels, assignee, parent, plan and web URL."""
    api.get(f"{BASE}/issues/by-key/OMNI-7").respond(
        json=issue_json(
            "OMNI-7",
            status_id="st-review",
            label_ids=["lb-bug", "lb-gone"],
            assignee_id="u-ada",
            project_id="pr-1",
            project_milestone_id="ms-1",
            estimate="M",
            parent_key="OMNI-1",
            body=None,
        )
    )
    api.get(f"{BASE}/projects/pr-1").respond(json={"project_id": "pr-1", "name": "Planner"})
    api.get(f"{BASE}/projects/pr-1/milestones").respond(
        json={"milestones": [{"milestone_id": "ms-1", "name": "Beta"}], "next_cursor": None}
    )

    issue = await tracker.get_issue(IssueKey("OMNI-7"))

    assert issue.key == "OMNI-7"
    assert issue.status == Status("In Review", StatusCategory.STARTED)
    assert issue.labels == ("bug",)
    assert issue.assignee == Actor("u-ada", "ada")
    assert issue.parent == "OMNI-1"
    assert issue.project_id == "pr-1"
    assert issue.project_name == "Planner"
    assert issue.milestone_id == "ms-1"
    assert issue.milestone_name == "Beta"
    assert issue.estimate == "M"
    assert issue.body == ""
    assert issue.url == f"{WEB}/w/acme/issues/OMNI-7"


async def test_get_issue_without_a_project_reads_no_plan(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An issue outside any project has no project, milestone or estimate to name."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    projects = api.get(path__regex=rf"{BASE}/projects/.*")

    issue = await tracker.get_issue(IssueKey("OMNI-1"))

    assert (issue.project_id, issue.project_name) == (None, None)
    assert (issue.milestone_id, issue.milestone_name) == (None, None)
    assert issue.estimate is None
    assert not projects.called


async def test_get_issue_reads_project_and_milestone_names_once(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Project and milestone names are cached across reads of issues in the project."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(
        json=issue_json(project_id="pr-1", project_milestone_id="ms-1")
    )
    project = api.get(f"{BASE}/projects/pr-1").respond(json={"name": "Planner"})
    milestones = api.get(f"{BASE}/projects/pr-1/milestones").respond(
        json={"milestones": [{"milestone_id": "ms-1", "name": "Beta"}], "next_cursor": None}
    )

    first = await tracker.get_issue(IssueKey("OMNI-1"))
    second = await tracker.get_issue(IssueKey("OMNI-1"))

    assert first == second
    assert second.milestone_name == "Beta"
    assert project.call_count == 1
    assert milestones.call_count == 1


async def test_get_issue_rereads_milestones_for_an_unknown_milestone(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A milestone added since the last read is found by reading the milestones again."""
    issue_route = api.get(f"{BASE}/issues/by-key/OMNI-1")
    issue_route.respond(json=issue_json(project_id="pr-1", project_milestone_id="ms-1"))
    api.get(f"{BASE}/projects/pr-1").respond(json={"name": "Planner"})
    milestones = api.get(f"{BASE}/projects/pr-1/milestones").mock(
        side_effect=[
            httpx.Response(200, json={"milestones": [{"milestone_id": "ms-1", "name": "Beta"}]}),
            httpx.Response(
                200,
                json={
                    "milestones": [
                        {"milestone_id": "ms-1", "name": "Beta"},
                        {"milestone_id": "ms-2", "name": "GA"},
                    ]
                },
            ),
        ]
    )
    await tracker.get_issue(IssueKey("OMNI-1"))
    issue_route.respond(json=issue_json(project_id="pr-1", project_milestone_id="ms-2"))

    issue = await tracker.get_issue(IssueKey("OMNI-1"))

    assert (issue.milestone_id, issue.milestone_name) == ("ms-2", "GA")
    assert milestones.call_count == 2


async def test_get_issue_leaves_a_vanished_project_unnamed(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A project or milestone the workspace no longer has keeps its id but no name."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(
        json=issue_json(project_id="pr-gone", project_milestone_id="ms-gone", estimate="S")
    )
    api.get(f"{BASE}/projects/pr-gone").respond(404, json={"detail": "not found"})
    api.get(f"{BASE}/projects/pr-gone/milestones").respond(404, json={"detail": "not found"})

    issue = await tracker.get_issue(IssueKey("OMNI-1"))

    assert (issue.project_id, issue.project_name) == ("pr-gone", None)
    assert (issue.milestone_id, issue.milestone_name) == ("ms-gone", None)
    assert issue.estimate == "S"


async def test_get_issue_names_an_unlisted_assignee_by_id(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An assignee the workspace no longer lists keeps their id as their name."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json(assignee_id="u-gone"))

    issue = await tracker.get_issue(IssueKey("OMNI-1"))

    assert issue.assignee == Actor("u-gone", "u-gone")


async def test_get_issue_reports_triage(api: respx.MockRouter, tracker: StanduplessTracker) -> None:
    """An issue waiting in triage is in the triage category."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json(status_id="triage"))

    issue = await tracker.get_issue(IssueKey("OMNI-1"))

    assert issue.status == Status("Triage", StatusCategory.TRIAGE)


async def test_get_issue_rereads_statuses_for_an_unknown_status(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A status the team does not have, even after a refresh, is a protocol error."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json(status_id="st-new"))

    with pytest.raises(StanduplessProtocolError):
        await tracker.get_issue(IssueKey("OMNI-1"))

    assert api.routes["statuses"].call_count == 2


async def test_get_issue_raises_key_error_when_missing(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A 404 becomes a KeyError."""
    api.get(f"{BASE}/issues/by-key/OMNI-404").respond(404, json={"detail": "nope"})

    with pytest.raises(KeyError):
        await tracker.get_issue(IssueKey("OMNI-404"))


async def test_a_malformed_body_is_a_protocol_error(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A body missing a required field fails at the boundary."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json={"key": "OMNI-1"})

    with pytest.raises(StanduplessProtocolError):
        await tracker.get_issue(IssueKey("OMNI-1"))


async def test_a_non_json_error_still_raises(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An error page that is not JSON raises with its status."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(502, text="<html>bad gateway</html>")

    with pytest.raises(StanduplessAPIError) as caught:
        await tracker.get_issue(IssueKey("OMNI-1"))

    assert caught.value.status_code == 502


async def test_list_scope_filters_by_team_and_project_and_pages(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """The scope's teams and projects go to the API, closed issues stay out, and pages join."""
    pages = [
        httpx.Response(
            200, json={"issues": [issue_json("OMNI-1", project_id="pr-1")], "next_cursor": "c2"}
        ),
        httpx.Response(
            200,
            json={
                "issues": [
                    issue_json("OMNI-2", project_id="pr-1", status_id="triage"),
                    issue_json("OMNI-3", project_id="pr-1", status_id="st-done"),
                ],
                "next_cursor": None,
            },
        ),
    ]
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        """Record the request and answer with the next page.

        Args:
            request: The request the tracker sent.

        Returns:
            The next page.
        """
        seen.append(request)
        return pages[len(seen) - 1]

    api.get(f"{BASE}/issues").mock(side_effect=answer)

    issues = await tracker.list_scope(
        Scope(team_keys=frozenset({"OMNI", "NOPE"}), project_ids=frozenset({"pr-1"}))
    )

    assert [issue.key for issue in issues] == ["OMNI-1", "OMNI-2"]
    first, second = (request.url.params for request in seen)
    assert first.get_list("team_id_in") == ["team-omni"]
    assert first.get_list("project_id") == ["pr-1"]
    assert first.get_list("status_category_not") == ["completed", "cancelled"]
    assert first["include_triage"] == "true"
    assert "cursor" not in first
    assert second["cursor"] == "c2"


async def test_list_scope_matches_labels_by_name(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Only issues carrying one of the scope's labels are returned."""
    api.get(f"{BASE}/issues").respond(
        json={
            "issues": [issue_json("OMNI-1", label_ids=["lb-bug"]), issue_json("OMNI-2")],
        }
    )

    issues = await tracker.list_scope(Scope(labels=frozenset({"bug"})))

    assert [issue.key for issue in issues] == ["OMNI-1"]


async def test_list_scope_with_only_unknown_teams_is_empty(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A scope naming no existing team lists nothing and reads no issues."""
    route = api.get(f"{BASE}/issues")

    assert await tracker.list_scope(Scope(team_keys=frozenset({"NOPE"}))) == ()
    assert not route.called


async def test_list_comments_pages_and_maps_authors(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Comments arrive oldest first, with replies and app authors recognised."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.get(f"{BASE}/issues/id-OMNI-1/comments").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "comments": [
                        {
                            "comment_id": "c1",
                            "author": {"user_id": "u-ada", "display_name": "ada"},
                            "body": "first",
                            "created_at": "2026-12-08T10:00:00+00:00",
                        }
                    ],
                    "next_cursor": "n",
                },
            ),
            httpx.Response(
                200,
                json={
                    "comments": [
                        {
                            "comment_id": "c2",
                            "author": {"user_id": f"svc#{WS}"},
                            "body": "reply",
                            "created_at": "2026-12-08T11:00:00Z",
                            "parent_comment_id": "c1",
                        }
                    ]
                },
            ),
        ]
    )

    first, second = await tracker.list_comments(IssueKey("OMNI-1"))

    assert first.author == Actor("u-ada", "ada", ActorKind.HUMAN)
    assert first.created_at == datetime(2026, 12, 8, 10, tzinfo=UTC)
    assert first.parent_id is None
    assert second.author == Actor(f"svc#{WS}", f"svc#{WS}", ActorKind.APP)
    assert second.parent_id == "c1"


async def test_a_bad_timestamp_is_a_protocol_error(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A comment whose timestamp is not ISO 8601 fails at the boundary."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.get(f"{BASE}/issues/id-OMNI-1/comments").respond(
        json={
            "comments": [
                {
                    "comment_id": "c1",
                    "author": {"user_id": "u-ada"},
                    "body": "x",
                    "created_at": "yesterday",
                }
            ]
        }
    )

    with pytest.raises(StanduplessProtocolError):
        await tracker.list_comments(IssueKey("OMNI-1"))


async def test_comment_posts_a_reply(api: respx.MockRouter, tracker: StanduplessTracker) -> None:
    """A reply carries its parent comment id."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    route = api.post(f"{BASE}/issues/id-OMNI-1/comments").respond(
        201,
        json={
            "comment_id": "c9",
            "author": {"user_id": "u-ada", "display_name": "ada"},
            "body": "hello",
            "created_at": "2026-12-08T10:00:00+00:00",
            "parent_comment_id": "c1",
        },
    )

    posted = await tracker.comment(IssueKey("OMNI-1"), "hello", parent_id="c1")

    assert posted.comment_id == "c9"
    assert posted.parent_id == "c1"
    assert route.calls.last.request.read() == b'{"body":"hello","parent_comment_id":"c1"}'


async def test_update_comment_patches_the_comment_with_its_issue(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An edit patches the workspace comment, naming the issue that partitions it."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    route = api.patch(f"{BASE}/comments/c9").respond(
        json={
            "comment_id": "c9",
            "author": {"user_id": f"svc#{WS}"},
            "body": "edited",
            "created_at": "2026-12-08T10:00:00+00:00",
        },
    )

    edited = await tracker.update_comment(IssueKey("OMNI-1"), "c9", "edited")

    assert edited.comment_id == "c9"
    assert edited.body == "edited"
    assert edited.issue == IssueKey("OMNI-1")
    assert route.calls.last.request.read() == b'{"issue_id":"id-OMNI-1","body":"edited"}'


async def test_update_comment_raises_key_error_for_a_missing_comment(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A 404 on the edit is a KeyError."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.patch(f"{BASE}/comments/c404").respond(404, json={"detail": "not found"})

    with pytest.raises(KeyError):
        await tracker.update_comment(IssueKey("OMNI-1"), "c404", "edited")


async def test_set_status_picks_the_first_visible_status_in_the_category(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Started means the lowest-positioned visible started status."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    route = api.patch(f"{BASE}/issues/id-OMNI-1").respond(json=issue_json(status_id="st-progress"))

    moved = await tracker.set_status(IssueKey("OMNI-1"), StatusCategory.STARTED)

    assert moved.status == Status("In Progress", StatusCategory.STARTED)
    assert route.calls.last.request.read() == b'{"status_id":"st-progress"}'


async def test_move_to_project_patches_the_project(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Moving an issue patches only its project and returns the moved issue."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    route = api.patch(f"{BASE}/issues/id-OMNI-1").respond(json=issue_json(project_id="p-docs"))

    moved = await tracker.move_to_project(IssueKey("OMNI-1"), "p-docs")

    assert moved.project_id == "p-docs"
    assert route.calls.last.request.read() == b'{"project_id":"p-docs"}'


async def test_move_to_project_raises_key_error_for_a_missing_issue(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An unknown issue is a KeyError, and nothing is patched."""
    api.get(f"{BASE}/issues/by-key/OMNI-9").respond(404, json={"detail": "not found"})
    route = api.patch(f"{BASE}/issues/id-OMNI-9")

    with pytest.raises(KeyError):
        await tracker.move_to_project(IssueKey("OMNI-9"), "p-docs")

    assert not route.called


async def test_set_status_sends_an_issue_to_triage(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Triage is the synthetic triage status."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    route = api.patch(f"{BASE}/issues/id-OMNI-1").respond(json=issue_json(in_triage=True))

    moved = await tracker.set_status(IssueKey("OMNI-1"), StatusCategory.TRIAGE)

    assert moved.status.category is StatusCategory.TRIAGE
    assert route.calls.last.request.read() == b'{"status_id":"triage"}'


async def test_set_status_refuses_a_category_the_team_lacks(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A team with no cancelled status cannot cancel."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())

    with pytest.raises(ValueError, match="cancelled"):
        await tracker.set_status(IssueKey("OMNI-1"), StatusCategory.CANCELLED)


async def test_set_status_rejects_an_unknown_category(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A status category Standupless might add later fails at the boundary."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.get(f"{BASE}/teams/team-omni/statuses").respond(
        json={"statuses": [{"id": "x", "name": "X", "category": "someday", "position": 0}]}
    )

    with pytest.raises(StanduplessProtocolError):
        await tracker.set_status(IssueKey("OMNI-1"), StatusCategory.STARTED)


async def test_attach_link_posts_a_new_url(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A URL the issue lacks is attached."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.get(f"{BASE}/attachments").respond(
        json={"attachments": [{"url": "https://other"}, {"url": None}]}
    )
    route = api.post(f"{BASE}/attachments/url").respond(201, json={"attachment_id": "a1"})

    await tracker.attach_link(IssueKey("OMNI-1"), "https://pr/1", "PR #1")

    assert route.calls.last.request.read() == (
        b'{"issue_id":"id-OMNI-1","url":"https://pr/1","title":"PR #1"}'
    )


async def test_attach_link_skips_a_url_already_attached(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Repeating an attachment sends nothing new."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.get(f"{BASE}/attachments").respond(json={"attachments": [{"url": "https://pr/1"}]})
    route = api.post(f"{BASE}/attachments/url")

    await tracker.attach_link(IssueKey("OMNI-1"), "https://pr/1", "PR #1")

    assert not route.called


async def test_list_documents_reads_a_projects_documents(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Each listed document is read in full."""
    api.get(f"{BASE}/projects/pr-1/documents").respond(
        json={"documents": [{"document_id": "d1", "title": "Design"}]}
    )
    api.get(f"{BASE}/documents/d1").respond(
        json={"document_id": "d1", "title": "Design", "body": "# Design"}
    )

    assert await tracker.list_documents("pr-1") == [Document("d1", "Design", "# Design")]


async def test_list_documents_falls_back_to_an_initiative(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An id that is not a project is tried as an initiative."""
    api.get(f"{BASE}/projects/in-1/documents").respond(404)
    api.get(f"{BASE}/initiatives/in-1/documents").respond(json={"documents": []})

    assert await tracker.list_documents("in-1") == []


async def test_list_documents_raises_key_error_for_an_unknown_id(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An id that is neither project nor initiative is a KeyError."""
    api.get(f"{BASE}/projects/x/documents").respond(404)
    api.get(f"{BASE}/initiatives/x/documents").respond(404)

    with pytest.raises(KeyError):
        await tracker.list_documents("x")


async def test_list_documents_rejects_a_listing_that_is_not_an_array(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A documents field that is not an array fails at the boundary."""
    api.get(f"{BASE}/projects/pr-1/documents").respond(json={"documents": "nope"})

    with pytest.raises(StanduplessProtocolError):
        await tracker.list_documents("pr-1")


@pytest.mark.parametrize("collection", ["projects", "initiatives"])
async def test_save_document_creates_on_a_project_or_initiative(
    api: respx.MockRouter, tracker: StanduplessTracker, collection: str
) -> None:
    """A new document is posted to the scope's documents, tried as a project first."""
    if collection == "initiatives":
        api.get(f"{BASE}/projects/sc-1/documents").respond(404)
    api.get(f"{BASE}/{collection}/sc-1/documents").respond(json={"documents": []})
    route = api.post(f"{BASE}/{collection}/sc-1/documents").respond(
        201, json={"document_id": "d9", "title": "Memory", "body": "# Notes"}
    )

    saved = await tracker.save_document("sc-1", "Memory", "# Notes")

    assert saved == Document("d9", "Memory", "# Notes")
    assert json.loads(route.calls.last.request.content) == {"title": "Memory", "body": "# Notes"}


async def test_save_document_keeps_what_it_sent_when_the_reply_omits_it(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A reply carrying only the new id still returns the saved title and content."""
    api.get(f"{BASE}/projects/pr-1/documents").respond(json={"documents": []})
    api.post(f"{BASE}/projects/pr-1/documents").respond(201, json={"document_id": "d9"})

    assert await tracker.save_document("pr-1", "Memory", "x") == Document("d9", "Memory", "x")


@pytest.mark.parametrize("collection", ["projects", "initiatives"])
async def test_save_document_updates_a_scopes_document(
    api: respx.MockRouter, tracker: StanduplessTracker, collection: str
) -> None:
    """A listed document is patched with the new title and body."""
    if collection == "initiatives":
        api.get(f"{BASE}/projects/sc-1/documents").respond(404)
    api.get(f"{BASE}/{collection}/sc-1/documents").respond(
        json={"documents": [{"document_id": "d1", "title": "Old"}]}
    )
    route = api.patch(f"{BASE}/documents/d1").respond(
        json={"document_id": "d1", "title": "New", "body": "new"}
    )

    saved = await tracker.save_document("sc-1", "New", "new", document_id="d1")

    assert saved == Document("d1", "New", "new")
    assert json.loads(route.calls.last.request.content) == {"title": "New", "body": "new"}


async def test_save_document_refuses_a_document_the_scope_does_not_list(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A document id from another scope is a KeyError, and nothing is patched."""
    api.get(f"{BASE}/projects/pr-1/documents").respond(json={"documents": []})
    route = api.patch(f"{BASE}/documents/d2")

    with pytest.raises(KeyError):
        await tracker.save_document("pr-1", "Mine", "x", document_id="d2")

    assert not route.called


@pytest.mark.parametrize("team", ["OMNI", "omni", "team-omni"])
async def test_save_document_refuses_a_team_clearly(
    api: respx.MockRouter, tracker: StanduplessTracker, team: str
) -> None:
    """A team key or id is a ValueError, since Standupless has no team documents."""
    api.get(f"{BASE}/projects/{team}/documents").respond(404)
    api.get(f"{BASE}/initiatives/{team}/documents").respond(404)

    with pytest.raises(ValueError, match="no team documents"):
        await tracker.save_document(team, "Memory", "x")


async def test_save_document_raises_key_error_for_an_unknown_scope(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An id that is no project, initiative or team is a KeyError, and nothing is posted."""
    api.get(f"{BASE}/projects/x/documents").respond(404)
    api.get(f"{BASE}/initiatives/x/documents").respond(404)
    posts = [api.post(f"{BASE}/{kind}/x/documents") for kind in ("projects", "initiatives")]

    with pytest.raises(KeyError):
        await tracker.save_document("x", "Memory", "y")

    assert not any(post.called for post in posts)


def session_json(session_id: str = "ses-1", **overrides: object) -> Json:
    """Build an agent session as the Standupless API returns it.

    Args:
        session_id: The session's identifier.
        **overrides: Fields to replace.

    Returns:
        The session body.
    """
    body: Json = {
        "id": session_id,
        "workspace_id": WS,
        "issue_id": "id-OMNI-1",
        "agent_id": "u-omni",
        "creator_id": "u-omni",
        "source_comment_id": None,
        "state": "pending",
        "plan": [],
        "external_urls": [],
        "created_at": "2026-12-10T10:00:00+00:00",
        "updated_at": "2026-12-10T10:00:00+00:00",
        "started_at": None,
        "ended_at": None,
    }
    body.update(overrides)
    return body


SESSION = AgentSessionRef("ses-1", IssueKey("OMNI-1"))
ACTIVITIES = f"{BASE}/agent-sessions/ses-1/activities"


async def test_open_agent_session_opens_or_reuses_the_native_session(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Opening posts to the issue's sessions by its stable id; a 200 reuses the open one."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    route = api.post(f"{BASE}/issues/id-OMNI-1/agent-sessions")
    route.side_effect = [
        httpx.Response(201, json=session_json()),
        httpx.Response(200, json=session_json(state="active")),
    ]

    session = await tracker.open_agent_session(IssueKey("OMNI-1"))
    again = await tracker.open_agent_session(IssueKey("OMNI-1"))

    assert session == again == SESSION
    assert json.loads(route.calls.last.request.read()) == {}
    assert tracker.capabilities == {TrackerCapability.AGENT_SESSIONS}


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (404, {"detail": "Not Found"}),
        (403, {"detail": {"error_code": "FORBIDDEN", "message": "no"}}),
    ],
    ids=["no-session-routes", "workspace-key"],
)
async def test_open_agent_session_withdraws_the_capability_when_sessions_are_refused(
    api: respx.MockRouter, tracker: StanduplessTracker, status: int, body: Json
) -> None:
    """A deployment without the routes, or a key that may not use them, turns sessions off."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.post(f"{BASE}/issues/id-OMNI-1/agent-sessions").respond(status, json=body)

    with pytest.raises(AgentSessionsUnavailableError):
        await tracker.open_agent_session(IssueKey("OMNI-1"))

    assert tracker.capabilities == frozenset()


async def test_open_agent_session_keeps_the_capability_on_a_per_issue_refusal(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A suspended agent, or one that cannot see the issue, fails that open only."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.post(f"{BASE}/issues/id-OMNI-1/agent-sessions").respond(
        422, json={"detail": {"error_code": "VALIDATION_ERROR", "message": "suspended"}}
    )

    with pytest.raises(StanduplessAPIError) as raised:
        await tracker.open_agent_session(IssueKey("OMNI-1"))

    assert raised.value.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert tracker.capabilities == {TrackerCapability.AGENT_SESSIONS}


async def test_open_agent_session_raises_key_error_for_a_missing_issue(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A missing issue is a KeyError, not a sign that sessions are unavailable."""
    api.get(f"{BASE}/issues/by-key/OMNI-9").respond(404)

    with pytest.raises(KeyError):
        await tracker.open_agent_session(IssueKey("OMNI-9"))

    assert tracker.capabilities == {TrackerCapability.AGENT_SESSIONS}


async def test_open_agent_session_rejects_a_session_without_an_id(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A session body missing its id fails at the boundary."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.post(f"{BASE}/issues/id-OMNI-1/agent-sessions").respond(201, json=session_json(id=None))

    with pytest.raises(StanduplessProtocolError):
        await tracker.open_agent_session(IssueKey("OMNI-1"))


@pytest.mark.parametrize(
    ("activity", "expected"),
    [
        (
            AgentActivity(ActivityKind.THOUGHT, "Reading the issue", ephemeral=True),
            {"content": {"type": "thought", "body": "Reading the issue"}, "ephemeral": True},
        ),
        (
            AgentActivity(ActivityKind.RESPONSE, "Done", ephemeral=True),
            {"content": {"type": "response", "body": "Done"}, "ephemeral": False},
        ),
        (
            AgentActivity(ActivityKind.ELICITATION, "Which repo?"),
            {"content": {"type": "elicitation", "body": "Which repo?"}, "ephemeral": False},
        ),
        (
            AgentActivity(ActivityKind.ERROR, "Turn failed"),
            {"content": {"type": "error", "body": "Turn failed"}, "ephemeral": False},
        ),
        (
            AgentActivity.of_action("Commented", "OMNI-1", result="Posted"),
            {
                "content": {
                    "type": "action",
                    "action": "Commented",
                    "parameter": "OMNI-1",
                    "result": "Posted",
                },
                "ephemeral": False,
            },
        ),
        (
            AgentActivity(ActivityKind.ACTION, "Ran the tests", ephemeral=True),
            {
                "content": {"type": "action", "action": "Ran the tests", "parameter": ""},
                "ephemeral": True,
            },
        ),
    ],
    ids=["thought", "response", "elicitation", "error", "action", "bare-action"],
)
async def test_post_activity_records_every_kind_in_the_session(
    api: respx.MockRouter, tracker: StanduplessTracker, activity: AgentActivity, expected: Json
) -> None:
    """Every kind is recorded natively; only thoughts and actions stay ephemeral."""
    route = api.post(ACTIVITIES).respond(201, json={"id": "act-1"})
    comments = api.post(f"{BASE}/issues/id-OMNI-1/comments")

    await tracker.post_activity(SESSION, activity)

    assert json.loads(route.calls.last.request.read()) == expected
    assert not comments.called


async def test_post_activity_raises_key_error_for_a_missing_session(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A session Standupless no longer has, or the key cannot see, is a KeyError."""
    api.post(ACTIVITIES).respond(404)

    with pytest.raises(KeyError):
        await tracker.post_activity(SESSION, AgentActivity(ActivityKind.THOUGHT, "hmm"))


async def test_post_activity_surfaces_a_refusal_for_another_agents_session(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Only the session's own agent may write to it; a 403 is raised, not swallowed."""
    api.post(ACTIVITIES).respond(403, json={"detail": {"error_code": "FORBIDDEN"}})

    with pytest.raises(StanduplessAPIError) as raised:
        await tracker.post_activity(SESSION, AgentActivity(ActivityKind.THOUGHT, "hmm"))

    assert raised.value.status_code == HTTPStatus.FORBIDDEN
    assert tracker.capabilities == {TrackerCapability.AGENT_SESSIONS}


async def test_update_agent_session_replaces_the_plan(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A plan is sent whole, with snake_case statuses, and without reading the session."""
    read = api.get(f"{BASE}/agent-sessions/ses-1")
    route = api.patch(f"{BASE}/agent-sessions/ses-1").respond(json=session_json())

    await tracker.update_agent_session(
        SESSION,
        plan=[
            PlanStep("Read", PlanStepStatus.COMPLETED),
            PlanStep("Fix", PlanStepStatus.IN_PROGRESS),
            PlanStep("Ship"),
            PlanStep("Gold-plate", PlanStepStatus.CANCELED),
        ],
    )

    assert json.loads(route.calls.last.request.read()) == {
        "plan": [
            {"content": "Read", "status": "completed"},
            {"content": "Fix", "status": "in_progress"},
            {"content": "Ship", "status": "pending"},
            {"content": "Gold-plate", "status": "canceled"},
        ]
    }
    assert not read.called


async def test_update_agent_session_adds_links_to_the_ones_shown(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Standupless replaces links whole, so shown links are kept and a repeat URL relabelled."""
    api.get(f"{BASE}/agent-sessions/ses-1").respond(
        json=session_json(
            external_urls=[
                {"label": "PR #6", "url": "https://github.com/o/r/pull/6"},
                {"label": "PR #7 (draft)", "url": "https://github.com/o/r/pull/7"},
            ]
        )
    )
    route = api.patch(f"{BASE}/agent-sessions/ses-1").respond(json=session_json())

    await tracker.update_agent_session(
        SESSION,
        external_urls=[
            SessionLink("https://github.com/o/r/pull/7", "PR #7"),
            SessionLink("https://github.com/o/r/pull/8", "PR #8"),
        ],
    )

    assert json.loads(route.calls.last.request.read()) == {
        "external_urls": [
            {"label": "PR #6", "url": "https://github.com/o/r/pull/6"},
            {"label": "PR #7", "url": "https://github.com/o/r/pull/7"},
            {"label": "PR #8", "url": "https://github.com/o/r/pull/8"},
        ]
    }


async def test_update_agent_session_keeps_only_the_newest_links_standupless_allows(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Past Standupless's limit of twenty links, the oldest are dropped."""
    shown = [{"label": f"L{n}", "url": f"https://x.test/{n}"} for n in range(20)]
    api.get(f"{BASE}/agent-sessions/ses-1").respond(json=session_json(external_urls=shown))
    route = api.patch(f"{BASE}/agent-sessions/ses-1").respond(json=session_json())

    await tracker.update_agent_session(
        SESSION, external_urls=[SessionLink("https://x.test/new", "New")]
    )

    sent = json.loads(route.calls.last.request.read())["external_urls"]
    assert len(sent) == 20
    assert sent[0] == {"label": "L1", "url": "https://x.test/1"}
    assert sent[-1] == {"label": "New", "url": "https://x.test/new"}


async def test_update_agent_session_sends_nothing_for_a_summary_alone(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Standupless sessions have no summary, so a lone summary sends no request."""
    await tracker.update_agent_session(SESSION, summary="Fixing OMNI-1")

    assert not api.calls


async def test_update_agent_session_refuses_a_bad_update_before_sending(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An empty plan or a multi-line summary is refused without a request."""
    with pytest.raises(ValueError, match="session"):
        await tracker.update_agent_session(SESSION, plan=[])
    with pytest.raises(ValueError, match="session"):
        await tracker.update_agent_session(SESSION, summary="two\nlines")

    assert not api.calls


async def test_update_agent_session_rejects_an_unknown_session_state(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A session state Standupless does not define fails at the boundary."""
    api.get(f"{BASE}/agent-sessions/ses-1").respond(json=session_json(state="sleeping"))

    with pytest.raises(StanduplessProtocolError, match="state"):
        await tracker.update_agent_session(
            SESSION, external_urls=[SessionLink("https://x.test/1", "One")]
        )


async def test_list_projects_classifies_states(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Archived, completed, cancelled and live projects map to their states."""
    route = api.get(f"{BASE}/projects").respond(
        json={
            "projects": [
                {"project_id": "p1", "name": "Live", "status": "in_progress"},
                {"project_id": "p2", "name": "Done", "status": "completed"},
                {"project_id": "p3", "name": "Dropped", "status": "canceled"},
                {
                    "project_id": "p4",
                    "name": "Old",
                    "status": "in_progress",
                    "archived_at": "2026-01-01T00:00:00+00:00",
                },
            ]
        }
    )

    projects = await tracker.list_projects()

    assert projects == [
        TrackerProject("p1", "Live", TrackerScopeState.OPEN),
        TrackerProject("p2", "Done", TrackerScopeState.CLOSED, phase=ProjectPhase.COMPLETED),
        TrackerProject("p3", "Dropped", TrackerScopeState.CLOSED, phase=ProjectPhase.CANCELED),
        TrackerProject("p4", "Old", TrackerScopeState.ARCHIVED),
    ]
    assert route.calls.last.request.url.params["include_archived"] == "true"


async def test_list_projects_reads_phases_team_keys_and_label_names(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Each project carries its phase, its teams' keys and its labels' names."""
    api.get(f"{BASE}/projects").respond(
        json={
            "projects": [
                {
                    "project_id": "p1",
                    "name": "Planned",
                    "status": "planned",
                    "team_ids": ["team-omni", "team-gone"],
                    "label_ids": ["pl-off", "pl-gone"],
                },
                {"project_id": "p2", "name": "Waiting", "status": "backlog"},
                {"project_id": "p3", "name": "Held", "status": "paused"},
            ]
        }
    )
    api.get(f"{BASE}/project-labels").respond(
        json={"labels": [{"id": "pl-off", "name": "omni:off"}]}
    )

    projects = await tracker.list_projects()

    assert projects == [
        TrackerProject(
            "p1",
            "Planned",
            TrackerScopeState.OPEN,
            team_keys=frozenset({"OMNI"}),
            labels=frozenset({"omni:off"}),
        ),
        TrackerProject("p2", "Waiting", TrackerScopeState.OPEN, phase=ProjectPhase.ACTIVE),
        TrackerProject("p3", "Held", TrackerScopeState.OPEN, phase=ProjectPhase.ACTIVE),
    ]


async def test_list_initiatives_carries_direct_projects(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Initiatives carry the projects they hold directly, and completed ones are closed."""
    api.get(f"{BASE}/initiatives").respond(
        json={
            "initiatives": [
                {
                    "initiative_id": "i1",
                    "name": "Ship",
                    "status": "active",
                    "project_ids": ["p1"],
                    "rollup_project_ids": ["p1", "p9"],
                },
                {"initiative_id": "i2", "name": "Past", "status": "completed"},
            ]
        }
    )

    assert await tracker.list_initiatives() == [
        TrackerInitiative("i1", "Ship", TrackerScopeState.OPEN, frozenset({"p1"})),
        TrackerInitiative("i2", "Past", TrackerScopeState.CLOSED),
    ]


async def test_list_initiatives_reads_the_parent_initiative(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A sub-initiative carries its parent initiative's id, and a top-level one none."""
    api.get(f"{BASE}/initiatives").respond(
        json={
            "initiatives": [
                {"initiative_id": "i1", "name": "Top", "status": "active"},
                {
                    "initiative_id": "i2",
                    "name": "Sub",
                    "status": "active",
                    "parent_initiative_id": "i1",
                },
            ]
        }
    )

    initiatives = await tracker.list_initiatives()

    assert [initiative.parent_id for initiative in initiatives] == [None, "i1"]


async def test_list_initiatives_reads_the_lead_team_key(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An initiative's lead team becomes its key, and a workspace level one has none."""
    api.get(f"{BASE}/initiatives").respond(
        json={
            "initiatives": [
                {"initiative_id": "i1", "name": "Car", "status": "active", "team_id": "team-car"},
                {"initiative_id": "i2", "name": "All", "status": "active", "team_id": None},
                {"initiative_id": "i3", "name": "Gone", "status": "active", "team_id": "team-x"},
            ]
        }
    )

    initiatives = await tracker.list_initiatives()

    assert [initiative.lead_team_key for initiative in initiatives] == ["CAR", None, None]


async def test_list_initiatives_without_lead_teams_skips_the_teams_read(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """No initiative has a lead team, so the teams are not read and every key is None."""
    api.get(f"{BASE}/initiatives").respond(
        json={"initiatives": [{"initiative_id": "i1", "name": "All", "status": "active"}]}
    )
    teams = api.get(f"{BASE}/teams").respond(json={"teams": []})

    initiatives = await tracker.list_initiatives()

    assert [initiative.lead_team_key for initiative in initiatives] == [None]
    assert not teams.called


async def test_malformed_fields_are_protocol_errors(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Wrongly typed optional, list, flag and integer fields each fail at the boundary."""
    bad_bodies: list[Json] = [
        issue_json(body=7),
        issue_json(label_ids="lb-bug"),
        issue_json(label_ids=[7]),
        issue_json(in_triage="yes"),
    ]
    for body in bad_bodies:
        api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=body)
        with pytest.raises(StanduplessProtocolError):
            await tracker.get_issue(IssueKey("OMNI-1"))

    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.get(f"{BASE}/teams/team-omni/statuses").respond(
        json={"statuses": [{"id": "x", "name": "X", "category": "started", "position": "1"}]}
    )
    with pytest.raises(StanduplessProtocolError):
        await tracker.set_status(IssueKey("OMNI-1"), StatusCategory.STARTED)

    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=["not", "an", "object"])
    with pytest.raises(StanduplessProtocolError):
        await tracker.get_issue(IssueKey("OMNI-1"))


STORE = "https://store.example.test/bucket/obj-1"


def created_issue(request: httpx.Request) -> httpx.Response:
    """Echo a create-issue request back as the created issue."""
    payload = json.loads(request.content)
    body = issue_json(
        "OMNI-77",
        title=payload["title"],
        body=payload["body"],
        label_ids=payload["label_ids"],
        in_triage=payload["triage"],
        project_id=payload.get("project_id"),
    )
    return httpx.Response(201, json=body)


async def test_create_issue_files_into_triage_with_existing_labels(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A triage draft names the team, priority and the labels' ids."""
    create = api.post(f"{BASE}/issues").mock(side_effect=created_issue)
    new_label = api.post(f"{BASE}/teams/team-omni/labels")

    issue = await tracker.create_issue(
        IssueDraft(
            "OMNI",
            "Crash",
            "Body",
            labels=("bug", "bug"),
            priority=IssuePriority.HIGH,
            triage=True,
            project_id="p1",
        )
    )

    assert not new_label.called
    assert json.loads(create.calls.last.request.content) == {
        "team_id": "team-omni",
        "title": "Crash",
        "body": "Body",
        "priority": "high",
        "label_ids": ["lb-bug"],
        "triage": True,
        "project_id": "p1",
    }
    assert issue.key == "OMNI-77"
    assert issue.labels == ("bug",)
    assert issue.status.category is StatusCategory.TRIAGE
    assert issue.project_id == "p1"


async def test_create_issue_sends_the_estimate_and_the_milestone(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A draft's estimate and milestone go out with the issue."""
    create = api.post(f"{BASE}/issues").mock(side_effect=created_issue)

    await tracker.create_issue(
        IssueDraft("OMNI", "Crash", project_id="p1", estimate="M", milestone_id="ms-1")
    )

    sent = json.loads(create.calls.last.request.content)
    assert sent["estimate"] == "M"
    assert sent["project_milestone_id"] == "ms-1"


@pytest.mark.parametrize("named", ["in progress", "st-progress"])
async def test_create_issue_sends_a_named_status_as_its_id(
    api: respx.MockRouter, tracker: StanduplessTracker, named: str
) -> None:
    """A status named by its name in any case, or by its id, goes out as its id."""
    create = api.post(f"{BASE}/issues").mock(side_effect=created_issue)

    await tracker.create_issue(IssueDraft("OMNI", "Crash", status=named))

    sent = json.loads(create.calls.last.request.content)
    assert sent["status_id"] == "st-progress"
    assert sent["triage"] is False


async def test_create_issue_files_a_status_named_triage_into_triage(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """The name Triage sends the issue to the triage queue rather than a status id."""
    create = api.post(f"{BASE}/issues").mock(side_effect=created_issue)

    await tracker.create_issue(IssueDraft("OMNI", "Crash", status="triage"))

    sent = json.loads(create.calls.last.request.content)
    assert "status_id" not in sent
    assert sent["triage"] is True


async def test_create_issue_refuses_a_status_the_team_lacks(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An unknown status fails listing the visible statuses, creating nothing."""
    create = api.post(f"{BASE}/issues").mock(side_effect=created_issue)

    with pytest.raises(ValueError, match="team OMNI has no status 'Shipping'") as raised:
        await tracker.create_issue(IssueDraft("OMNI", "Crash", status="Shipping"))

    assert "Backlog, Todo, In Progress, In Review, Done" in str(raised.value)
    assert not create.called


async def test_list_milestones_reads_the_target_date(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A milestone's ISO 8601 target date is read, and a missing one is None."""
    counts = {"todo": 1, "in_progress": 0, "done": 0, "cancelled": 0, "total": 1}
    project_route(api)
    api.get(f"{BASE}/projects/p1/milestones").respond(
        json={
            "milestones": [
                {
                    "milestone_id": "ms-1",
                    "name": "Alpha",
                    "target_date": "2026-12-10",
                    "counts": counts,
                },
                {"milestone_id": "ms-2", "name": "Beta", "target_date": None, "counts": counts},
            ],
            "next_cursor": None,
        }
    )

    assert await tracker.list_milestones("p1") == [
        ProjectMilestone("ms-1", "Alpha", target_date=date(2026, 12, 10)),
        ProjectMilestone("ms-2", "Beta"),
    ]


async def test_list_milestones_refuses_a_malformed_target_date(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A target date that is not an ISO 8601 date is a protocol error."""
    counts = {"todo": 1, "in_progress": 0, "done": 0, "cancelled": 0, "total": 1}
    project_route(api)
    api.get(f"{BASE}/projects/p1/milestones").respond(
        json={
            "milestones": [
                {"milestone_id": "ms-1", "name": "Alpha", "target_date": "soon", "counts": counts}
            ],
            "next_cursor": None,
        }
    )

    with pytest.raises(StanduplessProtocolError, match="target_date"):
        await tracker.list_milestones("p1")


def milestone_counts(todo: int, in_progress: int, done: int) -> dict[str, int]:
    """Build a milestone's issue counts as the Standupless API returns them.

    Args:
        todo: Issues still to do.
        in_progress: Issues in progress.
        done: Issues done.

    Returns:
        The counts.
    """
    return {
        "todo": todo,
        "in_progress": in_progress,
        "done": done,
        "cancelled": 0,
        "total": todo + in_progress + done,
    }


def project_route(api: respx.MockRouter, fields: Json | None = None) -> respx.Route:
    """Mock reading project p1, in progress unless the fields say otherwise.

    Args:
        api: The mocked API.
        fields: Fields to replace in the project's body, if any.

    Returns:
        The project's route.
    """
    body: Json = {"project_id": "p1", "name": "Dogfood", "status": "in_progress", **(fields or {})}
    return api.get(f"{BASE}/projects/p1").respond(json=body)


async def test_list_milestones_keeps_a_milestone_with_nothing_left_open(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A milestone whose issues are all closed is not completed while its project is open."""
    project_route(api)
    api.get(f"{BASE}/projects/p1/milestones").respond(
        json={
            "milestones": [
                {"milestone_id": "ms-1", "name": "Alpha", "counts": milestone_counts(0, 0, 3)},
                {"milestone_id": "ms-2", "name": "Beta", "counts": milestone_counts(1, 1, 0)},
                {"milestone_id": "ms-3", "name": "Gamma", "counts": milestone_counts(0, 0, 0)},
            ],
            "next_cursor": None,
        }
    )

    assert await tracker.list_milestones("p1") == [
        ProjectMilestone("ms-1", "Alpha"),
        ProjectMilestone("ms-2", "Beta"),
        ProjectMilestone("ms-3", "Gamma"),
    ]


async def test_create_issue_files_into_an_open_projects_only_milestone(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An open project's only milestone, all its issues closed, still takes new issues."""
    project_route(api)
    api.get(f"{BASE}/projects/p1/milestones").respond(
        json={
            "milestones": [
                {
                    "milestone_id": "ms-dogfood",
                    "name": "Dogfood-ready",
                    "counts": milestone_counts(0, 0, 5),
                }
            ],
            "next_cursor": None,
        }
    )
    create = api.post(f"{BASE}/issues").mock(side_effect=created_issue)

    open_milestones = [m for m in await tracker.list_milestones("p1") if not m.completed]
    assert [m.milestone_id for m in open_milestones] == ["ms-dogfood"]
    await tracker.create_issue(
        IssueDraft("OMNI", "Crash", project_id="p1", milestone_id=open_milestones[0].milestone_id)
    )

    sent = json.loads(create.calls.last.request.content)
    assert sent["project_milestone_id"] == "ms-dogfood"


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "completed"},
        {"status": "canceled"},
        {"status": "in_progress", "archived_at": "2026-01-01T00:00:00+00:00"},
    ],
    ids=["completed", "canceled", "archived"],
)
async def test_list_milestones_marks_a_closed_projects_milestones_completed(
    api: respx.MockRouter, tracker: StanduplessTracker, fields: Json
) -> None:
    """A completed, canceled or archived project's milestones are all completed."""
    project_route(api, fields)
    api.get(f"{BASE}/projects/p1/milestones").respond(
        json={
            "milestones": [
                {"milestone_id": "ms-1", "name": "Alpha", "counts": milestone_counts(1, 0, 0)},
                {"milestone_id": "ms-2", "name": "Beta", "counts": milestone_counts(0, 0, 2)},
            ],
            "next_cursor": None,
        }
    )

    assert await tracker.list_milestones("p1") == [
        ProjectMilestone("ms-1", "Alpha", completed=True),
        ProjectMilestone("ms-2", "Beta", completed=True),
    ]


async def test_list_milestones_does_not_read_a_project_without_milestones(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A project with no milestones lists none and is not itself read."""
    project = project_route(api)
    api.get(f"{BASE}/projects/p1/milestones").respond(json={"milestones": [], "next_cursor": None})

    assert await tracker.list_milestones("p1") == []
    assert not project.called


async def test_list_milestones_follows_the_next_cursor(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Milestones on a later page join the first page's, in order."""
    counts = {"todo": 1, "in_progress": 0, "done": 0, "cancelled": 0, "total": 1}
    pages = [
        httpx.Response(
            200,
            json={
                "milestones": [{"milestone_id": "ms-1", "name": "Alpha", "counts": counts}],
                "next_cursor": "c2",
            },
        ),
        httpx.Response(
            200,
            json={
                "milestones": [{"milestone_id": "ms-2", "name": "Beta", "counts": counts}],
                "next_cursor": None,
            },
        ),
    ]
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        """Record the request and answer with the next page.

        Args:
            request: The request the tracker sent.

        Returns:
            The next page.
        """
        seen.append(request)
        return pages[len(seen) - 1]

    project_route(api)
    api.get(f"{BASE}/projects/p1/milestones").mock(side_effect=answer)

    assert await tracker.list_milestones("p1") == [
        ProjectMilestone("ms-1", "Alpha"),
        ProjectMilestone("ms-2", "Beta"),
    ]
    first, second = (request.url.params for request in seen)
    assert "cursor" not in first
    assert second["cursor"] == "c2"


async def test_list_milestones_raises_key_error_for_an_unknown_project(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A project the workspace lacks is a KeyError."""
    api.get(f"{BASE}/projects/nope/milestones").respond(404)

    with pytest.raises(KeyError):
        await tracker.list_milestones("nope")


async def test_create_issue_creates_a_label_the_team_lacks(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A missing label is created on the team before the issue."""
    api.post(f"{BASE}/issues").mock(side_effect=created_issue)
    new_label = api.post(f"{BASE}/teams/team-omni/labels").respond(
        201, json={"id": "lb-qa", "name": "qa-exploratory", "color": "#8b5cf6"}
    )

    issue = await tracker.create_issue(IssueDraft("OMNI", "Crash", labels=("qa-exploratory",)))

    assert json.loads(new_label.calls.last.request.content) == {
        "name": "qa-exploratory",
        "color": "#8b5cf6",
    }
    assert issue.labels == ("qa-exploratory",)
    assert issue.status.category is StatusCategory.UNSTARTED


async def test_create_issue_rereads_teams_then_refuses_an_unknown_one(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An unknown team key is a KeyError after one fresh read of the teams."""
    teams = api.get(f"{BASE}/teams").respond(
        json={"teams": [{"id": "team-omni", "key_prefix": "OMNI"}]}
    )

    with pytest.raises(KeyError):
        await tracker.create_issue(IssueDraft("NOPE", "Crash"))

    assert teams.call_count == 2


async def test_upload_attachment_signs_puts_and_commits(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """The bytes go to the presigned URL without the API key, then the upload is committed."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    ticket = api.post(f"{BASE}/attachments/uploads").respond(
        201,
        json={
            "upload_id": "up-1",
            "ticket": "signed-ticket",
            "url": STORE,
            "headers": {"Content-Type": "image/png", "Content-Length": "4"},
        },
    )
    put = api.put(STORE).respond(200)
    commit = api.post(f"{BASE}/attachments").respond(201, json={"attachment_id": "att-1"})

    url = await tracker.upload_attachment(
        IssueKey("OMNI-1"), FileUpload("shot.png", "image/png", b"\x89PNG")
    )

    assert url == f"{API}{BASE}/attachments/att-1/content"
    assert json.loads(ticket.calls.last.request.content) == {
        "issue_id": "id-OMNI-1",
        "filename": "shot.png",
        "content_type": "image/png",
        "size_bytes": 4,
    }
    stored = put.calls.last.request
    assert stored.content == b"\x89PNG"
    assert stored.headers["Content-Type"] == "image/png"
    assert "Authorization" not in stored.headers
    assert json.loads(commit.calls.last.request.content) == {
        "issue_id": "id-OMNI-1",
        "upload_id": "up-1",
        "ticket": "signed-ticket",
        "title": "shot.png",
    }


async def test_upload_attachment_reports_a_refused_put(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A storage refusal is an API error and nothing is committed."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.post(f"{BASE}/attachments/uploads").respond(
        201, json={"upload_id": "up-1", "ticket": "t", "url": STORE, "headers": {}}
    )
    api.put(STORE).respond(403)
    commit = api.post(f"{BASE}/attachments")

    with pytest.raises(StanduplessAPIError):
        await tracker.upload_attachment(
            IssueKey("OMNI-1"), FileUpload("shot.png", "image/png", b"x")
        )

    assert not commit.called


async def test_rate_limits_back_off_then_raise_once_retries_run_out(
    api: respx.MockRouter,
) -> None:
    """Retry-After seconds are honored and capped, a bare 429 doubles, and the last 429 raises."""
    sleeps: list[float] = []

    async def record(seconds: float) -> None:
        """Record a wait instead of sleeping."""
        sleeps.append(seconds)

    api.get(f"{BASE}/projects").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(429, headers={"Retry-After": "600"}),
            httpx.Response(429),
            httpx.Response(429, headers={"Retry-After": "3"}),
        ]
    )
    config = StanduplessConfig(workspace_id=WS, api_url=API)
    timing = PollTiming(sleep=record)
    async with StanduplessTracker(
        config, FixedCredentials(Secret(TOKEN)), timing=timing, rate_limit_retries=3
    ) as subject:
        with pytest.raises(StanduplessRateLimitError) as raised:
            await subject.list_projects()

    assert sleeps == [7.0, 60.0, 4.0]
    assert raised.value.retry_after == timedelta(seconds=3)


async def test_create_issue_files_a_sub_issue_under_its_parent(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A draft with a parent sends the parent's id and reads back naming its key."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    create = api.post(f"{BASE}/issues").respond(
        201, json=issue_json("OMNI-77", parent_id="id-OMNI-1")
    )
    parent = api.get(f"{BASE}/issues/id-OMNI-1").respond(json=issue_json())

    issue = await tracker.create_issue(IssueDraft("OMNI", "Part", parent=IssueKey("OMNI-1")))

    assert json.loads(create.calls.last.request.content)["parent_id"] == "id-OMNI-1"
    assert issue.parent == "OMNI-1"
    assert parent.call_count == 1


async def test_create_issue_raises_key_error_for_an_unknown_parent(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A parent the workspace lacks is a KeyError, and nothing is created."""
    api.get(f"{BASE}/issues/by-key/OMNI-9").respond(404, json={"detail": "not found"})
    create = api.post(f"{BASE}/issues")

    with pytest.raises(KeyError):
        await tracker.create_issue(IssueDraft("OMNI", "Part", parent=IssueKey("OMNI-9")))

    assert not create.called


async def test_get_issue_uses_a_listed_parent_key_without_reading_the_parent(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A parent key the API already names is taken as is."""
    api.get(f"{BASE}/issues/by-key/OMNI-2").respond(
        json=issue_json("OMNI-2", parent_id="id-OMNI-1", parent_key="OMNI-1")
    )
    parent = api.get(f"{BASE}/issues/id-OMNI-1")

    issue = await tracker.get_issue(IssueKey("OMNI-2"))

    assert issue.parent == "OMNI-1"
    assert not parent.called


async def test_get_issue_reads_no_parent_when_the_parent_is_gone(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A parent id that no longer resolves reads as no parent rather than failing."""
    api.get(f"{BASE}/issues/by-key/OMNI-2").respond(
        json=issue_json("OMNI-2", parent_id="id-OMNI-1")
    )
    api.get(f"{BASE}/issues/id-OMNI-1").respond(404, json={"detail": "not found"})

    issue = await tracker.get_issue(IssueKey("OMNI-2"))

    assert issue.parent is None


@pytest.mark.parametrize(
    "kind", [kind for kind in RelationKind if kind is not RelationKind.DUPLICATED_BY]
)
async def test_relate_issues_posts_a_link_by_id(
    api: respx.MockRouter, tracker: StanduplessTracker, kind: RelationKind
) -> None:
    """A relation is posted from the issue's id to the target's id, with its kind."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.get(f"{BASE}/issues/by-key/OMNI-2").respond(json=issue_json("OMNI-2"))
    link = api.post(f"{BASE}/issues/id-OMNI-1/links").respond(201, json={"link_id": "l1"})

    await tracker.relate_issues(IssueKey("OMNI-1"), IssueKey("OMNI-2"), kind)

    assert json.loads(link.calls.last.request.content) == {
        "type": kind.value,
        "target_issue_id": "id-OMNI-2",
    }


async def test_relate_issues_posts_duplicated_by_from_the_target_as_duplicate_of(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A `duplicated_by` relation is posted from the target as `duplicate_of` the issue."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.get(f"{BASE}/issues/by-key/OMNI-2").respond(json=issue_json("OMNI-2"))
    own = api.post(f"{BASE}/issues/id-OMNI-1/links")
    link = api.post(f"{BASE}/issues/id-OMNI-2/links").respond(201, json={"link_id": "l1"})

    await tracker.relate_issues(IssueKey("OMNI-1"), IssueKey("OMNI-2"), RelationKind.DUPLICATED_BY)

    assert json.loads(link.calls.last.request.content) == {
        "type": "duplicate_of",
        "target_issue_id": "id-OMNI-1",
    }
    assert not own.called


async def test_relate_issues_raises_key_error_for_an_unknown_target(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A target the workspace lacks is a KeyError, and nothing is linked."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    api.get(f"{BASE}/issues/by-key/OMNI-9").respond(404, json={"detail": "not found"})
    link = api.post(f"{BASE}/issues/id-OMNI-1/links")

    with pytest.raises(KeyError):
        await tracker.relate_issues(IssueKey("OMNI-1"), IssueKey("OMNI-9"), RelationKind.BLOCKS)

    assert not link.called


async def test_relate_issues_refuses_an_issue_related_to_itself(
    tracker: StanduplessTracker,
) -> None:
    """An issue cannot be related to itself, and nothing is sent."""
    with pytest.raises(ValueError, match="itself"):
        await tracker.relate_issues(IssueKey("OMNI-1"), IssueKey("OMNI-1"), RelationKind.BLOCKS)


async def test_move_to_project_sends_the_milestone(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A milestone move patches the project and the milestone together."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    route = api.patch(f"{BASE}/issues/id-OMNI-1").respond(json=issue_json(project_id="p-docs"))

    await tracker.move_to_project(IssueKey("OMNI-1"), "p-docs", milestone_id="m-1")

    assert json.loads(route.calls.last.request.read()) == {
        "project_id": "p-docs",
        "project_milestone_id": "m-1",
    }


async def test_update_issue_patches_only_the_given_fields(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An edit sends the named fields, with labels resolved to the team's ids."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    route = api.patch(f"{BASE}/issues/id-OMNI-1").respond(
        json=issue_json(title="New", label_ids=["lb-ui", "lb-bug"])
    )

    edited = await tracker.update_issue(
        IssueKey("OMNI-1"),
        title="New",
        priority=IssuePriority.HIGH,
        labels=["ui", "bug"],
        estimate="M",
    )

    assert edited.title == "New"
    assert edited.labels == ("ui", "bug")
    assert json.loads(route.calls.last.request.read()) == {
        "title": "New",
        "priority": "high",
        "label_ids": ["lb-ui", "lb-bug"],
        "estimate": "M",
    }


async def test_update_issue_with_no_fields_sends_nothing(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An edit naming no field returns the issue without patching it."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    route = api.patch(f"{BASE}/issues/id-OMNI-1")

    issue = await tracker.update_issue(IssueKey("OMNI-1"))

    assert issue.key == "OMNI-1"
    assert not route.called


async def test_update_issue_raises_key_error_for_a_missing_issue(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Editing an unknown issue is a KeyError."""
    api.get(f"{BASE}/issues/by-key/OMNI-9").respond(404, json={"detail": "not found"})

    with pytest.raises(KeyError):
        await tracker.update_issue(IssueKey("OMNI-9"), title="New")


async def test_search_issues_queries_one_team(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Search sends the trimmed query and team, and maps each result."""
    route = api.get(f"{BASE}/search").respond(
        json={
            "results": [
                {
                    "key": "OMNI-4",
                    "title": "Project search",
                    "team_id": "team-omni",
                    "status_id": "st-progress",
                },
                {
                    "key": "OMNI-7",
                    "title": "Search dedupe",
                    "team_id": "team-omni",
                    "status_id": "st-done",
                },
            ]
        }
    )

    found = await tracker.search_issues("OMNI", "  project search ")

    params = route.calls.last.request.url.params
    assert params["q"] == "project search"
    assert params["team_id"] == "team-omni"
    assert params["type"] == "issues"
    assert params["limit"] == "50"
    assert [summary.key for summary in found] == ["OMNI-4", "OMNI-7"]
    assert found[0].status == Status("In Progress", StatusCategory.STARTED)
    assert found[1].url == f"{WEB}/w/acme/issues/OMNI-7"


async def test_search_issues_skips_a_short_query(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A query under two characters finds nothing without searching."""
    route = api.get(f"{BASE}/search")

    assert list(await tracker.search_issues("OMNI", " x ")) == []
    assert not route.called


@pytest.mark.usefixtures("api")
async def test_search_issues_raises_key_error_for_an_unknown_team(
    tracker: StanduplessTracker,
) -> None:
    """Searching a team the workspace lacks is a KeyError."""
    with pytest.raises(KeyError):
        await tracker.search_issues("NOPE", "search")


@pytest.mark.parametrize("action", ["archive", "unarchive"])
async def test_archive_and_unarchive_issue_post_the_action(
    api: respx.MockRouter, tracker: StanduplessTracker, action: str
) -> None:
    """Archiving and restoring an issue post to its action endpoint by id."""
    api.get(f"{BASE}/issues/by-key/OMNI-1").respond(json=issue_json())
    route = api.post(f"{BASE}/issues/id-OMNI-1/{action}").respond(json=issue_json())

    if action == "archive":
        await tracker.archive_issue(IssueKey("OMNI-1"))
    else:
        await tracker.unarchive_issue(IssueKey("OMNI-1"))

    assert route.called


async def test_archive_issue_raises_key_error_for_a_missing_issue(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Archiving an unknown issue is a KeyError."""
    api.get(f"{BASE}/issues/by-key/OMNI-9").respond(404, json={"detail": "not found"})

    with pytest.raises(KeyError):
        await tracker.archive_issue(IssueKey("OMNI-9"))


async def test_create_project_posts_teams_status_and_initiative(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A project is created with team ids, the API's status name and its initiative."""
    route = api.post(f"{BASE}/projects").respond(
        201, json={"project_id": "p9", "name": "Roadmap", "status": "in_progress"}
    )

    project = await tracker.create_project(
        ProjectDraft(
            "Roadmap",
            ("OMNI", "CAR", "OMNI"),
            description="The plan",
            status=ProjectStatus.STARTED,
            initiative_id="i1",
        )
    )

    assert project == TrackerProject("p9", "Roadmap", TrackerScopeState.OPEN)
    assert json.loads(route.calls.last.request.read()) == {
        "team_ids": ["team-omni", "team-car"],
        "name": "Roadmap",
        "description": "The plan",
        "status": "in_progress",
        "initiative_ids": ["i1"],
    }


async def test_update_project_adds_an_initiative_to_the_held_set(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Adding an initiative patches the project's whole initiative set with the fields."""
    api.get(f"{BASE}/projects/p1").respond(
        json={"project_id": "p1", "name": "Old", "status": "planned", "initiative_ids": ["i0"]}
    )
    route = api.patch(f"{BASE}/projects/p1").respond(
        json={"project_id": "p1", "name": "New", "status": "canceled"}
    )

    project = await tracker.update_project(
        "p1", name="New", status=ProjectStatus.CANCELLED, initiative_id="i1"
    )

    assert project == TrackerProject(
        "p1", "New", TrackerScopeState.CLOSED, phase=ProjectPhase.CANCELED
    )
    assert json.loads(route.calls.last.request.read()) == {
        "name": "New",
        "status": "canceled",
        "initiative_ids": ["i0", "i1"],
    }


async def test_update_project_skips_a_held_initiative(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An initiative the project is in already, with no other field, sends no patch."""
    api.get(f"{BASE}/projects/p1").respond(
        json={"project_id": "p1", "name": "Old", "status": "planned", "initiative_ids": ["i1"]}
    )
    route = api.patch(f"{BASE}/projects/p1")

    project = await tracker.update_project("p1", initiative_id="i1")

    assert project == TrackerProject("p1", "Old", TrackerScopeState.OPEN)
    assert not route.called


async def test_update_project_patches_the_description(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A description edit patches only the description, without reading first."""
    read = api.get(f"{BASE}/projects/p1")
    route = api.patch(f"{BASE}/projects/p1").respond(
        json={"project_id": "p1", "name": "Old", "status": "planned"}
    )

    await tracker.update_project("p1", description="New body")

    assert not read.called
    assert json.loads(route.calls.last.request.read()) == {"description": "New body"}


@pytest.mark.parametrize("action", ["archive", "unarchive"])
async def test_archive_and_unarchive_project_post_the_action(
    api: respx.MockRouter, tracker: StanduplessTracker, action: str
) -> None:
    """Archiving and restoring a project post to its action endpoint."""
    route = api.post(f"{BASE}/projects/p1/{action}").respond(
        json={"project_id": "p1", "name": "Old", "status": "planned"}
    )

    if action == "archive":
        await tracker.archive_project("p1")
    else:
        await tracker.unarchive_project("p1")

    assert route.called


async def test_archive_project_raises_key_error_for_a_missing_project(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Archiving an unknown project is a KeyError."""
    api.post(f"{BASE}/projects/p9/archive").respond(404, json={"detail": "not found"})

    with pytest.raises(KeyError):
        await tracker.archive_project("p9")


async def test_create_initiative_posts_name_and_description(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An initiative is created with its name and description."""
    route = api.post(f"{BASE}/initiatives").respond(
        201, json={"initiative_id": "i9", "name": "Growth", "status": "planned"}
    )

    initiative = await tracker.create_initiative("Growth", description="More users")

    assert initiative == TrackerInitiative("i9", "Growth", TrackerScopeState.OPEN)
    assert json.loads(route.calls.last.request.read()) == {
        "name": "Growth",
        "description": "More users",
    }


async def test_create_initiative_sends_the_lead_team_id(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A lead team key is sent as its team id, and the initiative reads back led by it."""
    route = api.post(f"{BASE}/initiatives").respond(
        201,
        json={"initiative_id": "i9", "name": "Cars", "status": "planned", "team_id": "team-car"},
    )

    initiative = await tracker.create_initiative("Cars", lead_team_key="CAR")

    assert initiative.lead_team_key == "CAR"
    assert json.loads(route.calls.last.request.read()) == {
        "name": "Cars",
        "description": "",
        "team_id": "team-car",
    }


async def test_set_initiative_lead_team_patches_the_team_id(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """Setting a lead team patches the initiative's team id."""
    route = api.patch(f"{BASE}/initiatives/i9").respond(
        json={"initiative_id": "i9", "name": "Cars", "status": "active", "team_id": "team-car"}
    )

    initiative = await tracker.set_initiative_lead_team("i9", "CAR")

    assert initiative.lead_team_key == "CAR"
    assert json.loads(route.calls.last.request.read()) == {"team_id": "team-car"}


async def test_set_initiative_lead_team_clears_to_workspace_level(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """No lead team patches a null team id, making it a workspace level initiative."""
    route = api.patch(f"{BASE}/initiatives/i9").respond(
        json={"initiative_id": "i9", "name": "Cars", "status": "active", "team_id": None}
    )

    initiative = await tracker.set_initiative_lead_team("i9", None)

    assert initiative.lead_team_key is None
    assert json.loads(route.calls.last.request.read()) == {"team_id": None}


async def test_set_initiative_lead_team_of_a_missing_initiative_is_a_key_error(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An initiative the workspace does not have is a KeyError."""
    api.patch(f"{BASE}/initiatives/i404").respond(404, json={"detail": "not found"})

    with pytest.raises(KeyError):
        await tracker.set_initiative_lead_team("i404", None)


async def test_create_initiative_refuses_a_blank_name(tracker: StanduplessTracker) -> None:
    """A blank initiative name fails before any request."""
    with pytest.raises(ValueError, match="name"):
        await tracker.create_initiative(" ")
