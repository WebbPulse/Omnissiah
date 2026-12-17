"""Tests for `LinearTracker` against an in-memory Linear GraphQL server served by respx."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, cast

import httpx
import pytest
import respx

from omnissiah.adapters.linear import (
    LINEAR_API_URL,
    LinearClient,
    LinearError,
    LinearRateLimitedError,
    LinearTokenKind,
    LinearTracker,
)
from omnissiah.adapters.linear.parse import as_object, field_object, field_str
from omnissiah.core.models import (
    ActivityKind,
    Actor,
    ActorKind,
    AgentActivity,
    AgentSessionRef,
    Document,
    FileUpload,
    IssueDraft,
    IssueKey,
    IssuePriority,
    PlanStep,
    PlanStepStatus,
    ProjectMilestone,
    RelationKind,
    Scope,
    Secret,
    SessionLink,
    StatusCategory,
    TrackerCapability,
)
from omnissiah.core.registry import TrackerScopeState
from omnissiah.core.team_scopes import ProjectPhase

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from omnissiah.core.interfaces import Tracker

pytestmark = [pytest.mark.anyio, pytest.mark.component]

TOKEN = "lin_oauth_test_token_value"  # noqa: S105
APP_ID = "app-user-1"
PAGE = 2
STORE_URL = "https://uploads.example.test/signed"
ASSET_URL = "https://uploads.example.test/assets"
STAMPED_FROM = datetime(2026, 12, 10, 2, 21, tzinfo=UTC)

type Json = dict[str, object]
type Handler = Callable[[Mapping[str, object]], Json]


def _user(user_id: str, name: str, *, app: bool = False) -> Json:
    """Build a Linear user node."""
    return {"id": user_id, "displayName": name, "app": app}


def _page(nodes: list[Json], after: object) -> Json:
    """Slice a connection page of `PAGE` nodes after an index cursor."""
    start = int(after) if isinstance(after, str) else 0
    end = start + PAGE
    return {
        "nodes": nodes[start:end],
        "pageInfo": {"hasNextPage": end < len(nodes), "endCursor": str(end)},
    }


def _not_found(entity: str) -> Json:
    """Build Linear's error body for a missing entity."""
    return {
        "errors": [
            {"message": f"Entity not found: {entity}", "extensions": {"code": "INPUT_ERROR"}}
        ],
        "data": None,
    }


def _project_refs(initiative: Json) -> list[Json]:
    """List an initiative's project references as `{id}` nodes."""
    project_ids = initiative["project_ids"]
    assert isinstance(project_ids, list)
    refs: list[Json] = []
    for project_id in cast("list[object]", project_ids):
        assert isinstance(project_id, str)
        refs.append({"id": project_id})
    return refs


