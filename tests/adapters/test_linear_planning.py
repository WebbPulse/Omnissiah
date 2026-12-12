"""Tests for the planning methods of `LinearTracker` against scripted GraphQL replies."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import httpx
import pytest
import respx

from omnissiah.adapters.linear import LINEAR_API_URL, LinearClient, LinearTracker
from omnissiah.adapters.linear.parse import as_object, field_object, field_str
from omnissiah.core.models import (
    IssueKey,
    IssuePriority,
    ProjectDraft,
    ProjectStatus,
    Secret,
    StatusCategory,
)
from omnissiah.core.registry import TrackerScopeState

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

pytestmark = [pytest.mark.anyio, pytest.mark.component]

TOKEN = "lin_oauth_test_token_value"  # noqa: S105

type Json = dict[str, object]


def _issue_node(key: str, **overrides: object) -> Json:
    """Build an issue node as Linear returns it from a write."""
    node: Json = {
        "id": f"uuid-{key}",
        "identifier": key,
        "title": f"Title of {key}",
        "description": None,
        "url": f"https://linear.app/acme/issue/{key}",
        "state": {"name": "Todo", "type": "unstarted"},
        "assignee": None,
        "delegate": None,
        "labels": {"nodes": []},
        "project": None,
        "parent": None,
        "updatedAt": "2026-12-10T02:21:01.000Z",
    }
    node.update(overrides)
    return node


def _project_node(project_id: str, name: str, status: str = "backlog") -> Json:
    """Build a project node with its status type."""
    return {"id": project_id, "name": name, "archivedAt": None, "status": {"type": status}}


STATUSES: Json = {
    "data": {
        "projectStatuses": {
            "nodes": [
                {"id": "ps-started-2", "type": "started", "position": 2.0},
                {"id": "ps-backlog", "type": "backlog", "position": 0.0},
                {"id": "ps-started-1", "type": "started", "position": 1.0},
                {"id": "ps-done", "type": "completed", "position": 3.0},
            ],
        },
    },
}
TEAMS: Json = {
    "data": {
        "teams": {"nodes": [{"id": "team-eng", "key": "ENG"}, {"id": "team-ops", "key": "OPS"}]},
    },
}
SUCCESS: Json = {"success": True}


@dataclass
class ScriptedLinear:
    """Answers each GraphQL operation with a scripted reply and records every call."""

    replies: dict[str, Json] = field(default_factory=dict[str, Json])
    calls: list[tuple[str, Mapping[str, object]]] = field(
        default_factory=list["tuple[str, Mapping[str, object]]"]
    )

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one GraphQL request from the script."""
        payload = as_object(json.loads(request.content), "payload")
        operation = field_str(payload, "operationName")
        self.calls.append((operation, field_object(payload, "variables")))
        return httpx.Response(200, json=self.replies[operation])

    def operations(self) -> list[str]:
        """List the operation names called, in order."""
        return [operation for operation, _ in self.calls]

    def variables(self, operation: str) -> Mapping[str, object]:
        """Return the variables of the last call to an operation."""
        return next(variables for name, variables in reversed(self.calls) if name == operation)


@pytest.fixture
def linear() -> Iterator[ScriptedLinear]:
    """Serve scripted replies at the GraphQL endpoint."""
    fake = ScriptedLinear()
    with respx.mock(assert_all_called=False) as router:
        router.post(LINEAR_API_URL).mock(side_effect=fake.handle)
        yield fake


@pytest.fixture
def tracker() -> LinearTracker:
    """Make a tracker whose client never sleeps."""

    async def skip(_: float) -> None:
        """Skip a retry delay."""

    return LinearTracker(LinearClient(Secret(TOKEN), http=httpx.AsyncClient(), sleep=skip))


def _updated(key: str, **overrides: object) -> Json:
    """Build an `issueUpdate` reply."""
    return {"data": {"issueUpdate": {"success": True, "issue": _issue_node(key, **overrides)}}}


