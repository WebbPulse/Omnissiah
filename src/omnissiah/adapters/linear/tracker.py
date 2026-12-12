"""The Linear `Tracker`, acting as an OAuth app actor with native agent sessions."""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Final

from omnissiah.adapters.linear import queries
from omnissiah.adapters.linear.client import LinearError, LinearNotFoundError
from omnissiah.adapters.linear.nodes import (
    actor_from_node,
    comment_from_node,
    issue_from_node,
    scope_filter,
    state_category,
)
from omnissiah.adapters.linear.parse import (
    as_list,
    as_object,
    connection_next_cursor,
    connection_nodes,
    field_bool,
    field_datetime,
    field_float,
    field_id,
    field_object,
    field_optional_object,
    field_optional_str,
    field_str,
)
from omnissiah.core.directive import directive_from_description, extract_directive
from omnissiah.core.manifest import TrackerScopeKind
from omnissiah.core.models import (
    ActivityKind,
    Actor,
    AgentSessionRef,
    Comment,
    Document,
    Issue,
    IssueKey,
    IssuePriority,
    RelationKind,
    StatusCategory,
    TrackerCapability,
    check_session_update,
)
from omnissiah.core.registry import TrackerInitiative, TrackerProject, TrackerScopeState
from omnissiah.core.team_scopes import project_phase

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime

    from omnissiah.adapters.linear.client import LinearClient
    from omnissiah.core.manifest import TrackerScope
    from omnissiah.core.models import (
        AgentActivity,
        Directive,
        FileUpload,
        IssueDraft,
        PlanStep,
        Scope,
        SessionLink,
    )

DIRECTIVE_QUERIES: Final = {
    TrackerScopeKind.PROJECT: ("ProjectDirective", queries.PROJECT_DIRECTIVE, "project"),
    TrackerScopeKind.INITIATIVE: (
        "InitiativeDirective",
        queries.INITIATIVE_DIRECTIVE,
        "initiative",
    ),
}
CLOSED_PROJECT_STATUS_TYPES: Final = frozenset({"completed", "canceled"})
CLOSED_INITIATIVE_STATUSES: Final = frozenset({"Completed", "Canceled"})
OPEN_SESSION_STATUSES: Final = frozenset({"pending", "active", "awaitingInput"})
EPHEMERAL_KINDS: Final = frozenset({ActivityKind.THOUGHT, ActivityKind.ACTION})
TRIAGE_STATE_TYPE: Final = "triage"
BLOCKS_RELATION: Final = "blocks"
RELATED_RELATION: Final = "related"
UPLOAD_CACHE_CONTROL: Final = "public, max-age=31536000"
PRIORITIES: Final = {
    IssuePriority.NONE: 0,
    IssuePriority.URGENT: 1,
    IssuePriority.HIGH: 2,
    IssuePriority.MEDIUM: 3,
    IssuePriority.LOW: 4,
}

type Locate = Callable[[Mapping[str, object]], Mapping[str, object]]