@dataclass
class FakeLinear:
    """An in-memory Linear workspace that answers the adapter's GraphQL operations."""

    issues: dict[str, Json] = field(default_factory=dict[str, Json])
    comments: dict[str, list[Json]] = field(default_factory=dict[str, list[Json]])
    states: list[Json] = field(default_factory=list[Json])
    attachments: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    sessions: list[Json] = field(default_factory=list[Json])
    activities: dict[str, list[Json]] = field(default_factory=dict[str, list[Json]])
    session_updates: dict[str, list[Json]] = field(default_factory=dict[str, list[Json]])
    projects: list[Json] = field(default_factory=list[Json])
    initiatives: list[Json] = field(default_factory=list[Json])
    documents: dict[str, list[Json]] = field(default_factory=dict[str, list[Json]])
    milestones: dict[str, list[Json]] = field(default_factory=dict[str, list[Json]])
    requests: list[httpx.Request] = field(default_factory=list[httpx.Request])
    operations: list[str] = field(default_factory=list[str])
    variables: list[Mapping[str, object]] = field(default_factory=list["Mapping[str, object]"])
    queued: list[httpx.Response] = field(default_factory=list[httpx.Response])
    teams: list[Json] = field(default_factory=list[Json])
    labels: list[Json] = field(default_factory=list[Json])
    stored: list[httpx.Request] = field(default_factory=list[httpx.Request])
    store_status: int = 200
    file_attachments: dict[str, list[Json]] = field(default_factory=dict[str, list[Json]])
    stale_reads: dict[str, list[Json]] = field(default_factory=dict[str, list[Json]])
    stale_comments: dict[str, list[Json]] = field(default_factory=dict[str, list[Json]])
    lagging: bool = False
    ticks: int = 0
    relations: list[tuple[str, str, str]] = field(default_factory=list[tuple[str, str, str]])
    unread_relations: set[tuple[str, str, str]] = field(default_factory=set[tuple[str, str, str]])

    def stamp(self) -> str:
        """Return the next `updatedAt`, one second after the last, as Linear formats it."""
        self.ticks += 1
        moment = STAMPED_FROM + timedelta(seconds=self.ticks)
        return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def touch(self, issue: Json) -> None:
        """Stamp an issue as just updated, keeping its old version readable if Linear lags."""
        if self.lagging:
            self.stale_reads.setdefault(str(issue["identifier"]), []).append(dict(issue))
        issue["updatedAt"] = self.stamp()

    def add_issue(self, key: str, **overrides: object) -> Json:
        """Store an issue with sensible defaults."""
        issue: Json = {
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
            "projectMilestone": None,
            "estimate": None,
            "parent": None,
            "updatedAt": self.stamp(),
            "team_key": key.rpartition("-")[0],
        }
        issue.update(overrides)
        self.issues[key] = issue
        self.comments.setdefault(key, [])
        self.attachments.setdefault(key, [])
        return issue

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one GraphQL request."""
        self.requests.append(request)
        if self.queued:
            return self.queued.pop(0)
        payload = as_object(json.loads(request.content), "payload")
        operation = field_str(payload, "operationName")
        variables = field_object(payload, "variables")
        self.operations.append(operation)
        self.variables.append(variables)
        handler: Handler = getattr(self, f"_op_{operation}")
        return httpx.Response(200, json=handler(variables))

    def _issue_for(self, variables: Mapping[str, object]) -> Json | None:
        """Find the issue an operation names by identifier or UUID."""
        wanted = variables.get("id")
        for key, issue in self.issues.items():
            if wanted in {key, issue["id"]}:
                return issue
        return None

    def _public(self, issue: Json) -> Json:
        """Strip fake-only fields from an issue node."""
        return {name: value for name, value in issue.items() if name != "team_key"}

    def _op_Viewer(self, _: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `viewer`."""
        return {"data": {"viewer": _user(APP_ID, "Omnissiah", app=True)}}

    def _op_Issue(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `issue`, serving a version from before a lagging write first."""
        issue = self._issue_for(variables)
        if issue is None:
            return _not_found("Issue")
        stale = self.stale_reads.get(str(issue["identifier"]))
        served = stale.pop(0) if stale else issue
        return {"data": {"issue": self._public(served)}}

    def _op_IssueId(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `issue { id }`."""
        issue = self._issue_for(variables)
        return _not_found("Issue") if issue is None else {"data": {"issue": {"id": issue["id"]}}}

    def _op_Issues(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `issues`, honoring the team filter."""
        issue_filter = field_object(variables, "filter")
        team = issue_filter.get("team")
        teams = json.dumps(team) if team is not None else ""
        matching = [
            self._public(issue)
            for issue in self.issues.values()
            if not teams or f'"{issue["team_key"]}"' in teams
        ]
        return {"data": {"issues": _page(matching, variables.get("after"))}}

    def _op_IssueComments(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `issue { comments }`, serving a comment from before a lagging edit first."""
        issue = self._issue_for(variables)
        if issue is None:
            return {"data": {"issue": None}}
        key = field_str(issue, "identifier")
        served = [self._served_comment(comment) for comment in self.comments[key]]
        page = _page(served, variables.get("after"))
        return {"data": {"issue": {"identifier": key, "comments": page}}}

    def _op_CommentCreate(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `commentCreate`."""
        comment_input = field_object(variables, "input")
        issue = self._issue_for({"id": comment_input.get("issueId")})
        if issue is None:
            return _not_found("Issue")
        parent_id = comment_input.get("parentId")
        key = field_str(issue, "identifier")
        comment: Json = {
            "id": f"comment-{len(self.comments[key]) + 1}",
            "body": comment_input["body"],
            "createdAt": "2026-12-08T12:00:00.000Z",
            "updatedAt": self.stamp(),
            "parent": None if parent_id is None else {"id": parent_id},
            "user": _user(APP_ID, "Omnissiah", app=True),
            "botActor": None,
            "externalUser": None,
        }
        self.comments[key].append(comment)
        return {"data": {"commentCreate": {"success": True, "comment": comment}}}

    def _op_CommentUpdate(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `commentUpdate`, rewriting the body of a stored comment."""
        wanted = variables.get("id")
        for comments in self.comments.values():
            for comment in comments:
                if comment["id"] == wanted:
                    if self.lagging:
                        self.stale_comments.setdefault(str(wanted), []).append(dict(comment))
                    comment["body"] = field_object(variables, "input")["body"]
                    comment["updatedAt"] = self.stamp()
                    return {"data": {"commentUpdate": {"success": True, "comment": comment}}}
        return _not_found("Comment")

    def _served_comment(self, comment: Json) -> Json:
        """Return the version of a comment a listing serves, the pre-edit one if Linear lags.

        Args:
            comment: The stored comment.

        Returns:
            The oldest unserved pre-edit version, or the comment itself.
        """
        stale = self.stale_comments.get(str(comment["id"]))
        return stale.pop(0) if stale else comment

    def _op_TeamStates(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `issue { team { states } }`."""
        issue = self._issue_for(variables)
        if issue is None:
            return {"data": {"issue": None}}
        team = {"states": {"nodes": self.states}}
        return {"data": {"issue": {"id": issue["id"], "team": team}}}

    def _op_IssueUpdate(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `issueUpdate` for a state or project change."""
        issue = self._issue_for(variables)
        if issue is None:
            return _not_found("Issue")
        update = field_object(variables, "input")
        self.touch(issue)
        if "projectId" in update:
            issue["project"] = {"id": field_str(update, "projectId")}
        else:
            state_id = field_str(update, "stateId")
            state = next(state for state in self.states if state["id"] == state_id)
            issue["state"] = {"name": state["name"], "type": state["type"]}
        return {"data": {"issueUpdate": {"success": True, "issue": self._public(issue)}}}

    def _op_IssueAttachments(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `issue { attachments(filter: url) }`."""
        issue = self._issue_for(variables)
        if issue is None:
            return {"data": {"issue": None}}
        urls = self.attachments[field_str(issue, "identifier")]
        nodes = [{"id": f"att-{url}"} for url in urls if url == variables.get("url")]
        return {"data": {"issue": {"id": issue["id"], "attachments": {"nodes": nodes}}}}

    def _op_IssueRelations(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `issue { relations inverseRelations }`, leaving out lagging relations."""
        issue = self._issue_for(variables)
        if issue is None:
            return {"data": {"issue": None}}
        own = issue["id"]
        readable = [
            relation for relation in self.relations if relation not in self.unread_relations
        ]
        outgoing = [
            {"type": kind, "relatedIssue": {"id": related}}
            for source, related, kind in readable
            if source == own
        ]
        incoming = [
            {"type": kind, "issue": {"id": source}}
            for source, related, kind in readable
            if related == own
        ]
        return {
            "data": {
                "issue": {
                    "id": own,
                    "relations": {"nodes": outgoing},
                    "inverseRelations": {"nodes": incoming},
                }
            }
        }

    def _op_IssueRelationCreate(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `issueRelationCreate`, storing the relation once per call.

        While Linear lags, the new relation is stored but left out of relation reads.
        """
        relation = field_object(variables, "input")
        created = (
            field_str(relation, "issueId"),
            field_str(relation, "relatedIssueId"),
            field_str(relation, "type"),
        )
        self.relations.append(created)
        if self.lagging:
            self.unread_relations.add(created)
        return {"data": {"issueRelationCreate": {"success": True}}}

    def _op_AttachmentLinkUrl(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `attachmentLinkURL`."""
        issue = self._issue_for({"id": variables.get("issueId")})
        if issue is None:
            return _not_found("Issue")
        self.attachments[field_str(issue, "identifier")].append(field_str(variables, "url"))
        return {"data": {"attachmentLinkURL": {"success": True}}}

    def add_team(self, key: str, *, triage: bool = True) -> Json:
        """Store a team whose workflow has a triage, a backlog and a todo state."""
        states: list[Json] = [
            {"id": f"{key}-backlog", "name": "Backlog", "type": "backlog", "position": 0.0},
            {"id": f"{key}-triage", "name": "Triage", "type": "triage", "position": 0.0},
            {"id": f"{key}-todo", "name": "Todo", "type": "unstarted", "position": 1.0},
        ]
        team: Json = {
            "id": f"team-{key}",
            "key": key,
            "triageEnabled": triage,
            "states": {"nodes": states},
        }
        self.teams.append(team)
        return team

    def _op_TeamForFiling(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `teams(filter: key)` and `issueLabels(filter: name in)`."""
        teams = [
            {name: value for name, value in team.items() if name != "key"}
            for team in self.teams
            if team["key"] == variables["key"]
        ]
        wanted = variables["labels"]
        assert isinstance(wanted, list)
        labels = [label for label in self.labels if label["name"] in wanted]
        return {"data": {"teams": {"nodes": teams}, "issueLabels": {"nodes": labels}}}

    def _op_IssueLabelCreate(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `issueLabelCreate`."""
        label_input = field_object(variables, "input")
        label: Json = {
            "id": f"label-{len(self.labels) + 1}",
            "name": field_str(label_input, "name"),
            "team": {"id": field_str(label_input, "teamId")},
        }
        self.labels.append(label)
        return {"data": {"issueLabelCreate": {"success": True, "issueLabel": {"id": label["id"]}}}}

    def _op_IssueCreate(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `issueCreate`, landing in the named state or the team's backlog."""
        issue_input = field_object(variables, "input")
        team = next(team for team in self.teams if team["id"] == issue_input["teamId"])
        key = f"{team['key']}-{len(self.issues) + 1}"
        state_id = issue_input.get("stateId", f"{team['key']}-backlog")
        states = field_object(team, "states")["nodes"]
        assert isinstance(states, list)
        state = next(
            (node for node in cast("list[Json]", states) if node["id"] == state_id),
            {"type": str(state_id).rpartition("-")[2]},
        )
        state_type = str(state["type"])
        label_ids = issue_input["labelIds"]
        assert isinstance(label_ids, list)
        names = [{"name": label["name"]} for label in self.labels if label["id"] in label_ids]
        project_id = issue_input.get("projectId")
        parent = self._issue_for({"id": issue_input.get("parentId")})
        issue = self.add_issue(
            key,
            parent=None if parent is None else {"identifier": parent["identifier"]},
            title=issue_input["title"],
            description=issue_input["description"],
            state={"name": state_type.title(), "type": state_type},
            labels={"nodes": names},
            project=None if project_id is None else {"id": project_id},
            priority=issue_input["priority"],
        )
        public = {name: value for name, value in self._public(issue).items() if name != "priority"}
        return {"data": {"issueCreate": {"success": True, "issue": public}}}

    def _op_FileUpload(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `fileUpload` with a signed URL on the fake store."""
        upload = {
            "uploadUrl": f"{STORE_URL}/{variables['filename']}",
            "assetUrl": f"{ASSET_URL}/{variables['filename']}",
            "headers": [{"key": "x-goog-meta-size", "value": str(variables["size"])}],
        }
        return {"data": {"fileUpload": {"success": True, "uploadFile": upload}}}

    def _op_AttachmentCreate(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `attachmentCreate`."""
        attachment_input = dict(field_object(variables, "input"))
        issue = self._issue_for({"id": attachment_input["issueId"]})
        if issue is None:
            return _not_found("Issue")
        key = field_str(issue, "identifier")
        self.file_attachments.setdefault(key, []).append(attachment_input)
        return {"data": {"attachmentCreate": {"success": True}}}

    def store(self, request: httpx.Request) -> httpx.Response:
        """Accept an upload to the signed URL."""
        self.stored.append(request)
        return httpx.Response(self.store_status)

    def _documents(self, kind: str, variables: Mapping[str, object]) -> Json:
        """Answer `project { documents }` or `initiative { documents }`."""
        entity_id = field_str(variables, "id")
        entities = self.projects if kind == "project" else self.initiatives
        if not any(entity["id"] == entity_id for entity in entities):
            return _not_found(kind.capitalize())
        page = _page(self.documents.get(entity_id, []), variables.get("after"))
        return {"data": {kind: {"documents": page}}}

    def _op_ProjectDocuments(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `project { documents }`."""
        return self._documents("project", variables)

    def _op_ProjectMilestones(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `project { projectMilestones }`."""
        project_id = field_str(variables, "id")
        if not any(project["id"] == project_id for project in self.projects):
            return _not_found("Project")
        page = _page(self.milestones.get(project_id, []), variables.get("after"))
        return {"data": {"project": {"projectMilestones": page}}}

    def _op_InitiativeDocuments(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `initiative { documents }`."""
        return self._documents("initiative", variables)

    def _op_TeamsByKey(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `teams(filter: key in)`, matching keys exactly."""
        keys = variables["keys"]
        assert isinstance(keys, list)
        nodes = [
            {"id": team["id"], "key": team["key"]} for team in self.teams if team["key"] in keys
        ]
        return {"data": {"teams": {"nodes": nodes}}}

    def _op_DocumentCreate(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `documentCreate`, filing the document under its one scope field."""
        document_input = field_object(variables, "input")
        scopes = [
            field_str(document_input, name)
            for name in ("projectId", "initiativeId", "teamId")
            if name in document_input
        ]
        assert len(scopes) == 1
        document: Json = {
            "id": f"doc-{sum(len(nodes) for nodes in self.documents.values()) + 1}",
            "title": field_str(document_input, "title"),
            "content": field_str(document_input, "content"),
        }
        self.documents.setdefault(scopes[0], []).append(document)
        return {"data": {"documentCreate": {"success": True, "document": document}}}

    def _op_DocumentUpdate(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `documentUpdate`, rewriting a stored document's title and content."""
        document_id = field_str(variables, "id")
        for document in (node for nodes in self.documents.values() for node in nodes):
            if document["id"] == document_id:
                document.update(field_object(variables, "input"))
                return {"data": {"documentUpdate": {"success": True, "document": document}}}
        return _not_found("Document")

    def _op_Projects(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `projects`."""
        return {"data": {"projects": _page(self.projects, variables.get("after"))}}

    def _initiative_node(self, initiative: Json) -> Json:
        """Shape an initiative with the first page of its projects."""
        projects = _project_refs(initiative)
        node = {name: value for name, value in initiative.items() if name != "project_ids"}
        node["projects"] = _page(projects, None)
        return node

    def _op_Initiatives(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `initiatives`."""
        nodes = [self._initiative_node(initiative) for initiative in self.initiatives]
        return {"data": {"initiatives": _page(nodes, variables.get("after"))}}

    def _op_InitiativeProjects(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `initiative { projects }`."""
        initiative = next(item for item in self.initiatives if item["id"] == variables["id"])
        projects = _project_refs(initiative)
        page = _page(projects, variables.get("after"))
        return {"data": {"initiative": {"projects": page}}}

    def _op_AgentSessions(self, _: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `agentSessions`, most recently created first."""
        return {"data": {"agentSessions": {"nodes": list(reversed(self.sessions))}}}

    def _op_AgentSessionCreateOnIssue(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `agentSessionCreateOnIssue`."""
        issue = self._issue_for({"id": field_object(variables, "input").get("issueId")})
        if issue is None:
            return _not_found("Issue")
        session = self.add_session(field_str(issue, "identifier"))
        return {"data": {"agentSessionCreateOnIssue": {"success": True, "agentSession": session}}}

    def add_session(self, key: str, *, status: str = "active", app_id: str = APP_ID) -> Json:
        """Store an agent session on an issue."""
        session: Json = {
            "id": f"session-{len(self.sessions) + 1}",
            "status": status,
            "appUser": {"id": app_id},
            "issue": {"identifier": key},
        }
        self.sessions.append(session)
        return session

    def _op_AgentSessionUpdate(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `agentSessionUpdate`."""
        session_id = field_str(variables, "id")
        if not any(session["id"] == session_id for session in self.sessions):
            return _not_found("AgentSession")
        self.session_updates.setdefault(session_id, []).append(
            dict(field_object(variables, "input"))
        )
        return {"data": {"agentSessionUpdate": {"success": True}}}

    def _op_AgentActivityCreate(self, variables: Mapping[str, object]) -> Json:  # noqa: N802
        """Answer `agentActivityCreate`."""
        activity_input = field_object(variables, "input")
        session_id = field_str(activity_input, "agentSessionId")
        if not any(session["id"] == session_id for session in self.sessions):
            return _not_found("AgentSession")
        self.activities.setdefault(session_id, []).append(dict(activity_input))
        return {"data": {"agentActivityCreate": {"success": True}}}


@pytest.fixture
def linear() -> Iterator[FakeLinear]:
    """Serve a fake Linear workspace at the GraphQL endpoint."""
    fake = FakeLinear()
    with respx.mock(assert_all_called=False) as router:
        router.post(LINEAR_API_URL).mock(side_effect=fake.handle)
        router.put(url__startswith=STORE_URL).mock(side_effect=fake.store)
        yield fake


@pytest.fixture
def sleeps() -> list[float]:
    """Record the delays the client waits before retries."""
    return []


@pytest.fixture
def tracker(sleeps: list[float]) -> LinearTracker:
    """Make a tracker whose client records its retry delays instead of sleeping."""

    async def record(seconds: float) -> None:
        """Record a delay."""
        sleeps.append(seconds)

    client = LinearClient(Secret(TOKEN), http=httpx.AsyncClient(), sleep=record)
    return LinearTracker(client)


def test_linear_tracker_satisfies_the_tracker_protocol(tracker: LinearTracker) -> None:
    """The adapter type-checks as a `Tracker` and advertises native agent features."""
    protocol: Tracker = tracker
    assert protocol.capabilities == {TrackerCapability.AGENT_SESSIONS, TrackerCapability.DELEGATION}


async def test_whoami_returns_the_app_user_once(linear: FakeLinear, tracker: LinearTracker) -> None:
    """The app user is fetched once and reported as an app actor."""
    first = await tracker.whoami()
    second = await tracker.whoami()
    assert first == second == Actor(APP_ID, "Omnissiah", ActorKind.APP)
    assert linear.operations == ["Viewer"]


async def test_requests_carry_an_oauth_bearer_token(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """An OAuth token is sent as a bearer token."""
    await tracker.whoami()
    assert linear.requests[0].headers["Authorization"] == f"Bearer {TOKEN}"


async def test_api_keys_are_sent_bare(linear: FakeLinear) -> None:
    """A personal API key is sent without a scheme."""
    client = LinearClient(Secret(TOKEN), token_kind=LinearTokenKind.API_KEY)
    await LinearTracker(client).whoami()
    assert linear.requests[0].headers["Authorization"] == TOKEN


async def test_get_issue_maps_linear_fields(linear: FakeLinear, tracker: LinearTracker) -> None:
    """An issue's state, people, labels, project, milestone, estimate and parent are mapped."""
    linear.add_issue(
        "ENG-1",
        description="Body",
        state={"name": "Doing", "type": "started"},
        assignee=_user("u1", "Tyler"),
        delegate=_user(APP_ID, "Omnissiah", app=True),
        labels={"nodes": [{"name": "Bug"}]},
        project={"id": "proj-1", "name": "Planner"},
        projectMilestone={"id": "ms-1", "name": "Beta"},
        estimate=3.0,
        parent={"identifier": "ENG-0"},
    )
    issue = await tracker.get_issue(IssueKey("ENG-1"))
    assert issue.status.name == "Doing"
    assert issue.status.category is StatusCategory.STARTED
    assert issue.body == "Body"
    assert issue.assignee == Actor("u1", "Tyler", ActorKind.HUMAN)
    assert issue.delegate == Actor(APP_ID, "Omnissiah", ActorKind.APP)
    assert issue.labels == ("Bug",)
    assert issue.project_id == "proj-1"
    assert issue.project_name == "Planner"
    assert issue.milestone_id == "ms-1"
    assert issue.milestone_name == "Beta"
    assert issue.estimate == "3"
    assert issue.parent == IssueKey("ENG-0")


async def test_get_issue_selects_the_planning_fields(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """The issue query asks Linear for the project and milestone names and the estimate."""
    linear.add_issue("ENG-1")
    await tracker.get_issue(IssueKey("ENG-1"))
    body = as_object(json.loads(linear.requests[-1].content), "body")
    query = " ".join(field_str(body, "query").split())
    assert "project { id name }" in query
    assert "projectMilestone { id name }" in query
    assert "estimate" in query


@pytest.mark.parametrize(("points", "estimate"), [(None, None), (0.5, "0.5"), (8, "8")])
async def test_get_issue_reads_the_estimate_as_text(
    linear: FakeLinear, tracker: LinearTracker, points: float | None, estimate: str | None
) -> None:
    """Whole points read without a decimal point, fractions keep theirs, and none is None."""
    linear.add_issue("ENG-1", estimate=points)
    issue = await tracker.get_issue(IssueKey("ENG-1"))
    assert issue.estimate == estimate
    assert issue.milestone_id is None
    assert issue.milestone_name is None
    assert issue.project_name is None


async def test_get_issue_raises_key_error_for_a_missing_issue(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Linear's not-found error becomes a KeyError."""
    assert not linear.issues
    with pytest.raises(KeyError, match="Entity not found"):
        await tracker.get_issue(IssueKey("ENG-404"))


async def test_list_scope_filters_open_issues_across_pages(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Every page is read, the filter excludes closed states, and the scope is enforced."""
    for number in range(1, 4):
        linear.add_issue(f"ENG-{number}", labels={"nodes": [{"name": "Agent"}]})
    linear.add_issue("ENG-4")
    linear.add_issue("OPS-1", labels={"nodes": [{"name": "Agent"}]})
    issues = await tracker.list_scope(
        Scope(team_keys=frozenset({"ENG"}), labels=frozenset({"Agent"}))
    )
    assert [issue.key for issue in issues] == ["ENG-1", "ENG-2", "ENG-3"]
    assert linear.operations == ["Issues", "Issues"]
    sent = field_object(linear.variables[0], "filter")
    assert sent["state"] == {"type": {"nin": ["completed", "canceled", "duplicate"]}}
    assert sent["labels"] == {"some": {"name": {"in": ["Agent"]}}}


async def test_list_comments_returns_every_page_oldest_first(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Comments from users, bots and external users are read oldest first."""
    linear.add_issue("ENG-1")
    linear.comments["ENG-1"] = [
        {
            "id": "c3",
            "body": "third",
            "createdAt": "2026-12-08T03:00:00.000Z",
            "parent": {"id": "c1"},
            "user": None,
            "botActor": None,
            "externalUser": {"id": "x1", "displayName": "Slack person"},
        },
        {
            "id": "c1",
            "body": "first",
            "createdAt": "2026-12-08T01:00:00.000Z",
            "parent": None,
            "user": _user("u1", "Tyler"),
            "botActor": None,
            "externalUser": None,
        },
        {
            "id": "c2",
            "body": "second",
            "createdAt": "2026-12-08T02:00:00.000Z",
            "parent": None,
            "user": None,
            "botActor": {"id": None, "name": "GitHub"},
            "externalUser": None,
        },
    ]
    comments = await tracker.list_comments(IssueKey("ENG-1"))
    assert [comment.body for comment in comments] == ["first", "second", "third"]
    assert comments[1].author == Actor("GitHub", "GitHub", ActorKind.APP)
    assert comments[2].author == Actor("x1", "Slack person", ActorKind.HUMAN)
    assert comments[2].parent_id == "c1"
    assert linear.operations == ["IssueComments", "IssueComments"]


async def test_list_comments_raises_key_error_for_a_missing_issue(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A null issue becomes a KeyError."""
    assert not linear.issues
    with pytest.raises(KeyError):
        await tracker.list_comments(IssueKey("ENG-404"))


async def test_comment_posts_a_reply_to_the_issue(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A reply is posted against the issue's UUID and returned."""
    linear.add_issue("ENG-1")
    posted = await tracker.comment(IssueKey("ENG-1"), "On it", parent_id="c1")
    assert posted.body == "On it"
    assert posted.parent_id == "c1"
    assert posted.author.kind is ActorKind.APP
    assert field_object(linear.variables[-1], "input")["issueId"] == "uuid-ENG-1"


async def test_update_comment_rewrites_the_body_in_place(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """An edit sends `commentUpdate` for the comment and returns it with its new body."""
    linear.add_issue("ENG-1")
    posted = await tracker.comment(IssueKey("ENG-1"), "First")
    edited = await tracker.update_comment(IssueKey("ENG-1"), posted.comment_id, "Second")
    assert edited.comment_id == posted.comment_id
    assert edited.body == "Second"
    assert linear.operations[-1] == "CommentUpdate"
    assert linear.variables[-1] == {"id": posted.comment_id, "input": {"body": "Second"}}
    (listed,) = await tracker.list_comments(IssueKey("ENG-1"))
    assert listed.body == "Second"


async def test_list_comments_reads_its_own_edit_when_linear_lags(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A listing stamped before the tracker's own edit answers the edited body in place."""
    linear.add_issue("ENG-1")
    posted = await tracker.comment(IssueKey("ENG-1"), "Before")
    later = await tracker.comment(IssueKey("ENG-1"), "After")
    linear.lagging = True
    edited = await tracker.update_comment(IssueKey("ENG-1"), posted.comment_id, "Edited")
    listed = await tracker.list_comments(IssueKey("ENG-1"))
    assert [comment.comment_id for comment in listed] == [posted.comment_id, later.comment_id]
    assert listed[0] == edited
    assert listed[1].body == "After"
    assert not linear.stale_comments[posted.comment_id]


async def test_list_comments_prefers_an_edit_newer_than_the_trackers_own(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A comment edited elsewhere after the tracker's edit lists with that newer body."""
    linear.add_issue("ENG-1")
    posted = await tracker.comment(IssueKey("ENG-1"), "Before")
    await tracker.update_comment(IssueKey("ENG-1"), posted.comment_id, "Ours")
    (stored,) = linear.comments["ENG-1"]
    stored["body"] = "Theirs"
    stored["updatedAt"] = linear.stamp()
    (listed,) = await tracker.list_comments(IssueKey("ENG-1"))
    assert listed.body == "Theirs"


async def test_update_comment_raises_key_error_for_a_missing_comment(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Editing a comment Linear does not have is a KeyError."""
    linear.add_issue("ENG-1")
    with pytest.raises(KeyError):
        await tracker.update_comment(IssueKey("ENG-1"), "comment-404", "Body")


async def test_set_status_moves_to_the_first_state_of_the_category(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """The lowest-positioned state of the category wins, and canceled maps to cancelled."""
    linear.add_issue("ENG-1")
    linear.states = [
        {"id": "s-review", "name": "In Review", "type": "started", "position": 3.0},
        {"id": "s-progress", "name": "In Progress", "type": "started", "position": 2.0},
        {"id": "s-dup", "name": "Duplicate", "type": "canceled", "position": 9.0},
    ]
    started = await tracker.set_status(IssueKey("ENG-1"), StatusCategory.STARTED)
    assert started.status.name == "In Progress"
    cancelled = await tracker.set_status(IssueKey("ENG-1"), StatusCategory.CANCELLED)
    assert cancelled.status.category is StatusCategory.CANCELLED


async def test_set_status_works_in_a_team_with_a_duplicate_state(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A duplicate-typed state counts as cancelled, and a canceled one is preferred."""
    linear.add_issue("ENG-1")
    linear.states = [
        {"id": "s-dup", "name": "Duplicate", "type": "duplicate", "position": 1.0},
        {"id": "s-done", "name": "Done", "type": "completed", "position": 2.0},
        {"id": "s-cancel", "name": "Canceled", "type": "canceled", "position": 3.0},
    ]
    done = await tracker.set_status(IssueKey("ENG-1"), StatusCategory.COMPLETED)
    assert done.status.name == "Done"
    cancelled = await tracker.set_status(IssueKey("ENG-1"), StatusCategory.CANCELLED)
    assert cancelled.status.name == "Canceled"


async def test_set_status_rejects_a_category_the_team_lacks(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A team without a triage state cannot move an issue to triage."""
    linear.add_issue("ENG-1")
    linear.states = [{"id": "s1", "name": "Todo", "type": "unstarted", "position": 1.0}]
    with pytest.raises(ValueError, match="triage"):
        await tracker.set_status(IssueKey("ENG-1"), StatusCategory.TRIAGE)


async def test_get_issue_reads_its_own_status_write_when_linear_lags(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A read stamped before the tracker's own write answers the written status instead."""
    linear.add_issue("ENG-1")
    linear.states = [
        {"id": "s-todo", "name": "Todo", "type": "unstarted", "position": 1.0},
        {"id": "s-progress", "name": "In Progress", "type": "started", "position": 2.0},
        {"id": "s-done", "name": "Done", "type": "completed", "position": 3.0},
    ]
    linear.lagging = True
    for category in (StatusCategory.STARTED, StatusCategory.COMPLETED):
        moved = await tracker.set_status(IssueKey("ENG-1"), category)
        read = await tracker.get_issue(IssueKey("ENG-1"))
        assert read.status.category is category
        assert read == moved
    assert linear.operations.count("Issue") == 2


async def test_get_issue_reads_its_own_project_move_when_linear_lags(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A move to another project is visible on the next read even when Linear lags."""
    linear.add_issue("ENG-1", project={"id": "proj-1"})
    linear.lagging = True
    await tracker.move_to_project(IssueKey("ENG-1"), "proj-2")
    read = await tracker.get_issue(IssueKey("ENG-1"))
    assert read.project_id == "proj-2"


async def test_get_issue_prefers_a_read_newer_than_the_trackers_write(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A change made elsewhere after the tracker's write is what the next read answers."""
    linear.add_issue("ENG-1")
    linear.states = [
        {"id": "s-progress", "name": "In Progress", "type": "started", "position": 2.0}
    ]
    await tracker.set_status(IssueKey("ENG-1"), StatusCategory.STARTED)
    issue = linear.issues["ENG-1"]
    issue["state"] = {"name": "Done", "type": "completed"}
    issue["updatedAt"] = linear.stamp()
    read = await tracker.get_issue(IssueKey("ENG-1"))
    assert read.status.category is StatusCategory.COMPLETED


async def test_move_to_project_updates_the_issue_by_uuid(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Moving an issue sends its UUID and the project, and returns the moved issue."""
    linear.add_issue("ENG-1")
    moved = await tracker.move_to_project(IssueKey("ENG-1"), "proj-2")
    assert moved.project_id == "proj-2"
    assert linear.variables[-1] == {"id": "uuid-ENG-1", "input": {"projectId": "proj-2"}}


async def test_move_to_project_raises_key_error_for_a_missing_issue(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A missing issue becomes a KeyError before anything is written."""
    with pytest.raises(KeyError):
        await tracker.move_to_project(IssueKey("ENG-404"), "proj-2")
    assert "IssueUpdate" not in linear.operations


async def test_attach_link_skips_a_link_the_issue_holds(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Attaching the same URL twice creates one attachment."""
    linear.add_issue("ENG-1")
    url = "https://github.com/acme/repo/pull/1"
    await tracker.attach_link(IssueKey("ENG-1"), url, "PR #1")
    await tracker.attach_link(IssueKey("ENG-1"), url, "PR #1")
    assert linear.attachments["ENG-1"] == [url]
    assert linear.operations.count("AttachmentLinkUrl") == 1


async def test_list_documents_reads_projects_then_initiatives(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Project documents are read directly and initiative documents by fallback."""
    linear.projects = [{"id": "proj-1"}]
    linear.initiatives = [{"id": "init-1"}]
    linear.documents = {
        "proj-1": [{"id": f"d{n}", "title": f"Doc {n}", "content": "x"} for n in range(3)],
        "init-1": [{"id": "d9", "title": "Strategy", "content": None}],
    }
    project_documents = await tracker.list_documents("proj-1")
    assert [document.title for document in project_documents] == ["Doc 0", "Doc 1", "Doc 2"]
    initiative_documents = await tracker.list_documents("init-1")
    assert [(document.title, document.content) for document in initiative_documents] == [
        ("Strategy", "")
    ]
    with pytest.raises(KeyError):
        await tracker.list_documents("nothing")


async def test_save_document_creates_on_a_project(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A project id creates the document with `projectId`, and it lists back."""
    linear.projects = [{"id": "proj-1"}]

    saved = await tracker.save_document("proj-1", "Memory", "# Notes")

    assert linear.variables[-1] == {
        "input": {"title": "Memory", "content": "# Notes", "projectId": "proj-1"}
    }
    assert await tracker.list_documents("proj-1") == [saved]
    assert (saved.title, saved.content) == ("Memory", "# Notes")


async def test_save_document_creates_on_an_initiative(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """An id that is no project is tried as an initiative and created with `initiativeId`."""
    linear.initiatives = [{"id": "init-1"}]

    saved = await tracker.save_document("init-1", "Memory", "x")

    assert linear.operations == ["ProjectDocuments", "InitiativeDocuments", "DocumentCreate"]
    assert linear.variables[-1] == {
        "input": {"title": "Memory", "content": "x", "initiativeId": "init-1"}
    }
    assert await tracker.list_documents("init-1") == [saved]


async def test_save_document_creates_on_a_team_by_key(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A team key, in any case, creates the document with the team's `teamId`."""
    linear.add_team("ENG")

    saved = await tracker.save_document("eng", "Memory", "x")

    assert linear.variables[-1] == {
        "input": {"title": "Memory", "content": "x", "teamId": "team-ENG"}
    }
    stored = {"id": saved.document_id, "title": "Memory", "content": "x"}
    assert linear.documents["team-ENG"] == [stored]


async def test_save_document_updates_a_scopes_document(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A document id rewrites that document's title and content with `documentUpdate`."""
    linear.projects = [{"id": "proj-1"}]
    linear.documents = {"proj-1": [{"id": "d1", "title": "Old", "content": "old"}]}

    saved = await tracker.save_document("proj-1", "New", "new", document_id="d1")

    assert linear.variables[-1] == {"id": "d1", "input": {"title": "New", "content": "new"}}
    assert saved == Document("d1", "New", "new")
    assert await tracker.list_documents("proj-1") == [saved]


async def test_save_document_updates_a_teams_document(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A team's document is rewritten by id, and a missing one is a KeyError."""
    linear.add_team("ENG")
    linear.documents = {"team-ENG": [{"id": "d1", "title": "Old", "content": "old"}]}

    saved = await tracker.save_document("ENG", "New", "new", document_id="d1")

    assert saved == Document("d1", "New", "new")
    with pytest.raises(KeyError):
        await tracker.save_document("ENG", "New", "new", document_id="d404")


async def test_save_document_refuses_a_document_of_another_scope(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A document the scope does not list is a KeyError, and nothing is written."""
    linear.projects = [{"id": "proj-1"}, {"id": "proj-2"}]
    linear.documents = {"proj-2": [{"id": "d2", "title": "Theirs", "content": "x"}]}

    with pytest.raises(KeyError):
        await tracker.save_document("proj-1", "Mine", "y", document_id="d2")

    assert "DocumentUpdate" not in linear.operations
    assert linear.documents["proj-2"][0]["title"] == "Theirs"


async def test_save_document_raises_key_error_for_an_unknown_scope(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """An id that is no project, initiative or team key is a KeyError, and nothing is created."""
    with pytest.raises(KeyError):
        await tracker.save_document("nothing", "Memory", "x")

    assert "DocumentCreate" not in linear.operations


async def test_list_milestones_orders_them_and_marks_full_progress_completed(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Milestones come back in sort order, completed only at full progress."""
    linear.projects = [{"id": "proj-1"}]
    linear.milestones = {
        "proj-1": [
            {"id": "m2", "name": "Beta", "sortOrder": 2.0, "progress": 0.5},
            {"id": "m1", "name": "Alpha", "sortOrder": 1.0, "progress": 1},
            {"id": "m3", "name": "GA", "sortOrder": 3.0, "progress": 0},
        ]
    }

    milestones = await tracker.list_milestones("proj-1")

    assert milestones == [
        ProjectMilestone("m1", "Alpha", completed=True),
        ProjectMilestone("m2", "Beta"),
        ProjectMilestone("m3", "GA"),
    ]
    with pytest.raises(KeyError):
        await tracker.list_milestones("nothing")


async def test_list_milestones_reads_the_target_date(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A milestone's target date is read, and a missing one is None."""
    linear.projects = [{"id": "proj-1"}]
    linear.milestones = {
        "proj-1": [
            {
                "id": "m1",
                "name": "Alpha",
                "sortOrder": 1.0,
                "progress": 0,
                "targetDate": "2026-12-10",
            },
            {"id": "m2", "name": "Beta", "sortOrder": 2.0, "progress": 0, "targetDate": None},
        ]
    }

    assert await tracker.list_milestones("proj-1") == [
        ProjectMilestone("m1", "Alpha", target_date=date(2026, 12, 10)),
        ProjectMilestone("m2", "Beta"),
    ]


async def test_list_projects_maps_open_closed_and_archived(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Completed and canceled projects are closed, and archived ones are archived."""
    linear.projects = [
        {"id": "p1", "name": "Live", "archivedAt": None, "status": {"type": "started"}},
        {"id": "p2", "name": "Done", "archivedAt": None, "status": {"type": "completed"}},
        {
            "id": "p3",
            "name": "Old",
            "archivedAt": "2026-01-01T00:00:00.000Z",
            "status": {"type": "canceled"},
        },
    ]
    projects = await tracker.list_projects()
    assert [(project.project_id, project.state) for project in projects] == [
        ("p1", TrackerScopeState.OPEN),
        ("p2", TrackerScopeState.CLOSED),
        ("p3", TrackerScopeState.ARCHIVED),
    ]


async def test_list_projects_reads_phases_team_keys_and_label_names(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Each project carries its status type as a phase, its teams' keys and its labels."""
    linear.projects = [
        {
            "id": "p1",
            "name": "Planned",
            "archivedAt": None,
            "status": {"type": "planned"},
            "teams": {"nodes": [{"key": "OMNI"}, {"key": "WEB"}]},
            "labels": {"nodes": [{"name": "omni:off"}]},
        },
        {"id": "p2", "name": "Waiting", "archivedAt": None, "status": {"type": "backlog"}},
        {"id": "p3", "name": "Shipped", "archivedAt": None, "status": {"type": "completed"}},
        {"id": "p4", "name": "Dropped", "archivedAt": None, "status": {"type": "canceled"}},
        {"id": "p5", "name": "Odd", "archivedAt": None, "status": {"type": "triage"}},
    ]
    first, second, third, fourth, fifth = await tracker.list_projects()
    assert (first.phase, first.team_keys, first.labels) == (
        ProjectPhase.ACTIVE,
        frozenset({"OMNI", "WEB"}),
        frozenset({"omni:off"}),
    )
    assert (second.phase, second.team_keys, second.labels) == (
        ProjectPhase.ACTIVE,
        frozenset(),
        frozenset(),
    )
    assert (third.phase, fourth.phase, fifth.phase) == (
        ProjectPhase.COMPLETED,
        ProjectPhase.CANCELED,
        ProjectPhase.ACTIVE,
    )


async def test_list_initiatives_reads_every_project_page(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """An initiative's projects are paged past the first page, and states are mapped."""
    linear.initiatives = [
        {
            "id": "i1",
            "name": "Growth",
            "archivedAt": None,
            "status": "Active",
            "project_ids": ["p1", "p2", "p3"],
        },
        {
            "id": "i2",
            "name": "Legacy",
            "archivedAt": None,
            "status": "Completed",
            "project_ids": [],
        },
    ]
    initiatives = await tracker.list_initiatives()
    assert initiatives[0].project_ids == {"p1", "p2", "p3"}
    assert initiatives[0].state is TrackerScopeState.OPEN
    assert initiatives[1].state is TrackerScopeState.CLOSED
    assert "InitiativeProjects" in linear.operations


def _team_project(project_id: str, *keys: str) -> Json:
    """Shape an open project owned by the given teams."""
    return {
        "id": project_id,
        "name": project_id,
        "archivedAt": None,
        "status": {"type": "started"},
        "teams": {"nodes": [{"key": key} for key in keys]},
    }


async def test_list_initiatives_leads_with_the_team_owning_most_projects(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """The team on most of an initiative's projects leads it, and a tie or no team is None."""
    linear.projects = [
        _team_project("p1", "OMNI"),
        _team_project("p2", "OMNI", "WEB"),
        _team_project("p3", "WEB"),
        _team_project("p4", "CAR"),
        _team_project("p5"),
    ]
    linear.initiatives = [
        {
            "id": "i1",
            "name": "Mostly omni",
            "archivedAt": None,
            "status": "Active",
            "project_ids": ["p1", "p2", "p4"],
        },
        {
            "id": "i2",
            "name": "Tied",
            "archivedAt": None,
            "status": "Active",
            "project_ids": ["p3", "p4"],
        },
        {
            "id": "i3",
            "name": "Teamless",
            "archivedAt": None,
            "status": "Active",
            "project_ids": ["p5", "p9"],
        },
        {"id": "i4", "name": "Empty", "archivedAt": None, "status": "Active", "project_ids": []},
    ]
    initiatives = await tracker.list_initiatives()
    assert [initiative.lead_team_key for initiative in initiatives] == ["OMNI", None, None, None]
    assert linear.operations.count("Projects") == 3


async def test_list_initiatives_prefers_the_lead_team_linear_names(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """An initiative with a lead team reads it as is, with no projects read to guess one."""
    linear.initiatives = [
        {
            "id": "i1",
            "name": "Led",
            "archivedAt": None,
            "status": "Active",
            "leadTeam": {"key": "WEB"},
            "project_ids": ["p1"],
        }
    ]
    initiatives = await tracker.list_initiatives()
    assert [initiative.lead_team_key for initiative in initiatives] == ["WEB"]
    assert "Projects" not in linear.operations


async def test_list_initiatives_without_projects_skips_the_projects_read(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Initiatives holding no projects have no lead team and need no projects read."""
    linear.initiatives = [
        {"id": "i1", "name": "Empty", "archivedAt": None, "status": "Active", "project_ids": []}
    ]
    initiatives = await tracker.list_initiatives()
    assert [initiative.lead_team_key for initiative in initiatives] == [None]
    assert "Projects" not in linear.operations


async def test_open_agent_session_reuses_the_apps_open_session(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """An open session of this app is reused, while others' and finished ones are not."""
    linear.add_issue("ENG-1")
    mine = linear.add_session("ENG-1")
    linear.add_session("ENG-1", status="complete")
    linear.add_session("ENG-1", app_id="other-app")
    session = await tracker.open_agent_session(IssueKey("ENG-1"))
    assert session == AgentSessionRef(field_str(mine, "id"), IssueKey("ENG-1"))
    assert "AgentSessionCreateOnIssue" not in linear.operations


async def test_open_agent_session_creates_one_and_then_caches_it(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Without an open session one is created, and the next call reuses it."""
    linear.add_issue("ENG-1")
    first = await tracker.open_agent_session(IssueKey("ENG-1"))
    second = await tracker.open_agent_session(IssueKey("ENG-1"))
    assert first == second
    assert linear.operations.count("AgentSessionCreateOnIssue") == 1
    assert len(linear.sessions) == 1


async def test_open_agent_session_raises_key_error_for_a_missing_issue(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A session cannot be opened on an issue Linear does not have."""
    assert not linear.issues
    with pytest.raises(KeyError):
        await tracker.open_agent_session(IssueKey("ENG-404"))


async def test_post_activity_publishes_native_activities(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Thoughts keep ephemerality, responses drop it, and actions keep their structure."""
    linear.add_issue("ENG-1")
    session = await tracker.open_agent_session(IssueKey("ENG-1"))
    await tracker.post_activity(session, AgentActivity(ActivityKind.THOUGHT, "Hmm", ephemeral=True))
    await tracker.post_activity(session, AgentActivity.of_action("Searching", "src/**"))
    await tracker.post_activity(
        session, AgentActivity.of_action("Commented", "ENG-2", result="Posted\nthe plan")
    )
    await tracker.post_activity(session, AgentActivity(ActivityKind.ACTION, "Thinking\nhard"))
    await tracker.post_activity(
        session, AgentActivity(ActivityKind.RESPONSE, "Done", ephemeral=True)
    )
    assert linear.activities[session.session_id] == [
        {
            "agentSessionId": session.session_id,
            "content": {"type": "thought", "body": "Hmm"},
            "ephemeral": True,
        },
        {
            "agentSessionId": session.session_id,
            "content": {"type": "action", "action": "Searching", "parameter": "src/**"},
        },
        {
            "agentSessionId": session.session_id,
            "content": {
                "type": "action",
                "action": "Commented",
                "parameter": "ENG-2",
                "result": "Posted\nthe plan",
            },
        },
        {
            "agentSessionId": session.session_id,
            "content": {"type": "action", "action": "Thinking\nhard", "parameter": ""},
        },
        {"agentSessionId": session.session_id, "content": {"type": "response", "body": "Done"}},
    ]


async def test_update_agent_session_sends_only_the_given_fields(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Links are added, the plan is replaced, and an empty update sends nothing."""
    linear.add_issue("ENG-1")
    session = await tracker.open_agent_session(IssueKey("ENG-1"))
    await tracker.update_agent_session(
        session,
        external_urls=[SessionLink("https://github.com/o/r/pull/7", "PR #7")],
        plan=[
            PlanStep("Write the fix", PlanStepStatus.COMPLETED),
            PlanStep("Open the PR", PlanStepStatus.IN_PROGRESS),
        ],
        summary="Fixing ENG-1",
    )
    await tracker.update_agent_session(session)
    await tracker.update_agent_session(session, summary="Done")
    assert linear.session_updates[session.session_id] == [
        {
            "addedExternalUrls": [{"label": "PR #7", "url": "https://github.com/o/r/pull/7"}],
            "plan": [
                {"content": "Write the fix", "status": "completed"},
                {"content": "Open the PR", "status": "inProgress"},
            ],
            "summary": "Fixing ENG-1",
        },
        {"summary": "Done"},
    ]


@pytest.mark.parametrize(("plan", "summary"), [([], None), (None, "  "), (None, "two\nlines")])
async def test_update_agent_session_rejects_an_empty_plan_or_bad_summary(
    linear: FakeLinear, tracker: LinearTracker, plan: list[PlanStep] | None, summary: str | None
) -> None:
    """An empty plan, or a blank or multi-line summary, is refused before any request."""
    session = AgentSessionRef("session-1", IssueKey("ENG-1"))
    with pytest.raises(ValueError, match="session"):
        await tracker.update_agent_session(session, plan=plan, summary=summary)
    assert "AgentSessionUpdate" not in linear.operations


async def test_update_agent_session_raises_key_error_for_a_missing_session(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Updating a session Linear does not have is a KeyError."""
    assert not linear.sessions
    with pytest.raises(KeyError):
        await tracker.update_agent_session(
            AgentSessionRef("missing", IssueKey("ENG-1")), summary="Working"
        )


async def test_post_activity_raises_key_error_for_a_missing_session(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Posting into a session Linear does not have is a KeyError."""
    assert not linear.sessions
    session = AgentSessionRef("missing", IssueKey("ENG-1"))
    with pytest.raises(KeyError):
        await tracker.post_activity(session, AgentActivity(ActivityKind.RESPONSE, "Done"))


async def test_rate_limited_requests_wait_for_retry_after(
    linear: FakeLinear, tracker: LinearTracker, sleeps: list[float]
) -> None:
    """A 429 and a RATELIMITED error are both retried after Linear's delay."""
    limited = {"errors": [{"message": "Rate limited", "extensions": {"code": "RATELIMITED"}}]}
    linear.queued = [
        httpx.Response(429, json=limited, headers={"Retry-After": "7"}),
        httpx.Response(400, json=limited, headers={"Retry-After": "3"}),
    ]
    actor = await tracker.whoami()
    assert actor.actor_id == APP_ID
    assert sleeps == [7.0, 3.0]


async def test_rate_limiting_gives_up_after_the_retry_budget(
    linear: FakeLinear, sleeps: list[float]
) -> None:
    """A request still rate limited after every retry raises with Linear's delay."""

    async def record(seconds: float) -> None:
        """Record a delay."""
        sleeps.append(seconds)

    linear.queued = [httpx.Response(429, headers={"Retry-After": "5"}) for _ in range(3)]
    client = LinearClient(Secret(TOKEN), max_retries=2, sleep=record)
    with pytest.raises(LinearRateLimitedError) as raised:
        await LinearTracker(client).whoami()
    assert raised.value.retry_after == 5.0
    assert sleeps == [5.0, 5.0]


async def test_rate_limiting_falls_back_to_the_reset_header(
    linear: FakeLinear, sleeps: list[float]
) -> None:
    """Without Retry-After the client waits until Linear's reset time."""

    async def record(seconds: float) -> None:
        """Record a delay."""
        sleeps.append(seconds)

    linear.queued = [httpx.Response(429, headers={"X-RateLimit-Requests-Reset": "1012000"})]
    client = LinearClient(Secret(TOKEN), sleep=record, clock=lambda: 1000.0)
    await LinearTracker(client).whoami()
    assert sleeps == [12.0]


async def test_server_errors_never_reveal_the_token(linear: FakeLinear) -> None:
    """A failed request raises without the credential in its message."""
    linear.queued = [httpx.Response(502, text="bad gateway")]
    client = LinearClient(Secret(TOKEN))
    with pytest.raises(LinearError) as raised:
        await LinearTracker(client).whoami()
    assert TOKEN not in str(raised.value)
    assert "502" in str(raised.value)


async def test_create_issue_files_into_triage_and_creates_missing_labels(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A triage draft lands in the triage state with a team label created on demand."""
    linear.add_team("ENG")
    linear.labels.append({"id": "label-ws", "name": "bug", "team": None})
    linear.labels.append({"id": "label-other", "name": "bug", "team": {"id": "team-CAR"}})

    issue = await tracker.create_issue(
        IssueDraft(
            "ENG",
            "Crash",
            "Body",
            labels=("bug", "qa-exploratory", "bug"),
            priority=IssuePriority.URGENT,
            triage=True,
            project_id="proj-1",
        )
    )

    sent = field_object(linear.variables[-1], "input")
    assert sent == {
        "teamId": "team-ENG",
        "title": "Crash",
        "description": "Body",
        "priority": 1,
        "labelIds": ["label-ws", "label-3"],
        "stateId": "ENG-triage",
        "projectId": "proj-1",
    }
    assert issue.key == "ENG-1"
    assert issue.status.category is StatusCategory.TRIAGE
    assert issue.labels == ("bug", "qa-exploratory")
    assert issue.project_id == "proj-1"


async def test_create_issue_sends_the_estimate_as_points_and_the_milestone(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A T-shirt estimate goes as its points on Linear's scale, with the milestone."""
    linear.add_team("ENG")

    await tracker.create_issue(
        IssueDraft("ENG", "Plan", project_id="proj-1", estimate="L", milestone_id="m1")
    )

    sent = field_object(linear.variables[-1], "input")
    assert sent["estimate"] == 5
    assert sent["projectMilestoneId"] == "m1"


@pytest.mark.parametrize("named", ["todo", "ENG-todo"])
async def test_create_issue_files_into_a_named_state(
    linear: FakeLinear, tracker: LinearTracker, named: str
) -> None:
    """A status named by its name in any case, or by its id, goes out as the stateId."""
    linear.add_team("ENG")

    issue = await tracker.create_issue(IssueDraft("ENG", "Plan", status=named))

    assert field_object(linear.variables[-1], "input")["stateId"] == "ENG-todo"
    assert issue.status.category is StatusCategory.UNSTARTED


async def test_create_issue_refuses_a_state_the_team_lacks(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """An unknown status fails listing the team's states, filing nothing."""
    linear.add_team("ENG")

    with pytest.raises(ValueError, match="team ENG has no status 'Shipping'") as raised:
        await tracker.create_issue(IssueDraft("ENG", "Plan", status="Shipping"))

    assert "Todo" in str(raised.value)
    assert "IssueCreate" not in linear.operations


async def test_create_issue_refuses_an_estimate_linear_cannot_store(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """An estimate that is neither points nor a T-shirt size files nothing."""
    linear.add_team("ENG")

    with pytest.raises(ValueError, match="neither a whole number nor a T-shirt size"):
        await tracker.create_issue(IssueDraft("ENG", "Plan", estimate="huge"))

    assert "IssueCreate" not in linear.operations


async def test_create_issue_uses_the_default_state_without_triage(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A team without triage gets no explicit state."""
    linear.add_team("ENG", triage=False)

    issue = await tracker.create_issue(IssueDraft("ENG", "Crash", triage=True))

    assert "stateId" not in field_object(linear.variables[-1], "input")
    assert issue.status.category is StatusCategory.BACKLOG


async def test_create_issue_raises_key_error_for_an_unknown_team(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """An unknown team key is a KeyError."""
    linear.add_team("ENG")

    with pytest.raises(KeyError):
        await tracker.create_issue(IssueDraft("NOPE", "Crash"))


async def test_create_issue_files_a_sub_issue_under_its_parent(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A draft with a parent sends the parent's UUID and reads back naming its key."""
    linear.add_team("ENG")
    linear.add_issue("ENG-1")

    issue = await tracker.create_issue(IssueDraft("ENG", "Part", parent=IssueKey("ENG-1")))

    assert field_object(linear.variables[-1], "input")["parentId"] == "uuid-ENG-1"
    assert issue.parent == "ENG-1"


async def test_create_issue_raises_key_error_for_an_unknown_parent(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A parent Linear lacks is a KeyError, and nothing is created."""
    linear.add_team("ENG")

    with pytest.raises(KeyError):
        await tracker.create_issue(IssueDraft("ENG", "Part", parent=IssueKey("ENG-9")))

    assert "IssueCreate" not in linear.operations


@pytest.mark.parametrize(
    ("kind", "stored"),
    [
        (RelationKind.BLOCKS, ("uuid-ENG-1", "uuid-ENG-2", "blocks")),
        (RelationKind.BLOCKED_BY, ("uuid-ENG-2", "uuid-ENG-1", "blocks")),
        (RelationKind.RELATES_TO, ("uuid-ENG-1", "uuid-ENG-2", "related")),
        (RelationKind.DUPLICATE_OF, ("uuid-ENG-1", "uuid-ENG-2", "duplicate")),
        (RelationKind.DUPLICATED_BY, ("uuid-ENG-2", "uuid-ENG-1", "duplicate")),
    ],
)
async def test_relate_issues_stores_the_relation_linear_holds(
    linear: FakeLinear,
    tracker: LinearTracker,
    kind: RelationKind,
    stored: tuple[str, str, str],
) -> None:
    """Each kind is written as Linear's own relation, and a repeat writes nothing."""
    linear.add_issue("ENG-1")
    linear.add_issue("ENG-2")

    await tracker.relate_issues(IssueKey("ENG-1"), IssueKey("ENG-2"), kind)
    await tracker.relate_issues(IssueKey("ENG-1"), IssueKey("ENG-2"), kind)
    await tracker.relate_issues(IssueKey("ENG-2"), IssueKey("ENG-1"), kind.inverse)

    assert linear.relations == [stored]


@pytest.mark.parametrize(
    ("kind", "stored"),
    [
        (RelationKind.BLOCKS, ("uuid-ENG-1", "uuid-ENG-2", "blocks")),
        (RelationKind.BLOCKED_BY, ("uuid-ENG-2", "uuid-ENG-1", "blocks")),
        (RelationKind.RELATES_TO, ("uuid-ENG-1", "uuid-ENG-2", "related")),
        (RelationKind.DUPLICATE_OF, ("uuid-ENG-1", "uuid-ENG-2", "duplicate")),
        (RelationKind.DUPLICATED_BY, ("uuid-ENG-2", "uuid-ENG-1", "duplicate")),
    ],
)
async def test_relate_issues_skips_its_own_relation_when_linear_lags(
    linear: FakeLinear,
    tracker: LinearTracker,
    kind: RelationKind,
    stored: tuple[str, str, str],
) -> None:
    """A relation the tracker created is not created again while Linear's read omits it."""
    linear.add_issue("ENG-1")
    linear.add_issue("ENG-2")
    linear.lagging = True

    await tracker.relate_issues(IssueKey("ENG-1"), IssueKey("ENG-2"), kind)
    await tracker.relate_issues(IssueKey("ENG-1"), IssueKey("ENG-2"), kind)
    await tracker.relate_issues(IssueKey("ENG-2"), IssueKey("ENG-1"), kind.inverse)

    assert linear.relations == [stored]
    assert linear.unread_relations == {stored}
    assert linear.operations.count("IssueRelationCreate") == 1


async def test_relate_issues_raises_key_error_for_an_unknown_issue(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """An issue or target Linear lacks is a KeyError, and nothing is written."""
    linear.add_issue("ENG-1")

    with pytest.raises(KeyError):
        await tracker.relate_issues(IssueKey("ENG-9"), IssueKey("ENG-1"), RelationKind.BLOCKS)
    with pytest.raises(KeyError):
        await tracker.relate_issues(IssueKey("ENG-1"), IssueKey("ENG-9"), RelationKind.BLOCKS)

    assert not linear.relations


async def test_relate_issues_refuses_an_issue_related_to_itself(tracker: LinearTracker) -> None:
    """An issue cannot be related to itself, and nothing is sent."""
    with pytest.raises(ValueError, match="itself"):
        await tracker.relate_issues(IssueKey("ENG-1"), IssueKey("ENG-1"), RelationKind.BLOCKS)


async def test_upload_attachment_puts_the_file_and_attaches_its_asset(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """The bytes go to the signed URL without the token, then attach to the issue."""
    linear.add_issue("ENG-1")

    url = await tracker.upload_attachment(
        IssueKey("ENG-1"), FileUpload("shot.png", "image/png", b"\x89PNG")
    )

    assert url == f"{ASSET_URL}/shot.png"
    (stored,) = linear.stored
    assert stored.content == b"\x89PNG"
    assert stored.headers["Content-Type"] == "image/png"
    assert stored.headers["x-goog-meta-size"] == "4"
    assert "Authorization" not in stored.headers
    assert linear.file_attachments["ENG-1"] == [
        {"issueId": "uuid-ENG-1", "url": f"{ASSET_URL}/shot.png", "title": "shot.png"}
    ]


async def test_upload_attachment_reports_a_refused_upload(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A refused PUT is a LinearError and nothing is attached."""
    linear.add_issue("ENG-1")
    linear.store_status = 403

    with pytest.raises(LinearError):
        await tracker.upload_attachment(
            IssueKey("ENG-1"), FileUpload("shot.png", "image/png", b"x")
        )

    assert "ENG-1" not in linear.file_attachments


async def test_upload_attachment_raises_key_error_for_a_missing_issue(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """Uploading to a missing issue is a KeyError before any upload."""
    with pytest.raises(KeyError):
        await tracker.upload_attachment(
            IssueKey("ENG-404"), FileUpload("shot.png", "image/png", b"x")
        )

    assert linear.stored == []