async def test_move_to_project_sends_the_milestone(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """A milestone move sets the project and the milestone in one update."""
    linear.replies["IssueId"] = {"data": {"issue": {"id": "uuid-ENG-1"}}}
    linear.replies["IssueUpdate"] = _updated("ENG-1", project={"id": "p1"})
    moved = await tracker.move_to_project(IssueKey("ENG-1"), "p1", milestone_id="m1")
    assert moved.project_id == "p1"
    assert linear.variables("IssueUpdate") == {
        "id": "uuid-ENG-1",
        "input": {"projectId": "p1", "projectMilestoneId": "m1"},
    }


async def test_move_to_project_without_a_milestone_omits_it(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """A plain move leaves the milestone out of the update."""
    linear.replies["IssueId"] = {"data": {"issue": {"id": "uuid-ENG-1"}}}
    linear.replies["IssueUpdate"] = _updated("ENG-1", project={"id": "p1"})
    await tracker.move_to_project(IssueKey("ENG-1"), "p1")
    assert linear.variables("IssueUpdate")["input"] == {"projectId": "p1"}


async def test_update_issue_sends_only_the_given_fields(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """Title, body, priority and a T-shirt estimate map onto Linear's input."""
    linear.replies["IssueId"] = {"data": {"issue": {"id": "uuid-ENG-1"}}}
    linear.replies["IssueUpdate"] = _updated("ENG-1", title="New", description="Body")
    edited = await tracker.update_issue(
        IssueKey("ENG-1"), title="New", body="Body", priority=IssuePriority.HIGH, estimate="l"
    )
    assert edited.title == "New"
    assert edited.body == "Body"
    assert linear.variables("IssueUpdate")["input"] == {
        "estimate": 5,
        "title": "New",
        "description": "Body",
        "priority": 2,
    }


async def test_update_issue_resolves_labels_preferring_the_team(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """Labels resolve to the team's label over a workspace one and replace the set."""
    linear.replies["IssueForEdit"] = {
        "data": {
            "issue": {"id": "uuid-ENG-1", "team": {"id": "team-eng"}},
            "issueLabels": {
                "nodes": [
                    {"id": "lb-bug-ws", "name": "bug", "team": None},
                    {"id": "lb-bug", "name": "bug", "team": {"id": "team-eng"}},
                    {"id": "lb-ui", "name": "ui", "team": None},
                ]
            },
        }
    }
    linear.replies["IssueUpdate"] = _updated(
        "ENG-1", labels={"nodes": [{"name": "bug"}, {"name": "ui"}]}
    )
    edited = await tracker.update_issue(
        IssueKey("ENG-1"), labels=["bug", "ui", "bug"], estimate="3"
    )
    assert edited.labels == ("bug", "ui")
    assert linear.variables("IssueForEdit") == {"id": "ENG-1", "labels": ["bug", "ui"]}
    assert linear.variables("IssueUpdate") == {
        "id": "uuid-ENG-1",
        "input": {"estimate": 3, "labelIds": ["lb-bug", "lb-ui"]},
    }


async def test_update_issue_rejects_an_unknown_estimate(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """An estimate that is neither points nor a T-shirt size fails before any request."""
    with pytest.raises(ValueError, match="T-shirt"):
        await tracker.update_issue(IssueKey("ENG-1"), estimate="huge")
    assert linear.calls == []


async def test_update_issue_with_no_fields_reads_the_issue(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """An edit naming no field sends no mutation."""
    linear.replies["Issue"] = {"data": {"issue": _issue_node("ENG-1")}}
    issue = await tracker.update_issue(IssueKey("ENG-1"))
    assert issue.key == "ENG-1"
    assert linear.operations() == ["Issue"]


async def test_update_issue_missing_issue_with_labels(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """A label edit of a missing issue raises KeyError."""
    linear.replies["IssueForEdit"] = {"data": {"issue": None, "issueLabels": {"nodes": []}}}
    with pytest.raises(KeyError):
        await tracker.update_issue(IssueKey("ENG-9"), labels=["bug"])


async def test_search_issues_filters_by_team_and_maps_results(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """Search sends the trimmed term and team filter and maps each result."""
    linear.replies["TeamsByKey"] = TEAMS
    linear.replies["SearchIssues"] = {
        "data": {
            "searchIssues": {
                "nodes": [
                    {
                        "identifier": "ENG-4",
                        "title": "Project search",
                        "url": "https://linear.app/acme/issue/ENG-4",
                        "state": {"name": "In Progress", "type": "started"},
                    },
                    {
                        "identifier": "ENG-7",
                        "title": "Search dedupe",
                        "url": None,
                        "state": {"name": "Done", "type": "completed"},
                    },
                ]
            }
        }
    }
    found = await tracker.search_issues("ENG", "  project search ")
    assert linear.variables("TeamsByKey") == {"keys": ["ENG"]}
    assert linear.variables("SearchIssues") == {
        "term": "project search",
        "filter": {"team": {"id": {"eq": "team-eng"}}},
    }
    assert [summary.key for summary in found] == ["ENG-4", "ENG-7"]
    assert found[0].status.category is StatusCategory.STARTED
    assert found[0].url == "https://linear.app/acme/issue/ENG-4"
    assert found[1].url == ""


async def test_search_issues_short_query_skips_the_search(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """A query under two characters returns nothing without searching."""
    linear.replies["TeamsByKey"] = TEAMS
    assert list(await tracker.search_issues("ENG", " x ")) == []
    assert linear.operations() == ["TeamsByKey"]


async def test_search_issues_unknown_team(linear: ScriptedLinear, tracker: LinearTracker) -> None:
    """Searching a team Linear lacks raises KeyError."""
    linear.replies["TeamsByKey"] = TEAMS
    with pytest.raises(KeyError):
        await tracker.search_issues("NOPE", "search")


async def test_archive_issue_sends_the_mutation(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """Archiving an unarchived issue sends `issueArchive` by UUID."""
    linear.replies["IssueArchived"] = {"data": {"issue": {"id": "uuid-ENG-1", "archivedAt": None}}}
    linear.replies["IssueArchive"] = {"data": {"issueArchive": SUCCESS}}
    await tracker.archive_issue(IssueKey("ENG-1"))
    assert linear.operations() == ["IssueArchived", "IssueArchive"]
    assert linear.variables("IssueArchive") == {"id": "uuid-ENG-1"}


async def test_archive_issue_skips_an_archived_issue(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """Archiving an archived issue sends no mutation."""
    linear.replies["IssueArchived"] = {
        "data": {"issue": {"id": "uuid-ENG-1", "archivedAt": "2026-12-01T00:00:00.000Z"}}
    }
    await tracker.archive_issue(IssueKey("ENG-1"))
    assert linear.operations() == ["IssueArchived"]


async def test_unarchive_issue_sends_the_mutation(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """Restoring an archived issue sends `issueUnarchive`."""
    linear.replies["IssueArchived"] = {
        "data": {"issue": {"id": "uuid-ENG-1", "archivedAt": "2026-12-01T00:00:00.000Z"}}
    }
    linear.replies["IssueUnarchive"] = {"data": {"issueUnarchive": SUCCESS}}
    await tracker.unarchive_issue(IssueKey("ENG-1"))
    assert linear.operations() == ["IssueArchived", "IssueUnarchive"]


async def test_archive_issue_missing(linear: ScriptedLinear, tracker: LinearTracker) -> None:
    """Archiving a missing issue raises KeyError."""
    linear.replies["IssueArchived"] = {"data": {"issue": None}}
    with pytest.raises(KeyError):
        await tracker.archive_issue(IssueKey("ENG-9"))


async def test_archive_and_unarchive_project(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """Project archive and restore read the project first and skip a no-op."""
    linear.replies["ProjectArchived"] = {"data": {"project": {"id": "p1", "archivedAt": None}}}
    linear.replies["ProjectArchive"] = {"data": {"projectArchive": SUCCESS}}
    await tracker.archive_project("p1")
    await tracker.unarchive_project("p1")
    assert linear.operations() == ["ProjectArchived", "ProjectArchive", "ProjectArchived"]


async def test_unarchive_project_sends_the_mutation(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """Restoring an archived project sends `projectUnarchive`."""
    linear.replies["ProjectArchived"] = {
        "data": {"project": {"id": "p1", "archivedAt": "2026-12-01T00:00:00.000Z"}}
    }
    linear.replies["ProjectUnarchive"] = {"data": {"projectUnarchive": SUCCESS}}
    await tracker.unarchive_project("p1")
    assert linear.variables("ProjectUnarchive") == {"id": "p1"}


async def test_create_project_sends_status_content_and_links(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """A project is created with the lowest status of its type and joins its initiative."""
    linear.replies["TeamsByKey"] = TEAMS
    linear.replies["InitiativeId"] = {"data": {"initiative": {"id": "i1"}}}
    linear.replies["ProjectStatuses"] = STATUSES
    linear.replies["ProjectCreate"] = {
        "data": {
            "projectCreate": {"success": True, "project": _project_node("p9", "Roadmap", "started")}
        }
    }
    linear.replies["InitiativeToProjectCreate"] = {"data": {"initiativeToProjectCreate": SUCCESS}}
    project = await tracker.create_project(
        ProjectDraft(
            "Roadmap",
            ("ENG", "OPS", "ENG"),
            description="The plan",
            status=ProjectStatus.STARTED,
            initiative_id="i1",
        )
    )
    assert project.project_id == "p9"
    assert project.state is TrackerScopeState.OPEN
    assert linear.variables("ProjectCreate") == {
        "input": {
            "name": "Roadmap",
            "teamIds": ["team-eng", "team-ops"],
            "content": "The plan",
            "statusId": "ps-started-1",
        }
    }
    assert linear.variables("InitiativeToProjectCreate") == {
        "input": {"initiativeId": "i1", "projectId": "p9"}
    }


async def test_create_project_missing_initiative(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """A draft naming a missing initiative raises KeyError before creating anything."""
    linear.replies["TeamsByKey"] = TEAMS
    linear.replies["InitiativeId"] = {"data": {"initiative": None}}
    with pytest.raises(KeyError):
        await tracker.create_project(ProjectDraft("Roadmap", ("ENG",), initiative_id="i9"))
    assert "ProjectCreate" not in linear.operations()


async def test_create_project_status_the_workspace_lacks(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """A stage with no matching workspace status raises ValueError."""
    linear.replies["TeamsByKey"] = TEAMS
    linear.replies["ProjectStatuses"] = STATUSES
    with pytest.raises(ValueError, match="paused"):
        await tracker.create_project(ProjectDraft("Roadmap", ("ENG",), status=ProjectStatus.PAUSED))


async def test_update_project_links_once_and_sends_fields(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """An update links a new initiative and maps name, content and status."""
    linear.replies["ProjectInitiatives"] = {
        "data": {"project": {"id": "p1", "initiatives": {"nodes": [{"id": "i0"}]}}}
    }
    linear.replies["InitiativeToProjectCreate"] = {"data": {"initiativeToProjectCreate": SUCCESS}}
    linear.replies["ProjectStatuses"] = STATUSES
    linear.replies["ProjectUpdate"] = {
        "data": {
            "projectUpdate": {"success": True, "project": _project_node("p1", "New", "completed")}
        }
    }
    project = await tracker.update_project(
        "p1", name="New", description="Body", status=ProjectStatus.COMPLETED, initiative_id="i1"
    )
    assert project.state is TrackerScopeState.CLOSED
    assert linear.variables("InitiativeToProjectCreate") == {
        "input": {"initiativeId": "i1", "projectId": "p1"}
    }
    assert linear.variables("ProjectUpdate") == {
        "id": "p1",
        "input": {"name": "New", "content": "Body", "statusId": "ps-done"},
    }


async def test_update_project_skips_a_linked_initiative(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """An initiative the project is already in is not linked again, and no fields reads."""
    linear.replies["ProjectInitiatives"] = {
        "data": {"project": {"id": "p1", "initiatives": {"nodes": [{"id": "i1"}]}}}
    }
    linear.replies["Project"] = {"data": {"project": _project_node("p1", "Planning")}}
    project = await tracker.update_project("p1", initiative_id="i1")
    assert project.name == "Planning"
    assert linear.operations() == ["ProjectInitiatives", "Project"]


async def test_update_project_missing(linear: ScriptedLinear, tracker: LinearTracker) -> None:
    """Updating a missing project raises KeyError."""
    linear.replies["Project"] = {"data": {"project": None}}
    with pytest.raises(KeyError):
        await tracker.update_project("p9")


async def test_create_initiative_sends_content(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """An initiative is created with its description as content."""
    linear.replies["InitiativeCreate"] = {
        "data": {
            "initiativeCreate": {
                "success": True,
                "initiative": {
                    "id": "i9",
                    "name": "Growth",
                    "archivedAt": None,
                    "status": "Planned",
                },
            }
        }
    }
    initiative = await tracker.create_initiative("Growth", description="More users")
    assert initiative.initiative_id == "i9"
    assert initiative.state is TrackerScopeState.OPEN
    assert linear.variables("InitiativeCreate") == {
        "input": {"name": "Growth", "content": "More users"}
    }


async def test_create_initiative_rejects_a_blank_name(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """A blank initiative name fails before any request."""
    with pytest.raises(ValueError, match="name"):
        await tracker.create_initiative(" ")
    assert linear.calls == []


def _initiative_reply(mutation: str, lead: str | None, project_ids: list[str]) -> Json:
    """Script a Linear initiative mutation's reply.

    Args:
        mutation: The mutation's field name.
        lead: The lead team's key, or None for a workspace initiative.
        project_ids: The initiative's projects.

    Returns:
        The reply.
    """
    return {
        "data": {
            mutation: {
                "success": True,
                "initiative": {
                    "id": "i9",
                    "name": "Growth",
                    "archivedAt": None,
                    "status": "Active",
                    "leadTeam": None if lead is None else {"key": lead},
                    "projects": {
                        "nodes": [{"id": project_id} for project_id in project_ids],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    },
                },
            }
        }
    }


async def test_create_initiative_sends_the_lead_team(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """A lead team key is resolved and sent as leadTeamId, and reads back on the initiative."""
    linear.replies["TeamsByKey"] = TEAMS
    linear.replies["InitiativeCreate"] = _initiative_reply("initiativeCreate", "ENG", [])
    initiative = await tracker.create_initiative("Growth", lead_team_key="ENG")
    assert initiative.lead_team_key == "ENG"
    assert linear.variables("InitiativeCreate") == {
        "input": {"name": "Growth", "content": "", "leadTeamId": "team-eng"}
    }


async def test_create_initiative_refuses_an_unknown_lead_team(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """A lead team Linear does not have is a KeyError, and nothing is created."""
    linear.replies["TeamsByKey"] = TEAMS
    with pytest.raises(KeyError):
        await tracker.create_initiative("Growth", lead_team_key="NOPE")
    assert "InitiativeCreate" not in linear.operations()


async def test_set_initiative_lead_team_sends_the_team(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """Setting a lead team updates leadTeamId and returns the initiative with its projects."""
    linear.replies["TeamsByKey"] = TEAMS
    linear.replies["InitiativeLeadTeamUpdate"] = _initiative_reply(
        "initiativeUpdate", "OPS", ["p1"]
    )
    initiative = await tracker.set_initiative_lead_team("i9", "OPS")
    assert initiative.lead_team_key == "OPS"
    assert initiative.project_ids == frozenset({"p1"})
    assert linear.variables("InitiativeLeadTeamUpdate") == {
        "id": "i9",
        "input": {"leadTeamId": "team-ops"},
    }


async def test_set_initiative_lead_team_clears_to_a_workspace_initiative(
    linear: ScriptedLinear, tracker: LinearTracker
) -> None:
    """No lead team sends a null leadTeamId without looking up any team."""
    linear.replies["InitiativeLeadTeamUpdate"] = _initiative_reply("initiativeUpdate", None, [])
    initiative = await tracker.set_initiative_lead_team("i9", None)
    assert initiative.lead_team_key is None
    assert linear.operations() == ["InitiativeLeadTeamUpdate"]
    assert linear.variables("InitiativeLeadTeamUpdate") == {
        "id": "i9",
        "input": {"leadTeamId": None},
    }
