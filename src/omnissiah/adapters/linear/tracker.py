"""The Linear `Tracker`, acting as an OAuth app actor with native agent sessions."""

from __future__ import annotations

from collections import Counter
from datetime import date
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
    LinearResponseError,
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
    IssueSummary,
    ProjectMilestone,
    ProjectStatus,
    RelationKind,
    Status,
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
        ProjectDraft,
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
DUPLICATE_RELATION: Final = "duplicate"
UPLOAD_CACHE_CONTROL: Final = "public, max-age=31536000"
PRIORITIES: Final = {
    IssuePriority.NONE: 0,
    IssuePriority.URGENT: 1,
    IssuePriority.HIGH: 2,
    IssuePriority.MEDIUM: 3,
    IssuePriority.LOW: 4,
}
PROJECT_STATUS_TYPES: Final = {
    ProjectStatus.BACKLOG: "backlog",
    ProjectStatus.PLANNED: "planned",
    ProjectStatus.STARTED: "started",
    ProjectStatus.PAUSED: "paused",
    ProjectStatus.COMPLETED: "completed",
    ProjectStatus.CANCELLED: "canceled",
}
TSHIRT_ESTIMATES: Final = {"XS": 1, "S": 2, "M": 3, "L": 5, "XL": 8, "XXL": 13, "XXXL": 21}
MIN_SEARCH_LENGTH: Final = 2
ARCHIVED_QUERIES: Final = {"issue": queries.ISSUE_ARCHIVED, "project": queries.PROJECT_ARCHIVED}
ARCHIVE_MUTATIONS: Final = {
    ("issue", True): queries.ISSUE_ARCHIVE,
    ("issue", False): queries.ISSUE_UNARCHIVE,
    ("project", True): queries.PROJECT_ARCHIVE,
    ("project", False): queries.PROJECT_UNARCHIVE,
}

type Locate = Callable[[Mapping[str, object]], Mapping[str, object]]