class LinearTracker:
    """A `Tracker` over Linear's GraphQL API.

    It acts as whatever the client's token represents. Installed with `actor=app`, that
    is the app user, which receives delegated issues and owns native agent sessions.

    Linear's reads lag its writes: an `issue` query sent right after an `issueUpdate` can
    still answer the state from before it. The tracker remembers the issue each of its own
    writes returned, stamped with Linear's `updatedAt`, and `get_issue` answers that
    instead of a read stamped earlier, so a caller always reads its own writes. Comment
    edits are remembered the same way, and `list_comments` answers them in place of a
    listed comment stamped earlier. Relations it created are remembered too, so
    `relate_issues` never creates one again while Linear's read still omits it.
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
        self._written: dict[IssueKey, tuple[datetime, Issue]] = {}
        self._edited: dict[str, tuple[datetime, Comment]] = {}
        self._related: set[tuple[str, str, str]] = set()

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
            self._me = actor_from_node(field_object(data, "viewer"))
        return self._me

    async def get_issue(self, key: IssueKey) -> Issue:
        """Fetch a single issue.

        Args:
            key: The issue's identifier, such as "ENG-12".

        Returns:
            The issue, or the one this tracker's last write to it returned if Linear's read
            is stamped earlier than that write.

        Raises:
            KeyError: If Linear has no such issue.
        """
        data = await self._client.execute("Issue", queries.ISSUE, {"id": key})
        node = field_optional_object(data, "issue")
        if node is None:
            raise LinearNotFoundError(key)
        issue = self._issue(node)
        written = self._written.get(issue.key)
        if written is not None and field_datetime(node, "updatedAt") < written[0]:
            return written[1]
        return issue

    async def list_scope(self, scope: Scope) -> Sequence[Issue]:
        """List the open issues inside a scope.

        Args:
            scope: The scope to list.

        Returns:
            Every issue in the scope whose state is neither completed nor canceled.
        """
        nodes = await self._paginate(
            "Issues", queries.ISSUES, {"filter": scope_filter(scope)}, _root, "issues"
        )
        issues = [self._issue(node) for node in nodes]
        return [issue for issue in issues if scope.contains(issue)]

    async def list_comments(self, key: IssueKey) -> Sequence[Comment]:
        """List an issue's comments.

        Args:
            key: The issue whose comments to list.

        Returns:
            The comments, oldest first, each comment this tracker edited answered as its
            edit returned it if Linear's read is stamped earlier than that edit.

        Raises:
            KeyError: If Linear has no such issue.
        """
        nodes = await self._paginate(
            "IssueComments", queries.ISSUE_COMMENTS, {"id": key}, _issue_of(key), "comments"
        )
        comments = [self._listed_comment(key, node) for node in nodes]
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
        return comment_from_node(key, field_object(payload, "comment"))

    async def update_comment(self, key: IssueKey, comment_id: str, body: str) -> Comment:
        """Rewrite the body of a comment in place.

        Args:
            key: The issue the comment is on.
            comment_id: The comment to rewrite.
            body: The comment's new text, as Markdown.

        Returns:
            The comment after the edit.

        Raises:
            KeyError: If Linear has no such comment.
        """
        data = await self._client.execute(
            "CommentUpdate", queries.COMMENT_UPDATE, {"id": comment_id, "input": {"body": body}}
        )
        node = field_object(_succeeded("commentUpdate", data), "comment")
        comment = comment_from_node(key, node)
        self._edited[comment.comment_id] = (field_datetime(node, "updatedAt"), comment)
        return comment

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
        matching = [
            state for state in states if state_category(field_str(state, "type")) is category
        ]
        if not matching:
            msg = f"the team of {key} has no {category.value} state"
            raise ValueError(msg)
        state = min(
            matching,
            key=lambda candidate: (
                field_str(candidate, "type") == "duplicate",
                field_float(candidate, "position"),
            ),
        )
        updated = await self._client.execute(
            "IssueUpdate",
            queries.ISSUE_UPDATE,
            {"id": field_id(issue, "id"), "input": {"stateId": field_id(state, "id")}},
        )
        return self._written_issue(field_object(_succeeded("issueUpdate", updated), "issue"))

    async def move_to_project(self, key: IssueKey, project_id: str) -> Issue:
        """Move an issue into another project.

        Args:
            key: The issue to move.
            project_id: The project's UUID.

        Returns:
            The issue after the move.

        Raises:
            KeyError: If Linear has no such issue.
            LinearError: If Linear refuses the move.
        """
        updated = await self._client.execute(
            "IssueUpdate",
            queries.ISSUE_UPDATE,
            {"id": await self._issue_id(key), "input": {"projectId": project_id}},
        )
        return self._written_issue(field_object(_succeeded("issueUpdate", updated), "issue"))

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
            {"issueId": field_id(issue, "id"), "url": url, "title": title},
        )
        _succeeded("attachmentLinkURL", linked)

    async def create_issue(self, draft: IssueDraft) -> Issue:
        """Create an issue, creating any label the team cannot see first.

        A triage draft goes to the team's triage state when the team has triage turned
        on, and to the team's default state otherwise. A draft with a parent is filed as
        that issue's sub-issue.

        Args:
            draft: What to create, and where.

        Returns:
            The created issue.

        Raises:
            KeyError: If Linear has no team with the draft's key, or no issue with the
                draft's parent key.
        """
        labels = list(dict.fromkeys(draft.labels))
        data = await self._client.execute(
            "TeamForFiling", queries.TEAM_FOR_FILING, {"key": draft.team_key, "labels": labels}
        )
        teams = connection_nodes(data, "teams")
        if not teams:
            raise LinearNotFoundError(draft.team_key)
        team = teams[0]
        team_id = field_id(team, "id")
        label_ids = await self._label_ids(team_id, labels, connection_nodes(data, "issueLabels"))
        issue_input: dict[str, object] = {
            "teamId": team_id,
            "title": draft.title,
            "description": draft.body,
            "priority": PRIORITIES[draft.priority],
            "labelIds": label_ids,
        }
        if draft.triage and field_bool(team, "triageEnabled"):
            triage = [
                state
                for state in connection_nodes(team, "states")
                if field_str(state, "type") == TRIAGE_STATE_TYPE
            ]
            if triage:
                state = min(triage, key=lambda candidate: field_float(candidate, "position"))
                issue_input["stateId"] = field_id(state, "id")
        if draft.project_id is not None:
            issue_input["projectId"] = draft.project_id
        if draft.parent is not None:
            issue_input["parentId"] = await self._issue_id(draft.parent)
        created = await self._client.execute(
            "IssueCreate", queries.ISSUE_CREATE, {"input": issue_input}
        )
        return self._written_issue(field_object(_succeeded("issueCreate", created), "issue"))

    async def relate_issues(self, issue: IssueKey, target: IssueKey, kind: RelationKind) -> None:
        """Relate one issue to another unless Linear already holds the relation.

        Linear stores `blocks` and `related` relations once and shows each from both
        issues, so `blocked_by` is written as the target blocking the issue. A relation
        this tracker created counts as held even when Linear's read still omits it.

        Args:
            issue: The issue the relation is read from.
            target: The other issue.
            kind: How `issue` relates to `target`.

        Raises:
            KeyError: If Linear has no such issue or target.
            ValueError: If the issue and the target are the same issue.
        """
        if issue == target:
            msg = f"issue {issue} cannot be related to itself"
            raise ValueError(msg)
        data = await self._client.execute("IssueRelations", queries.ISSUE_RELATIONS, {"id": issue})
        node = field_optional_object(data, "issue")
        if node is None:
            raise LinearNotFoundError(issue)
        issue_id = field_id(node, "id")
        target_id = await self._issue_id(target)
        outgoing = {
            (field_str(relation, "type"), field_id(field_object(relation, "relatedIssue"), "id"))
            for relation in connection_nodes(node, "relations")
        }
        incoming = {
            (field_str(relation, "type"), field_id(field_object(relation, "issue"), "id"))
            for relation in connection_nodes(node, "inverseRelations")
        }
        if kind is RelationKind.BLOCKS:
            held = (BLOCKS_RELATION, target_id) in outgoing
            source, related, relation_type = issue_id, target_id, BLOCKS_RELATION
        elif kind is RelationKind.BLOCKED_BY:
            held = (BLOCKS_RELATION, target_id) in incoming
            source, related, relation_type = target_id, issue_id, BLOCKS_RELATION
        else:
            held = (RELATED_RELATION, target_id) in outgoing | incoming
            source, related, relation_type = issue_id, target_id, RELATED_RELATION
        if held or self._created_relation(source, related, relation_type):
            return
        created = await self._client.execute(
            "IssueRelationCreate",
            queries.ISSUE_RELATION_CREATE,
            {"input": {"issueId": source, "relatedIssueId": related, "type": relation_type}},
        )
        _succeeded("issueRelationCreate", created)
        self._related.add((source, related, relation_type))

    def _created_relation(self, source: str, related: str, relation_type: str) -> bool:
        """Report whether this tracker already created a relation.

        Args:
            source: The Linear id of the issue the relation is stored on.
            related: The Linear id of the other issue.
            relation_type: Linear's relation type, `blocks` or `related`.

        Returns:
            True if this tracker created the relation, in either direction for `related`.
        """
        if (source, related, relation_type) in self._related:
            return True
        return relation_type == RELATED_RELATION and (related, source, relation_type) in (
            self._related
        )

    async def upload_attachment(self, key: IssueKey, upload: FileUpload) -> str:
        """Upload a file to Linear's storage and attach it to an issue.

        Args:
            key: The issue to attach the file to.
            upload: The file.

        Returns:
            The uploaded file's asset URL.

        Raises:
            KeyError: If Linear has no such issue.
        """
        issue_id = await self._issue_id(key)
        data = await self._client.execute(
            "FileUpload",
            queries.FILE_UPLOAD,
            {
                "contentType": upload.content_type,
                "filename": upload.filename,
                "size": len(upload.data),
            },
        )
        target = field_object(_succeeded("fileUpload", data), "uploadFile")
        headers = {"Content-Type": upload.content_type, "Cache-Control": UPLOAD_CACHE_CONTROL}
        for header in as_list(target.get("headers"), "an upload's headers"):
            entry = as_object(header, "an upload header")
            headers[field_str(entry, "key")] = field_str(entry, "value")
        await self._client.put_file(field_str(target, "uploadUrl"), upload.data, headers)
        asset_url = field_str(target, "assetUrl")
        attached = await self._client.execute(
            "AttachmentCreate",
            queries.ATTACHMENT_CREATE,
            {"input": {"issueId": issue_id, "url": asset_url, "title": upload.filename}},
        )
        _succeeded("attachmentCreate", attached)
        return asset_url

    async def scope_directive(self, scope: TrackerScope) -> Directive | None:
        """Read the directive in a project's or initiative's long-form description.

        Its authors are the actors of the newest entry in the description's content
        history. They count as human only if that entry is at least as new as the
        description's last edit and every actor is an active, non-guest user that is not
        an app; an edit the history does not yet show leaves the author unknown.

        Args:
            scope: The project or initiative.

        Returns:
            The directive, or None if the scope is ad hoc or the description has no
            non-empty `Agent directive` section.

        Raises:
            KeyError: If Linear has no such project or initiative.
        """
        if scope.kind not in DIRECTIVE_QUERIES:
            return None
        operation, query, field = DIRECTIVE_QUERIES[scope.kind]
        data = await self._client.execute(operation, query, {"id": scope.id})
        node = _child(field, scope.id)(data)
        content = field_optional_object(node, "documentContent")
        updated_at = (
            field_datetime(node, "updatedAt")
            if content is None
            else field_datetime(content, "updatedAt")
        )
        description = field_optional_str(node, "content")
        authors: tuple[str, ...] = ()
        human = False
        if content is not None and extract_directive(description) is not None:
            authors = await self._latest_editors(field_id(content, "id"), updated_at)
            human = bool(authors) and await self._all_human(authors)
        return directive_from_description(
            description,
            updated_at=updated_at,
            author_ids=authors,
            author_is_human=human,
            url=field_str(node, "url"),
        )

    async def _latest_editors(self, content_id: str, updated_at: datetime) -> tuple[str, ...]:
        """Name the users whose edits made a description's current content.

        Args:
            content_id: The description's document content.
            updated_at: When the description was last edited.

        Returns:
            The actors of the newest history entry, or empty if the history has none or
            does not yet include the last edit.
        """
        data = await self._client.execute(
            "DocumentContentHistory", queries.DOCUMENT_CONTENT_HISTORY, {"id": content_id}
        )
        history = as_list(
            _succeeded("documentContentHistory", data).get("history"), "a content history"
        )
        if not history:
            return ()
        newest = as_object(history[0], "a content history entry")
        if field_datetime(newest, "contentDataSnapshotAt") < updated_at:
            return ()
        return tuple(
            str(actor) for actor in as_list(newest.get("actorIds"), "a history entry's actors")
        )

    async def _all_human(self, user_ids: tuple[str, ...]) -> bool:
        """Check that users are all active, non-guest human members of the workspace.

        Args:
            user_ids: The users.

        Returns:
            Whether every one is a user Linear knows that is active, not a guest and not
            an app.
        """
        data = await self._client.execute(
            "DirectiveAuthors", queries.DIRECTIVE_AUTHORS, {"ids": list(user_ids)}
        )
        humans = {
            field_id(user, "id")
            for user in connection_nodes(data, "users")
            if field_bool(user, "active")
            and not field_bool(user, "app")
            and not field_bool(user, "guest")
        }
        return humans >= set(user_ids)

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
                document_id=field_id(node, "id"),
                title=field_str(node, "title"),
                content=field_optional_str(node, "content") or "",
            )
            for node in nodes
        ]

    async def list_projects(self) -> Sequence[TrackerProject]:
        """List the workspace's unarchived projects, open and closed.

        Linear's `projects` connection leaves archived projects out unless asked to include
        them, so an archived project drops off the list and its SME is retired.

        Returns:
            The projects, in Linear's order, each with its phase, team keys and labels.
        """
        nodes = await self._paginate("Projects", queries.PROJECTS, {}, _root, "projects")
        projects: list[TrackerProject] = []
        for node in nodes:
            status = field_str(field_object(node, "status"), "type")
            projects.append(
                TrackerProject(
                    project_id=field_id(node, "id"),
                    name=field_str(node, "name"),
                    state=_scope_state(node, closed=status in CLOSED_PROJECT_STATUS_TYPES),
                    phase=project_phase(status),
                    team_keys=_connection_strings(node, "teams", "key"),
                    labels=_connection_strings(node, "labels", "name"),
                )
            )
        return projects

    async def list_initiatives(self) -> Sequence[TrackerInitiative]:
        """List the workspace's unarchived initiatives, open and closed, with their projects.

        Linear gives an initiative no team, so its lead team is the one that owns most of
        its projects, or None when no single team does.

        Returns:
            The initiatives, in Linear's order.
        """
        nodes = await self._paginate("Initiatives", queries.INITIATIVES, {}, _root, "initiatives")
        initiatives: list[TrackerInitiative] = []
        project_teams: dict[str, frozenset[str]] | None = None
        for node in nodes:
            initiative_id = field_id(node, "id")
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
            project_ids = frozenset(field_id(project, "id") for project in projects)
            if project_ids and project_teams is None:
                project_teams = {
                    project.project_id: project.team_keys for project in await self.list_projects()
                }
            initiatives.append(
                TrackerInitiative(
                    initiative_id=initiative_id,
                    name=field_str(node, "name"),
                    state=_scope_state(
                        node, closed=field_str(node, "status") in CLOSED_INITIATIVE_STATUSES
                    ),
                    project_ids=project_ids,
                    lead_team_key=_majority_team_key(project_ids, project_teams or {}),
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
        other kinds. An action is published with its structured fields; one built without
        them is published with its body as the action and an empty parameter.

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

    async def update_agent_session(
        self,
        session: AgentSessionRef,
        *,
        external_urls: Sequence[SessionLink] = (),
        plan: Sequence[PlanStep] | None = None,
        summary: str | None = None,
    ) -> None:
        """Show links, a plan or a summary on a native Linear agent session.

        Sends one `agentSessionUpdate` with only the fields given, and nothing at all when
        none are. Links are added, so links the session already shows are kept.

        Args:
            session: The session to update.
            external_urls: Links to add to the session.
            plan: The plan to show in place of the current one, or None to keep it.
            summary: The session's one-line title, or None to keep it.

        Raises:
            KeyError: If Linear has no such session.
            ValueError: If `plan` is empty, or `summary` is blank or spans lines.
        """
        check_session_update(plan, summary)
        update: dict[str, object] = {}
        if external_urls:
            update["addedExternalUrls"] = [
                {"label": link.label, "url": link.url} for link in external_urls
            ]
        if plan is not None:
            update["plan"] = [
                {"content": step.content, "status": step.status.value} for step in plan
            ]
        if summary is not None:
            update["summary"] = summary
        if not update:
            return
        data = await self._client.execute(
            "AgentSessionUpdate",
            queries.AGENT_SESSION_UPDATE,
            {"id": session.session_id, "input": update},
        )
        _succeeded("agentSessionUpdate", data)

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
                and field_id(issue, "identifier") == key
                and field_id(field_object(node, "appUser"), "id") == me.actor_id
                and field_str(node, "status") in OPEN_SESSION_STATUSES
            ):
                return AgentSessionRef(session_id=field_id(node, "id"), issue=key)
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
            session_id=field_id(field_object(payload, "agentSession"), "id"), issue=key
        )

    async def _label_ids(
        self, team_id: str, names: Sequence[str], found: Sequence[Mapping[str, object]]
    ) -> list[str]:
        """Resolve label names to labels a team can use, creating the ones it lacks.

        Args:
            team_id: The team's UUID.
            names: The label names, without repeats.
            found: The workspace's labels with those names, team and workspace labels.

        Returns:
            The labels' UUIDs, in the order named. A team label wins over a workspace one.
        """
        usable: dict[str, str] = {}
        for label in found:
            owner = field_optional_object(label, "team")
            owner_id = None if owner is None else field_id(owner, "id")
            name = field_str(label, "name")
            if owner_id == team_id or (owner_id is None and name not in usable):
                usable[name] = field_id(label, "id")
        resolved: list[str] = []
        for name in names:
            label_id = usable.get(name)
            if label_id is None:
                data = await self._client.execute(
                    "IssueLabelCreate",
                    queries.ISSUE_LABEL_CREATE,
                    {"input": {"name": name, "teamId": team_id}},
                )
                payload = _succeeded("issueLabelCreate", data)
                label_id = field_id(field_object(payload, "issueLabel"), "id")
            resolved.append(label_id)
        return resolved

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
        issue_id = field_id(issue, "id")
        self._issue_ids[key] = issue_id
        return issue_id

    def _issue(self, node: Mapping[str, object]) -> Issue:
        """Convert an issue node and remember its UUID.

        Args:
            node: The issue node.

        Returns:
            The issue.
        """
        issue = issue_from_node(node)
        self._issue_ids[issue.key] = field_id(node, "id")
        return issue

    def _written_issue(self, node: Mapping[str, object]) -> Issue:
        """Convert the issue node a write returned and remember it for later reads.

        Args:
            node: The issue node, with its `updatedAt`.

        Returns:
            The issue.
        """
        issue = self._issue(node)
        self._written[issue.key] = (field_datetime(node, "updatedAt"), issue)
        return issue

    def _listed_comment(self, key: IssueKey, node: Mapping[str, object]) -> Comment:
        """Convert a listed comment node, preferring this tracker's own later edit of it.

        Args:
            key: The issue the comment is on.
            node: The comment node, with its `updatedAt`.

        Returns:
            The comment as listed, or as this tracker's edit returned it if the listing is
            stamped earlier than that edit.
        """
        comment = comment_from_node(key, node)
        edited = self._edited.get(comment.comment_id)
        if edited is not None and field_datetime(node, "updatedAt") < edited[0]:
            return edited[1]
        return comment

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


def _connection_strings(node: Mapping[str, object], key: str, field: str) -> frozenset[str]:
    """Read one string field from every node of an optional connection.

    Args:
        node: The object holding the connection.
        key: The connection field's name.
        field: The string field to read from each of its nodes.

    Returns:
        The values, or none when the connection is absent.
    """
    if node.get(key) is None:
        return frozenset()
    return frozenset(field_str(child, field) for child in connection_nodes(node, key))


def _majority_team_key(
    project_ids: frozenset[str], project_teams: Mapping[str, frozenset[str]]
) -> str | None:
    """Pick the team that owns the most of the given projects.

    Args:
        project_ids: The projects to count.
        project_teams: Each known project's team keys, by project id.

    Returns:
        The team's key, or None when no project has a team or the lead is tied.
    """
    counts = Counter(
        key for project_id in project_ids for key in project_teams.get(project_id, ())
    )
    ranked = counts.most_common(2)
    if not ranked:
        return None
    leader, top = ranked[0]
    if any(count == top for _, count in ranked[1:]):
        return None
    return leader


def _activity_content(activity: AgentActivity) -> dict[str, str]:
    """Build the content of a Linear agent activity.

    Args:
        activity: The activity to publish.

    Returns:
        The content object: an action's structured fields, or any other kind's body.
    """
    if activity.kind is ActivityKind.ACTION:
        content = {
            "type": "action",
            "action": activity.action if activity.action is not None else activity.body,
            "parameter": activity.parameter or "",
        }
        if activity.result is not None:
            content["result"] = activity.result
        return content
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
