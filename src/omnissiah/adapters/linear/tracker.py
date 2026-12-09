"""The Linear `Tracker`, acting as an OAuth app actor with native agent sessions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from omnissiah.adapters.linear import queries
from omnissiah.adapters.linear.client import LinearError, LinearNotFoundError
from omnissiah.adapters.linear.parse import (
    LinearResponseError,
    connection_next_cursor,
    connection_nodes,
    field_bool,
    field_datetime,
    field_float,
    field_object,
    field_optional_object,
    field_optional_str,
    field_str,
)
from omnissiah.core.models import (
    ActivityKind,
    Actor,
    ActorKind,
    AgentSessionRef,
    Comment,
    Document,
    Issue,
    IssueKey,
    Status,
    StatusCategory,
    TrackerCapability,
)
from omnissiah.core.registry import TrackerInitiative, TrackerProject, TrackerScopeState

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from omnissiah.adapters.linear.client import LinearClient
    from omnissiah.core.models import AgentActivity, Scope

LINEAR_STATE_TYPES: Final[Mapping[str, StatusCategory]] = {
    "triage": StatusCategory.TRIAGE,
    "backlog": StatusCategory.BACKLOG,
    "unstarted": StatusCategory.UNSTARTED,
    "started": StatusCategory.STARTED,
    "completed": StatusCategory.COMPLETED,
    "canceled": StatusCategory.CANCELLED,
}
CLOSED_STATE_TYPES: Final = ("completed", "canceled")
CLOSED_PROJECT_STATUS_TYPES: Final = frozenset({"completed", "canceled"})
CLOSED_INITIATIVE_STATUSES: Final = frozenset({"Completed", "Canceled"})
OPEN_SESSION_STATUSES: Final = frozenset({"pending", "active", "awaitingInput"})
EPHEMERAL_KINDS: Final = frozenset({ActivityKind.THOUGHT, ActivityKind.ACTION})

type Locate = Callable[[Mapping[str, object]], Mapping[str, object]]


class LinearTracker:
    """A `Tracker` over Linear's GraphQL API.

    It acts as whatever the client's token represents. Installed with `actor=app`, that
    is the app user, which receives delegated issues and owns native agent sessions.
    """

    def __init__(self, client: LinearClient) -> None:
        """Create a tracker.

        Args:
            client: The client that sends GraphQL operations to Linear.
        """
        self._client = client
        self._me: Actor | None = None
        self._issue_ids: dict[IssueKey, str] = {}
        self._sessions: dict[IssueKey, AgentSessionRef] = {}

    @property
    def capabilities(self) -> frozenset[TrackerCapability]:
        """The optional features Linear supports natively: agent sessions and delegation."""
        return frozenset({TrackerCapability.AGENT_SESSIONS, TrackerCapability.DELEGATION})

    async def whoami(self) -> Actor:
        """Return the user or app user the token acts as.

        Returns:
            The actor, fetched once and then cached.
        """
        if self._me is None:
            data = await self._client.execute("Viewer", queries.VIEWER)
            self._me = _actor(field_object(data, "viewer"))
        return self._me

    async def get_issue(self, key: IssueKey) -> Issue:
        """Fetch a single issue.

        Args:
            key: The issue's identifier, such as "ENG-12".

        Returns:
            The issue.

        Raises:
            KeyError: If Linear has no such issue.
        """
        data = await self._client.execute("Issue", queries.ISSUE, {"id": key})
        node = field_optional_object(data, "issue")
        if node is None:
            raise LinearNotFoundError(key)
        return self._issue(node)

    async def list_scope(self, scope: Scope) -> Sequence[Issue]:
        """List the open issues inside a scope.

        Args:
            scope: The scope to list.

        Returns:
            Every issue in the scope whose state is neither completed nor canceled.
        """
        nodes = await self._paginate(
            "Issues", queries.ISSUES, {"filter": _scope_filter(scope)}, _root, "issues"
        )
        issues = [self._issue(node) for node in nodes]
        return [issue for issue in issues if scope.contains(issue)]

    async def list_comments(self, key: IssueKey) -> Sequence[Comment]:
        """List an issue's comments.

        Args:
            key: The issue whose comments to list.

        Returns:
            The comments, oldest first.

        Raises:
            KeyError: If Linear has no such issue.
        """
        nodes = await self._paginate(
            "IssueComments", queries.ISSUE_COMMENTS, {"id": key}, _issue_of(key), "comments"
        )
        comments = [_comment(key, node) for node in nodes]
        return sorted(comments, key=lambda comment: comment.created_at)

    async def comment(self, key: IssueKey, body: str, *, parent_id: str | None = None) -> Comment:
        """Post a comment on an issue.

        Args:
            key: The issue to comment on.
            body: The comment's text, as Markdown.
            parent_id: The comment to reply to, or None for a top-level comment.

        Returns:
            The posted comment.

        Raises:
            KeyError: If Linear has no such issue.
        """
        comment_input: dict[str, object] = {"issueId": await self._issue_id(key), "body": body}
        if parent_id is not None:
            comment_input["parentId"] = parent_id
        data = await self._client.execute(
            "CommentCreate", queries.COMMENT_CREATE, {"input": comment_input}
        )
        payload = _succeeded("commentCreate", data)
        return _comment(key, field_object(payload, "comment"))

    async def set_status(self, key: IssueKey, category: StatusCategory) -> Issue:
        """Move an issue to its team's first workflow state in a category.

        Args:
            key: The issue to move.
            category: The workflow stage to move it to.

        Returns:
            The issue after the move.

        Raises:
            KeyError: If Linear has no such issue.
            ValueError: If the issue's team has no state in the category.
        """
        data = await self._client.execute("TeamStates", queries.TEAM_STATES, {"id": key})
        issue = field_optional_object(data, "issue")
        if issue is None:
            raise LinearNotFoundError(key)
        states = connection_nodes(field_object(issue, "team"), "states")
        matching = [state for state in states if _category(field_str(state, "type")) is category]
        if not matching:
            msg = f"the team of {key} has no {category.value} state"
            raise ValueError(msg)
        state = min(matching, key=lambda candidate: field_float(candidate, "position"))
        updated = await self._client.execute(
            "IssueUpdate",
            queries.ISSUE_UPDATE,
            {"id": field_str(issue, "id"), "input": {"stateId": field_str(state, "id")}},
        )
        return self._issue(field_object(_succeeded("issueUpdate", updated), "issue"))

    async def attach_link(self, key: IssueKey, url: str, title: str) -> None:
        """Attach a link to an issue unless the issue already holds it.

        Args:
            key: The issue to attach the link to.
            url: The link's target.
            title: The link's display text.

        Raises:
            KeyError: If Linear has no such issue.
        """
        data = await self._client.execute(
            "IssueAttachments", queries.ISSUE_ATTACHMENTS, {"id": key, "url": url}
        )
        issue = field_optional_object(data, "issue")
        if issue is None:
            raise LinearNotFoundError(key)
        if connection_nodes(issue, "attachments"):
            return
        linked = await self._client.execute(
            "AttachmentLinkUrl",
            queries.ATTACHMENT_LINK_URL,
            {"issueId": field_str(issue, "id"), "url": url, "title": title},
        )
        _succeeded("attachmentLinkURL", linked)

    async def list_documents(self, project_id: str) -> Sequence[Document]:
        """List the documents of a project, or of an initiative if no project matches.

        Args:
            project_id: The project or initiative whose documents to list.

        Returns:
            The documents, with their content.

        Raises:
            KeyError: If Linear has neither a project nor an initiative with the ID.
        """
        try:
            nodes = await self._paginate(
                "ProjectDocuments",
                queries.PROJECT_DOCUMENTS,
                {"id": project_id},
                _child("project", project_id),
                "documents",
            )
        except LinearNotFoundError:
            nodes = await self._paginate(
                "InitiativeDocuments",
                queries.INITIATIVE_DOCUMENTS,
                {"id": project_id},
                _child("initiative", project_id),
                "documents",
            )
        return [
            Document(
                document_id=field_str(node, "id"),
                title=field_str(node, "title"),
                content=field_optional_str(node, "content") or "",
            )
            for node in nodes
        ]

    async def list_projects(self) -> Sequence[TrackerProject]:
        """List the workspace's unarchived projects, open and closed.

        Returns:
            The projects, in Linear's order.
        """
        nodes = await self._paginate("Projects", queries.PROJECTS, {}, _root, "projects")
        return [
            TrackerProject(
                project_id=field_str(node, "id"),
                name=field_str(node, "name"),
                state=_scope_state(
                    node,
                    closed=field_str(field_object(node, "status"), "type")
                    in CLOSED_PROJECT_STATUS_TYPES,
                ),
            )
            for node in nodes
        ]

    async def list_initiatives(self) -> Sequence[TrackerInitiative]:
        """List the workspace's unarchived initiatives, open and closed, with their projects.

        Returns:
            The initiatives, in Linear's order.
        """
        nodes = await self._paginate("Initiatives", queries.INITIATIVES, {}, _root, "initiatives")
        initiatives: list[TrackerInitiative] = []
        for node in nodes:
            initiative_id = field_str(node, "id")
            projects = connection_nodes(node, "projects")
            after = connection_next_cursor(node, "projects")
            if after is not None:
                projects += await self._paginate(
                    "InitiativeProjects",
                    queries.INITIATIVE_PROJECTS,
                    {"id": initiative_id},
                    _child("initiative", initiative_id),
                    "projects",
                    after=after,
                )
            initiatives.append(
                TrackerInitiative(
                    initiative_id=initiative_id,
                    name=field_str(node, "name"),
                    state=_scope_state(
                        node, closed=field_str(node, "status") in CLOSED_INITIATIVE_STATUSES
                    ),
                    project_ids=frozenset(field_str(project, "id") for project in projects),
                )
            )
        return initiatives

    async def open_agent_session(self, key: IssueKey) -> AgentSessionRef:
        """Reuse this app's open agent session on an issue, or start one.

        An open session is one Linear reports as pending, active or awaiting input, among
        the most recently updated sessions the app can see.

        Args:
            key: The issue the session is for.

        Returns:
            The session.

        Raises:
            KeyError: If Linear has no such issue.
        """
        cached = self._sessions.get(key)
        if cached is not None:
            return cached
        issue_id = await self._issue_id(key)
        me = await self.whoami()
        session = await self._find_open_session(key, me) or await self._create_session(
            key, issue_id
        )
        self._sessions[key] = session
        return session

    async def post_activity(self, session: AgentSessionRef, activity: AgentActivity) -> None:
        """Publish an activity into a native Linear agent session.

        Only thoughts and actions can be ephemeral on Linear, so the flag is dropped for
        other kinds. An action's first line is its verb and the rest is its parameter.

        Args:
            session: The session to report into.
            activity: The progress to report.

        Raises:
            KeyError: If Linear has no such session.
        """
        activity_input: dict[str, object] = {
            "agentSessionId": session.session_id,
            "content": _activity_content(activity),
        }
        if activity.ephemeral and activity.kind in EPHEMERAL_KINDS:
            activity_input["ephemeral"] = True
        data = await self._client.execute(
            "AgentActivityCreate", queries.AGENT_ACTIVITY_CREATE, {"input": activity_input}
        )
        _succeeded("agentActivityCreate", data)

    async def _find_open_session(self, key: IssueKey, me: Actor) -> AgentSessionRef | None:
        """Find this app's most recently updated open session on an issue.

        Args:
            key: The issue's identifier.
            me: The app user that must own the session.

        Returns:
            The session, or None if none of the recent sessions match.
        """
        data = await self._client.execute("AgentSessions", queries.AGENT_SESSIONS)
        for node in connection_nodes(data, "agentSessions"):
            issue = field_optional_object(node, "issue")
            if (
                issue is not None
                and field_str(issue, "identifier") == key
                and field_str(field_object(node, "appUser"), "id") == me.actor_id
                and field_str(node, "status") in OPEN_SESSION_STATUSES
            ):
                return AgentSessionRef(session_id=field_str(node, "id"), issue=key)
        return None

    async def _create_session(self, key: IssueKey, issue_id: str) -> AgentSessionRef:
        """Start a new agent session on an issue.

        Args:
            key: The issue's identifier.
            issue_id: The issue's UUID.

        Returns:
            The new session.
        """
        data = await self._client.execute(
            "AgentSessionCreateOnIssue",
            queries.AGENT_SESSION_CREATE_ON_ISSUE,
            {"input": {"issueId": issue_id}},
        )
        payload = _succeeded("agentSessionCreateOnIssue", data)
        return AgentSessionRef(
            session_id=field_str(field_object(payload, "agentSession"), "id"), issue=key
        )

    async def _issue_id(self, key: IssueKey) -> str:
        """Resolve an issue's identifier to its UUID.

        Args:
            key: The issue's identifier.

        Returns:
            The issue's UUID, fetched once and then cached.

        Raises:
            LinearNotFoundError: If Linear has no such issue.
        """
        cached = self._issue_ids.get(key)
        if cached is not None:
            return cached
        data = await self._client.execute("IssueId", queries.ISSUE_ID, {"id": key})
        issue = field_optional_object(data, "issue")
        if issue is None:
            raise LinearNotFoundError(key)
        issue_id = field_str(issue, "id")
        self._issue_ids[key] = issue_id
        return issue_id

    def _issue(self, node: Mapping[str, object]) -> Issue:
        """Convert an issue node and remember its UUID.

        Args:
            node: The issue node.

        Returns:
            The issue.
        """
        issue = _issue(node)
        self._issue_ids[issue.key] = field_str(node, "id")
        return issue

    async def _paginate(  # noqa: PLR0913
        self,
        operation: str,
        query: str,
        variables: Mapping[str, object],
        locate: Locate,
        connection: str,
        *,
        after: str | None = None,
    ) -> list[Mapping[str, object]]:
        """Read every page of a connection.

        Args:
            operation: The operation's name.
            query: The GraphQL document, which takes an `$after` cursor.
            variables: The operation's other variables.
            locate: Finds the object that holds the connection in a response's data.
            connection: The connection field's name.
            after: The cursor to start after, or None to start from the first page.

        Returns:
            The nodes of every page, in order.
        """
        nodes: list[Mapping[str, object]] = []
        cursor = after
        while True:
            data = await self._client.execute(operation, query, {**variables, "after": cursor})
            holder = locate(data)
            nodes += connection_nodes(holder, connection)
            cursor = connection_next_cursor(holder, connection)
            if cursor is None:
                return nodes


def _root(data: Mapping[str, object]) -> Mapping[str, object]:
    """Return a response's data object, for connections at the query root.

    Args:
        data: The response's data object.

    Returns:
        The same object.
    """
    return data


def _child(field: str, entity_id: str) -> Locate:
    """Make a locator for a connection under a nullable root field.

    Args:
        field: The root field holding the connection, such as "project".
        entity_id: The requested entity's ID, for the not-found error.

    Returns:
        A function that returns the root field's object.
    """

    def locate(data: Mapping[str, object]) -> Mapping[str, object]:
        """Return the root field's object.

        Args:
            data: The response's data object.

        Returns:
            The root field's object.

        Raises:
            LinearNotFoundError: If the root field is null.
        """
        holder = field_optional_object(data, field)
        if holder is None:
            msg = f"{field} {entity_id}"
            raise LinearNotFoundError(msg)
        return holder

    return locate


def _issue_of(key: IssueKey) -> Locate:
    """Make a locator for a connection under an issue.

    Args:
        key: The issue's identifier.

    Returns:
        A function that returns the issue's object.
    """
    return _child("issue", key)


def _scope_filter(scope: Scope) -> dict[str, object]:
    """Build the Linear issue filter for a scope's open issues.

    Args:
        scope: The scope to filter by.

    Returns:
        An `IssueFilter` value.
    """
    issue_filter: dict[str, object] = {"state": {"type": {"nin": list(CLOSED_STATE_TYPES)}}}
    if scope.team_keys:
        issue_filter["team"] = {"key": {"in": sorted(scope.team_keys)}}
    if scope.project_ids:
        issue_filter["project"] = {"id": {"in": sorted(scope.project_ids)}}
    if scope.labels:
        issue_filter["labels"] = {"some": {"name": {"in": sorted(scope.labels)}}}
    return issue_filter


def _category(state_type: str) -> StatusCategory:
    """Map a Linear workflow state type to a status category.

    Args:
        state_type: The state's type, such as "started".

    Returns:
        The status category.

    Raises:
        LinearResponseError: If the type is not one Linear documents.
    """
    category = LINEAR_STATE_TYPES.get(state_type)
    if category is None:
        msg = f"unknown Linear workflow state type {state_type!r}"
        raise LinearResponseError(msg)
    return category


def _actor(node: Mapping[str, object]) -> Actor:
    """Convert a user node.

    Args:
        node: The user node.

    Returns:
        The actor, an app if the user is an app user.
    """
    return Actor(
        actor_id=field_str(node, "id"),
        name=field_str(node, "displayName"),
        kind=ActorKind.APP if field_bool(node, "app") else ActorKind.HUMAN,
    )


def _optional_actor(node: Mapping[str, object], key: str) -> Actor | None:
    """Convert a nullable user field.

    Args:
        node: The object holding the field.
        key: The field's name.

    Returns:
        The actor, or None if the field is null.
    """
    user = field_optional_object(node, key)
    return None if user is None else _actor(user)


def _issue(node: Mapping[str, object]) -> Issue:
    """Convert an issue node.

    Args:
        node: The issue node.

    Returns:
        The issue.
    """
    state = field_object(node, "state")
    project = field_optional_object(node, "project")
    parent = field_optional_object(node, "parent")
    return Issue(
        key=IssueKey(field_str(node, "identifier")),
        title=field_str(node, "title"),
        status=Status(name=field_str(state, "name"), category=_category(field_str(state, "type"))),
        body=field_optional_str(node, "description") or "",
        url=field_optional_str(node, "url") or "",
        assignee=_optional_actor(node, "assignee"),
        delegate=_optional_actor(node, "delegate"),
        labels=tuple(field_str(label, "name") for label in connection_nodes(node, "labels")),
        project_id=None if project is None else field_str(project, "id"),
        parent=None if parent is None else IssueKey(field_str(parent, "identifier")),
    )


def _comment_author(node: Mapping[str, object]) -> Actor:
    """Work out who wrote a comment.

    Args:
        node: The comment node.

    Returns:
        The user, else the integration bot, else the external user who wrote it.
    """
    user = _optional_actor(node, "user")
    if user is not None:
        return user
    bot = field_optional_object(node, "botActor")
    if bot is not None:
        name = field_optional_str(bot, "name") or "bot"
        return Actor(actor_id=field_optional_str(bot, "id") or name, name=name, kind=ActorKind.APP)
    external = field_optional_object(node, "externalUser")
    if external is not None:
        return Actor(actor_id=field_str(external, "id"), name=field_str(external, "displayName"))
    return Actor(actor_id="unknown", name="unknown")


def _comment(key: IssueKey, node: Mapping[str, object]) -> Comment:
    """Convert a comment node.

    Args:
        key: The issue the comment is on.
        node: The comment node.

    Returns:
        The comment.
    """
    parent = field_optional_object(node, "parent")
    return Comment(
        comment_id=field_str(node, "id"),
        issue=key,
        author=_comment_author(node),
        body=field_str(node, "body"),
        created_at=field_datetime(node, "createdAt"),
        parent_id=None if parent is None else field_str(parent, "id"),
    )


def _scope_state(node: Mapping[str, object], *, closed: bool) -> TrackerScopeState:
    """Work out the state of a project or initiative.

    Args:
        node: The project or initiative node.
        closed: Whether its status is completed or canceled.

    Returns:
        Archived if it is archived, else closed or open.
    """
    if field_optional_str(node, "archivedAt") is not None:
        return TrackerScopeState.ARCHIVED
    return TrackerScopeState.CLOSED if closed else TrackerScopeState.OPEN


def _activity_content(activity: AgentActivity) -> dict[str, str]:
    """Build the content of a Linear agent activity.

    Args:
        activity: The activity to publish.

    Returns:
        The content object, with an action split into its verb and parameter.
    """
    if activity.kind is ActivityKind.ACTION:
        action, _, parameter = activity.body.partition("\n")
        return {"type": "action", "action": action.strip(), "parameter": parameter.strip()}
    return {"type": activity.kind.value, "body": activity.body}


def _succeeded(field: str, data: Mapping[str, object]) -> Mapping[str, object]:
    """Read a mutation payload and check that it succeeded.

    Args:
        field: The mutation's field name.
        data: The response's data object.

    Returns:
        The mutation's payload.

    Raises:
        LinearError: If Linear reports that the mutation did not succeed.
    """
    payload = field_object(data, field)
    if not field_bool(payload, "success"):
        msg = f"Linear {field} did not succeed"
        raise LinearError(msg)
    return payload