def _directed_relation(kind: RelationKind) -> str:
    """Name the Linear relation type a directed relation is stored as, from its source.

    Args:
        kind: `blocks` or `duplicate_of`.

    Returns:
        Linear's `duplicate` for `duplicate_of`, otherwise `blocks`.
    """
    return DUPLICATE_RELATION if kind is RelationKind.DUPLICATE_OF else BLOCKS_RELATION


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

    async def move_to_project(
        self, key: IssueKey, project_id: str, *, milestone_id: str | None = None
    ) -> Issue:
        """Move an issue into another project.

        Args:
            key: The issue to move.
            project_id: The project's UUID.
            milestone_id: The UUID of the project milestone to put it in, or None for none.

        Returns:
            The issue after the move.

        Raises:
            KeyError: If Linear has no such issue.
            LinearError: If Linear refuses the move.
        """
        issue_input: dict[str, object] = {"projectId": project_id}
        if milestone_id is not None:
            issue_input["projectMilestoneId"] = milestone_id
        updated = await self._client.execute(
            "IssueUpdate",
            queries.ISSUE_UPDATE,
            {"id": await self._issue_id(key), "input": issue_input},
        )
        return self._written_issue(field_object(_succeeded("issueUpdate", updated), "issue"))

    async def update_issue(  # noqa: PLR0913
        self,
        key: IssueKey,
        *,
        title: str | None = None,
        body: str | None = None,
        priority: IssuePriority | None = None,
        labels: Sequence[str] | None = None,
        estimate: str | None = None,
    ) -> Issue:
        """Edit an issue, sending only the fields given, and creating labels its team lacks.

        Args:
            key: The issue to edit.
            title: The new title, or None to keep it.
            body: The new description, as Markdown, or None to keep it.
            priority: The new priority, or None to keep it.
            labels: The label names to replace the issue's labels with, or None to keep them.
            estimate: The new estimate in points or as a T-shirt size, or None to keep it.

        Returns:
            The issue after the edit, or as read when no field is given.

        Raises:
            KeyError: If Linear has no such issue.
            ValueError: If the estimate is neither a whole number nor a T-shirt size.
        """
        issue_input: dict[str, object] = {}
        if estimate is not None:
            issue_input["estimate"] = _estimate_points(estimate)
        if title is not None:
            issue_input["title"] = title
        if body is not None:
            issue_input["description"] = body
        if priority is not None:
            issue_input["priority"] = PRIORITIES[priority]
        if labels is not None:
            names = list(dict.fromkeys(labels))
            data = await self._client.execute(
                "IssueForEdit", queries.ISSUE_FOR_EDIT, {"id": key, "labels": names}
            )
            issue = field_optional_object(data, "issue")
            if issue is None:
                raise LinearNotFoundError(key)
            self._issue_ids[key] = field_id(issue, "id")
            team_id = field_id(field_object(issue, "team"), "id")
            issue_input["labelIds"] = await self._label_ids(
                team_id, names, connection_nodes(data, "issueLabels")
            )
        if not issue_input:
            return await self.get_issue(key)
        updated = await self._client.execute(
            "IssueUpdate",
            queries.ISSUE_UPDATE,
            {"id": await self._issue_id(key), "input": issue_input},
        )
        return self._written_issue(field_object(_succeeded("issueUpdate", updated), "issue"))

    async def search_issues(self, team_key: str, query: str) -> Sequence[IssueSummary]:
        """Search a team's unarchived issues with Linear's full-text issue search.

        Args:
            team_key: The team's key, such as "ENG".
            query: The words to search for.

        Returns:
            Up to one page of matches, in Linear's relevance order, or none for a query
            shorter than two characters.

        Raises:
            KeyError: If Linear has no team with the key.
        """
        team_id = (await self._team_ids([team_key]))[team_key]
        term = query.strip()
        if len(term) < MIN_SEARCH_LENGTH:
            return ()
        data = await self._client.execute(
            "SearchIssues",
            queries.SEARCH_ISSUES,
            {"term": term, "filter": {"team": {"id": {"eq": team_id}}}},
        )
        return [_issue_summary(node) for node in connection_nodes(data, "searchIssues")]

    async def archive_issue(self, key: IssueKey) -> None:
        """Archive an issue unless it is already archived.

        Args:
            key: The issue to archive.

        Raises:
            KeyError: If Linear has no such issue.
        """
        await self._set_archived("issue", key, archive=True)

    async def unarchive_issue(self, key: IssueKey) -> None:
        """Restore an archived issue, leaving one that is not archived alone.

        Args:
            key: The issue to restore.

        Raises:
            KeyError: If Linear has no such issue.
        """
        await self._set_archived("issue", key, archive=False)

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
        on, and to the team's default state otherwise. A draft that names a status goes
        to the team's workflow state with that identifier or name. A draft with a parent
        is filed as that issue's sub-issue. A T-shirt estimate is stored as its points.

        Args:
            draft: What to create, and where.

        Returns:
            The created issue.

        Raises:
            KeyError: If Linear has no team with the draft's key, or no issue with the
                draft's parent key.
            ValueError: If the estimate is neither a whole number nor a T-shirt size, or
                the team has no workflow state the draft's status names.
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
        if draft.status is not None:
            issue_input["stateId"] = _named_state_id(
                connection_nodes(team, "states"), draft.team_key, draft.status
            )
        if draft.project_id is not None:
            issue_input["projectId"] = draft.project_id
        if draft.milestone_id is not None:
            issue_input["projectMilestoneId"] = draft.milestone_id
        if draft.estimate is not None:
            issue_input["estimate"] = _estimate_points(draft.estimate)
        if draft.parent is not None:
            issue_input["parentId"] = await self._issue_id(draft.parent)
        created = await self._client.execute(
            "IssueCreate", queries.ISSUE_CREATE, {"input": issue_input}
        )
        return self._written_issue(field_object(_succeeded("issueCreate", created), "issue"))

    async def relate_issues(self, issue: IssueKey, target: IssueKey, kind: RelationKind) -> None:
        """Relate one issue to another unless Linear already holds the relation.

        Linear stores `blocks`, `duplicate` and `related` relations once and shows each
        from both issues, so `blocked_by` and `duplicated_by` are written from the target.
        A relation this tracker created counts as held even when Linear's read omits it.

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
        match kind:
            case RelationKind.BLOCKS | RelationKind.DUPLICATE_OF:
                relation_type = _directed_relation(kind)
                held = (relation_type, target_id) in outgoing
                source, related = issue_id, target_id
            case RelationKind.BLOCKED_BY | RelationKind.DUPLICATED_BY:
                relation_type = _directed_relation(kind.inverse)
                held = (relation_type, target_id) in incoming
                source, related = target_id, issue_id
            case RelationKind.RELATES_TO:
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
            relation_type: Linear's relation type: `blocks`, `duplicate` or `related`.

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

    async def save_document(
        self, scope_id: str, title: str, content: str, document_id: str | None = None
    ) -> Document:
        """Create a document on a project, initiative or team, or rewrite one of its documents.

        The scope is tried as a project, then an initiative, as `list_documents` does,
        then as a team key. A new document is created with `projectId`, `initiativeId`
        or `teamId` to match. A rewrite of a project's or initiative's document first
        checks that the scope lists it, so an id from another scope is refused; a team's
        documents are not listed, so a team's rewrite is sent as is.

        Args:
            scope_id: The project or initiative UUID, or the team key, such as "ENG".
            title: The document's title.
            content: The document's Markdown.
            document_id: The scope's document to rewrite, or None to create one.

        Returns:
            The saved document.

        Raises:
            KeyError: If Linear has no such project, initiative, team or document, or the
                scope does not list the document.
        """
        field, target, listed = await self._document_scope(scope_id)
        if document_id is None:
            document_input = {"title": title, "content": content, field: target}
            data = await self._client.execute(
                "DocumentCreate", queries.DOCUMENT_CREATE, {"input": document_input}
            )
            node = field_object(_succeeded("documentCreate", data), "document")
        else:
            if listed is not None and document_id not in listed:
                msg = f"document {document_id} on {scope_id}"
                raise LinearNotFoundError(msg)
            data = await self._client.execute(
                "DocumentUpdate",
                queries.DOCUMENT_UPDATE,
                {"id": document_id, "input": {"title": title, "content": content}},
            )
            node = field_object(_succeeded("documentUpdate", data), "document")
        return Document(
            document_id=field_id(node, "id"),
            title=field_str(node, "title"),
            content=field_optional_str(node, "content") or "",
        )

    async def _document_scope(self, scope_id: str) -> tuple[str, str, frozenset[str] | None]:
        """Find whether an id is a project, an initiative or a team key.

        Args:
            scope_id: The project or initiative UUID, or the team key.

        Returns:
            The `DocumentCreateInput` field that scopes a document to it, the UUID to set
            that field to, and the ids of the scope's documents, or None for a team.

        Raises:
            LinearNotFoundError: If no project, initiative or team matches.
        """
        listed = await self._listed_document_ids(
            "ProjectDocuments", queries.PROJECT_DOCUMENTS, "project", scope_id
        )
        if listed is not None:
            return "projectId", scope_id, listed
        listed = await self._listed_document_ids(
            "InitiativeDocuments", queries.INITIATIVE_DOCUMENTS, "initiative", scope_id
        )
        if listed is not None:
            return "initiativeId", scope_id, listed
        keys = list(dict.fromkeys((scope_id, scope_id.upper())))
        data = await self._client.execute("TeamsByKey", queries.TEAMS_BY_KEY, {"keys": keys})
        for team in connection_nodes(data, "teams"):
            if field_str(team, "key").casefold() == scope_id.casefold():
                return "teamId", field_id(team, "id"), None
        msg = f"project, initiative or team {scope_id}"
        raise LinearNotFoundError(msg)

    async def _listed_document_ids(
        self, operation: str, query: str, kind: str, scope_id: str
    ) -> frozenset[str] | None:
        """List the ids of a project's or initiative's documents.

        Args:
            operation: The listing's operation name, such as "ProjectDocuments".
            query: The listing query.
            kind: The root field holding the documents, "project" or "initiative".
            scope_id: The project or initiative UUID.

        Returns:
            The document ids, or None if Linear has no such entity.
        """
        try:
            nodes = await self._paginate(
                operation, query, {"id": scope_id}, _child(kind, scope_id), "documents"
            )
        except LinearNotFoundError:
            return None
        return frozenset(field_id(node, "id") for node in nodes)

    async def list_milestones(self, project_id: str) -> Sequence[ProjectMilestone]:
        """List a project's milestones in Linear's order, a fully progressed one as completed.

        Each carries its target date when it has one.

        Args:
            project_id: The project's UUID.

        Returns:
            The milestones.

        Raises:
            KeyError: If Linear has no such project.
        """
        nodes = await self._paginate(
            "ProjectMilestones",
            queries.PROJECT_MILESTONES,
            {"id": project_id},
            _child("project", project_id),
            "projectMilestones",
        )
        ordered = sorted(nodes, key=lambda node: field_float(node, "sortOrder"))
        return [
            ProjectMilestone(
                milestone_id=field_id(node, "id"),
                name=field_str(node, "name"),
                completed=field_float(node, "progress") >= 1,
                target_date=_target_date(node),
            )
            for node in ordered
        ]

    async def list_projects(self) -> Sequence[TrackerProject]:
        """List the workspace's unarchived projects, open and closed.

        Linear's `projects` connection leaves archived projects out unless asked to include
        them, so an archived project drops off the list and its SME is retired.

        Returns:
            The projects, in Linear's order, each with its phase, team keys and labels.
        """
        nodes = await self._paginate("Projects", queries.PROJECTS, {}, _root, "projects")
        return [_project_from_node(node) for node in nodes]

    async def list_initiatives(self) -> Sequence[TrackerInitiative]:
        """List the workspace's unarchived initiatives, open and closed, with their projects.

        An initiative's lead team is the one Linear names, or, for a workspace
        initiative, the team that owns most of its projects, or None when no single team
        does.

        Returns:
            The initiatives, in Linear's order.
        """
        nodes = await self._paginate("Initiatives", queries.INITIATIVES, {}, _root, "initiatives")
        initiatives: list[TrackerInitiative] = []
        project_teams: dict[str, frozenset[str]] | None = None
        for node in nodes:
            project_ids = await self._initiative_project_ids(node)
            lead = _lead_team_key(node)
            if lead is None and project_ids and project_teams is None:
                project_teams = {
                    project.project_id: project.team_keys for project in await self.list_projects()
                }
            if lead is None:
                lead = _majority_team_key(project_ids, project_teams or {})
            initiatives.append(_initiative_from_node(node, project_ids, lead))
        return initiatives

    async def _initiative_project_ids(self, node: Mapping[str, object]) -> frozenset[str]:
        """Read every project of an initiative node, paging past the first page.

        Args:
            node: The initiative, with its first page of projects.

        Returns:
            The initiative's project ids.
        """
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
        return frozenset(field_id(project, "id") for project in projects)

    async def create_project(self, draft: ProjectDraft) -> TrackerProject:
        """Create a project in the status the draft names, then add it to its initiative.

        The draft's description is written to the project's content, the long Markdown
        body, since Linear caps a project's `description` at a short summary.

        Args:
            draft: What to create.

        Returns:
            The created project.

        Raises:
            KeyError: If Linear has no team with one of the draft's keys, or no such
                initiative.
            ValueError: If the workspace has no project status of the draft's type.
        """
        team_ids = await self._team_ids(draft.team_keys)
        if draft.initiative_id is not None:
            data = await self._client.execute(
                "InitiativeId", queries.INITIATIVE_ID, {"id": draft.initiative_id}
            )
            if field_optional_object(data, "initiative") is None:
                raise LinearNotFoundError(draft.initiative_id)
        project_input: dict[str, object] = {
            "name": draft.name,
            "teamIds": list(dict.fromkeys(team_ids[key] for key in draft.team_keys)),
            "content": draft.description,
            "statusId": await self._project_status_id(draft.status),
        }
        data = await self._client.execute(
            "ProjectCreate", queries.PROJECT_CREATE, {"input": project_input}
        )
        node = field_object(_succeeded("projectCreate", data), "project")
        if draft.initiative_id is not None:
            await self._link_initiative(draft.initiative_id, field_id(node, "id"))
        return _project_from_node(node)

    async def update_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        status: ProjectStatus | None = None,
        initiative_id: str | None = None,
    ) -> TrackerProject:
        """Edit a project, sending only the fields given.

        Args:
            project_id: The project's UUID.
            name: The new name, or None to keep it.
            description: The new content, as Markdown, or None to keep it.
            status: The new status type, or None to keep it.
            initiative_id: An initiative to add the project to unless it is in it already,
                or None to leave its initiatives alone.

        Returns:
            The project after the edit.

        Raises:
            KeyError: If Linear has no such project or initiative.
            ValueError: If the workspace has no project status of the given type.
        """
        if initiative_id is not None:
            data = await self._client.execute(
                "ProjectInitiatives", queries.PROJECT_INITIATIVES, {"id": project_id}
            )
            project = field_optional_object(data, "project")
            if project is None:
                raise LinearNotFoundError(project_id)
            linked = {field_id(node, "id") for node in connection_nodes(project, "initiatives")}
            if initiative_id not in linked:
                await self._link_initiative(initiative_id, project_id)
        project_input: dict[str, object] = {}
        if name is not None:
            project_input["name"] = name
        if description is not None:
            project_input["content"] = description
        if status is not None:
            project_input["statusId"] = await self._project_status_id(status)
        if not project_input:
            data = await self._client.execute("Project", queries.PROJECT, {"id": project_id})
            project = field_optional_object(data, "project")
            if project is None:
                raise LinearNotFoundError(project_id)
            return _project_from_node(project)
        data = await self._client.execute(
            "ProjectUpdate", queries.PROJECT_UPDATE, {"id": project_id, "input": project_input}
        )
        return _project_from_node(field_object(_succeeded("projectUpdate", data), "project"))

    async def archive_project(self, project_id: str) -> None:
        """Archive a project unless it is already archived.

        Args:
            project_id: The project's UUID.

        Raises:
            KeyError: If Linear has no such project.
        """
        await self._set_archived("project", project_id, archive=True)

    async def unarchive_project(self, project_id: str) -> None:
        """Restore an archived project, leaving one that is not archived alone.

        Args:
            project_id: The project's UUID.

        Raises:
            KeyError: If Linear has no such project.
        """
        await self._set_archived("project", project_id, archive=False)

    async def create_initiative(
        self, name: str, *, description: str = "", lead_team_key: str | None = None
    ) -> TrackerInitiative:
        """Create an initiative in Linear's default status, with no projects.

        Args:
            name: The initiative's name.
            description: The initiative's content, as Markdown.
            lead_team_key: The team that leads it, or None for a workspace initiative.

        Returns:
            The created initiative.

        Raises:
            ValueError: If the name is blank.
            KeyError: If Linear has no such team.
        """
        if not name.strip():
            msg = "an initiative needs a name"
            raise ValueError(msg)
        fields: dict[str, object] = {"name": name, "content": description}
        if lead_team_key is not None:
            fields["leadTeamId"] = (await self._team_ids([lead_team_key]))[lead_team_key]
        data = await self._client.execute(
            "InitiativeCreate", queries.INITIATIVE_CREATE, {"input": fields}
        )
        node = field_object(_succeeded("initiativeCreate", data), "initiative")
        return _initiative_from_node(node, frozenset(), _lead_team_key(node))

    async def set_initiative_lead_team(
        self, initiative_id: str, lead_team_key: str | None
    ) -> TrackerInitiative:
        """Set the team that leads an initiative, or make it a workspace initiative.

        Args:
            initiative_id: The initiative, top level or nested under another.
            lead_team_key: The lead team's key, or None for a workspace initiative.

        Returns:
            The initiative after the change.

        Raises:
            KeyError: If Linear has no such initiative or team.
        """
        team_id: str | None = None
        if lead_team_key is not None:
            team_id = (await self._team_ids([lead_team_key]))[lead_team_key]
        data = await self._client.execute(
            "InitiativeLeadTeamUpdate",
            queries.INITIATIVE_LEAD_TEAM_UPDATE,
            {"id": initiative_id, "input": {"leadTeamId": team_id}},
        )
        node = field_object(_succeeded("initiativeUpdate", data), "initiative")
        project_ids = await self._initiative_project_ids(node)
        return _initiative_from_node(node, project_ids, _lead_team_key(node))

    async def _team_ids(self, keys: Sequence[str]) -> dict[str, str]:
        """Resolve team keys to team UUIDs.

        Args:
            keys: The team keys.

        Returns:
            Each key's team UUID.

        Raises:
            LinearNotFoundError: If Linear has no team with one of the keys.
        """
        wanted = list(dict.fromkeys(keys))
        data = await self._client.execute("TeamsByKey", queries.TEAMS_BY_KEY, {"keys": wanted})
        found = {
            field_str(team, "key"): field_id(team, "id") for team in connection_nodes(data, "teams")
        }
        missing = [key for key in wanted if key not in found]
        if missing:
            raise LinearNotFoundError(", ".join(missing))
        return found

    async def _project_status_id(self, status: ProjectStatus) -> str:
        """Find the workspace's first project status of a type.

        Args:
            status: The status type wanted.

        Returns:
            The UUID of the status of that type with the lowest position.

        Raises:
            ValueError: If the workspace has no project status of the type.
        """
        data = await self._client.execute("ProjectStatuses", queries.PROJECT_STATUSES)
        wanted = PROJECT_STATUS_TYPES[status]
        matching = [
            node
            for node in connection_nodes(data, "projectStatuses")
            if field_str(node, "type") == wanted
        ]
        if not matching:
            msg = f"the workspace has no {wanted} project status"
            raise ValueError(msg)
        return field_id(min(matching, key=lambda node: field_float(node, "position")), "id")

    async def _link_initiative(self, initiative_id: str, project_id: str) -> None:
        """Add a project to an initiative.

        Args:
            initiative_id: The initiative's UUID.
            project_id: The project's UUID.

        Raises:
            KeyError: If Linear has no such initiative or project.
        """
        data = await self._client.execute(
            "InitiativeToProjectCreate",
            queries.INITIATIVE_TO_PROJECT_CREATE,
            {"input": {"initiativeId": initiative_id, "projectId": project_id}},
        )
        _succeeded("initiativeToProjectCreate", data)

    async def _set_archived(self, entity: str, entity_id: str, *, archive: bool) -> None:
        """Archive or restore an issue or project unless it is in that state already.

        Args:
            entity: "issue" or "project".
            entity_id: The issue's identifier or the project's UUID.
            archive: True to archive, False to restore.

        Raises:
            KeyError: If Linear has no such issue or project.
        """
        data = await self._client.execute(
            f"{entity.title()}Archived", ARCHIVED_QUERIES[entity], {"id": entity_id}
        )
        node = field_optional_object(data, entity)
        if node is None:
            raise LinearNotFoundError(entity_id)
        if (field_optional_str(node, "archivedAt") is not None) is archive:
            return
        field = f"{entity}{'Archive' if archive else 'Unarchive'}"
        result = await self._client.execute(
            field[0].upper() + field[1:],
            ARCHIVE_MUTATIONS[entity, archive],
            {"id": field_id(node, "id")},
        )
        _succeeded(field, result)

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


def _named_state_id(states: Sequence[Mapping[str, object]], team_key: str, named: str) -> str:
    """Resolve the workflow state a draft names, by identifier or by name in any case.

    Args:
        states: The team's workflow states.
        team_key: The team's key, for the error.
        named: The state's identifier or name.

    Returns:
        The state's identifier.

    Raises:
        ValueError: If the team has no such state, listing the ones it has.
    """
    wanted = named.strip()
    ordered = sorted(states, key=lambda state: field_float(state, "position"))
    for state in ordered:
        if field_id(state, "id") == wanted:
            return wanted
    for state in ordered:
        if field_str(state, "name").casefold() == wanted.casefold():
            return field_id(state, "id")
    names = ", ".join(field_str(state, "name") for state in ordered)
    msg = f"team {team_key} has no status {named!r}; name one of {names}"
    raise ValueError(msg)


def _target_date(node: Mapping[str, object]) -> date | None:
    """Read a milestone's target date.

    Args:
        node: The milestone node.

    Returns:
        The day it is due, or None when it has none.

    Raises:
        LinearResponseError: If the target date is not an ISO 8601 date.
    """
    raw = field_optional_str(node, "targetDate")
    if raw is None:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as error:
        msg = f"expected targetDate to be an ISO 8601 date, not {raw!r}"
        raise LinearResponseError(msg) from error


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


def _project_from_node(node: Mapping[str, object]) -> TrackerProject:
    """Convert a project node.

    Args:
        node: The project node, with its `archivedAt`, status type, teams and labels.

    Returns:
        The project.
    """
    status = field_str(field_object(node, "status"), "type")
    return TrackerProject(
        project_id=field_id(node, "id"),
        name=field_str(node, "name"),
        state=_scope_state(node, closed=status in CLOSED_PROJECT_STATUS_TYPES),
        phase=project_phase(status),
        team_keys=_connection_strings(node, "teams", "key"),
        labels=_connection_strings(node, "labels", "name"),
    )


def _issue_summary(node: Mapping[str, object]) -> IssueSummary:
    """Convert an issue search result node.

    Args:
        node: The search result node.

    Returns:
        The issue summary.
    """
    state = field_object(node, "state")
    return IssueSummary(
        key=IssueKey(field_id(node, "identifier")),
        title=field_str(node, "title"),
        status=Status(
            name=field_str(state, "name"), category=state_category(field_str(state, "type"))
        ),
        url=field_optional_str(node, "url") or "",
    )


def _estimate_points(estimate: str) -> int:
    """Convert an estimate to the points Linear stores.

    Args:
        estimate: A whole number of points, or a T-shirt size such as "M".

    Returns:
        The points: the number itself, or the size's value on Linear's T-shirt scale.

    Raises:
        ValueError: If the estimate is neither a whole number nor a T-shirt size.
    """
    text = estimate.strip()
    if text.isdecimal():
        return int(text)
    points = TSHIRT_ESTIMATES.get(text.upper())
    if points is None:
        msg = f"{estimate!r} is neither a whole number nor a T-shirt size"
        raise ValueError(msg)
    return points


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


def _lead_team_key(node: Mapping[str, object]) -> str | None:
    """Read the key of an initiative's lead team.

    Args:
        node: The initiative.

    Returns:
        The lead team's key, or None for a workspace initiative.
    """
    team = field_optional_object(node, "leadTeam")
    return None if team is None else field_str(team, "key")


def _initiative_from_node(
    node: Mapping[str, object], project_ids: frozenset[str], lead_team_key: str | None
) -> TrackerInitiative:
    """Build an initiative from its Linear node.

    Args:
        node: The initiative.
        project_ids: Its projects.
        lead_team_key: Its lead team's key, or None.

    Returns:
        The initiative, closed when its status is completed.
    """
    return TrackerInitiative(
        initiative_id=field_id(node, "id"),
        name=field_str(node, "name"),
        state=_scope_state(node, closed=field_str(node, "status") in CLOSED_INITIATIVE_STATUSES),
        project_ids=project_ids,
        lead_team_key=lead_team_key,
    )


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
    counts = Counter(key for project_id in project_ids for key in project_teams.get(project_id, ()))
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
