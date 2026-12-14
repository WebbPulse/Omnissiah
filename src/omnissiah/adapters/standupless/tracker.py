"""The `Tracker` for Standupless, over its public HTTP API.

Standupless has native agent sessions (STUP-903): the adapter advertises
`TrackerCapability.AGENT_SESSIONS` and records every activity in the issue's session.
A deployment without the session routes, or a key that may not use them, such as a
workspace key, withdraws the capability on its first refusal, so the audit mirror falls
back to its edited comment. Standupless has no delegation.

The credential is a Standupless API key, resolved from a `CredentialProvider` before
every request. A provider that holds its key is told to forget it on a 401, so a rotated
key is picked up without a restart. It travels only in the request's `Authorization`
header and never appears in a log, error or repr.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from http import HTTPStatus
from typing import TYPE_CHECKING, Self
from urllib.parse import quote

from omnissiah.adapters.standupless._http import (
    DEFAULT_RATE_LIMIT_RETRIES,
    QueryValue,
    StanduplessHttp,
)
from omnissiah.adapters.standupless._wire import (
    JsonObject,
    StanduplessAPIError,
    StanduplessError,
    StanduplessProtocolError,
    activity_to_wire,
    as_object,
    flag,
    identifier,
    integer,
    links_to_wire,
    objects,
    optional_identifier,
    optional_string,
    plan_to_wire,
    session_from_wire,
    string,
    strings,
    timestamp,
)
from omnissiah.core.directive import directive_from_description
from omnissiah.core.manifest import TrackerScopeKind
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentSessionRef,
    Comment,
    Document,
    Issue,
    IssueKey,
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
    from collections.abc import Sequence
    from types import TracebackType

    import httpx

    from omnissiah.adapters.polling import PollTiming
    from omnissiah.core.interfaces import CredentialProvider
    from omnissiah.core.manifest import TrackerScope
    from omnissiah.core.models import (
        AgentActivity,
        Directive,
        FileUpload,
        IssueDraft,
        IssuePriority,
        PlanStep,
        ProjectDraft,
        Scope,
        SessionLink,
    )

DEFAULT_API_URL = "https://api.standupless.dev"
DIRECTIVE_COLLECTIONS = {
    TrackerScopeKind.PROJECT: "projects",
    TrackerScopeKind.INITIATIVE: "initiatives",
}
DEFAULT_WEB_URL = "https://standupless.dev"
DEFAULT_TIMEOUT_SECONDS = 30.0
PAGE_LIMIT = 100
TRIAGE_STATUS_ID = "triage"
TRIAGE_STATUS_NAME = "Triage"
SERVICE_SUBJECT_PREFIX = "svc#"
APP_USER_KIND = "app"
WORKSPACE_KEY_HAS_NO_USER = "WORKSPACE_KEY_HAS_NO_USER"
SESSION_REFUSED_STATUSES = frozenset({HTTPStatus.FORBIDDEN})
CLOSED_CATEGORIES = (StatusCategory.COMPLETED.value, StatusCategory.CANCELLED.value)
CLOSED_PROJECT_STATUSES = frozenset({"completed", "canceled"})
CLOSED_INITIATIVE_STATUSES = frozenset({"completed"})
NEW_LABEL_COLOR = "#8b5cf6"
SEARCH_QUERY_MIN = 2
SEARCH_QUERY_MAX = 128
SEARCH_LIMIT = 50
PROJECT_STATUSES = {
    ProjectStatus.BACKLOG: "backlog",
    ProjectStatus.PLANNED: "planned",
    ProjectStatus.STARTED: "in_progress",
    ProjectStatus.PAUSED: "paused",
    ProjectStatus.COMPLETED: "completed",
    ProjectStatus.CANCELLED: "canceled",
}


class AgentSessionsUnavailableError(StanduplessError):
    """Standupless cannot open agent sessions for this key.

    The deployment lacks the session routes, or the key may not use them, such as a
    workspace key or one without the `agent_sessions` scopes.
    """


@dataclass(frozen=True, slots=True)
class StanduplessConfig:
    """Where the adapter reaches Standupless. Holds no secrets.

    Attributes:
        workspace_id: The workspace the API key belongs to.
        api_url: The API's base URL, such as the staging API for e2e runs.
        web_url: The web app's base URL, used to build issue links.
        timeout_seconds: The timeout applied to every request.
    """

    workspace_id: str
    api_url: str = DEFAULT_API_URL
    web_url: str = DEFAULT_WEB_URL
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS


@dataclass(frozen=True, slots=True)
class _TeamStatus:
    """A status as a team sees it, with the order the team lists it in.

    Attributes:
        status_id: The status's identifier.
        status: The status's name and category.
        position: The status's place in the team's workflow, lowest first.
        hidden: Whether the team hides the status.
    """

    status_id: str
    status: Status
    position: int
    hidden: bool


class StanduplessTracker:
    """A `Tracker` backed by one Standupless workspace.

    Teams, statuses, labels and members are read once and cached for the tracker's
    lifetime, and re-read when an issue names one the cache has not seen. Close the
    tracker, or use it as an async context manager, to release its connections.
    """

    def __init__(
        self,
        config: StanduplessConfig,
        credentials: CredentialProvider,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timing: PollTiming | None = None,
        rate_limit_retries: int = DEFAULT_RATE_LIMIT_RETRIES,
    ) -> None:
        """Create a tracker for one workspace.

        Args:
            config: Where to reach Standupless.
            credentials: Resolves the Standupless API key before every request.
            transport: The transport to send requests through, or None for the network.
            timing: The clock and sleep a rate-limit retry uses, or None for the system's.
            rate_limit_retries: How many times to resend a request the API answers 429.
        """
        self._config = config
        self._credentials = credentials
        self._http = StanduplessHttp(
            config.api_url,
            config.workspace_id,
            credentials,
            timeout_seconds=config.timeout_seconds,
            transport=transport,
            timing=timing,
            rate_limit_retries=rate_limit_retries,
        )
        self._workspace_path = self._http.workspace_path
        self._me: Actor | None = None
        self._slug: str | None = None
        self._team_ids_by_key: dict[str, str] | None = None
        self._statuses: dict[str, dict[str, _TeamStatus]] = {}
        self._labels: dict[str, dict[str, str]] = {}
        self._members: dict[str, str] | None = None
        self._project_names: dict[str, str] = {}
        self._milestone_names: dict[str, dict[str, str]] = {}
        self._sessions_available = True

    async def __aenter__(self) -> Self:
        """Enter the tracker's context.

        Returns:
            The tracker itself.
        """
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the tracker on leaving its context.

        Args:
            exc_type: The type of the exception that ended the context, if any.
            exc: The exception that ended the context, if any.
            traceback: The exception's traceback, if any.
        """
        await self.aclose()

    async def aclose(self) -> None:
        """Release the tracker's HTTP connections."""
        await self._http.aclose()

    @property
    def http(self) -> StanduplessHttp:
        """The client the tracker sends its requests through, for the poller to share."""
        return self._http

    @property
    def capabilities(self) -> frozenset[TrackerCapability]:
        """The optional features Standupless supports natively.

        Agent sessions, until Standupless refuses to open one for this key.
        """
        if self._sessions_available:
            return frozenset({TrackerCapability.AGENT_SESSIONS})
        return frozenset()

    async def whoami(self) -> Actor:
        """Return the actor the API key acts as.

        A personal key acts as the person who minted it. An agent key acts as the agent's
        own user, which `/api/users/me` marks with `kind = "app"`. A workspace key acts
        as the workspace's service principal, `svc#<workspace_id>`, which is what
        Standupless stamps as the author of everything the key writes.

        Returns:
            The person for a personal key, or an app actor for an agent or workspace
            key.

        Raises:
            StanduplessAPIError: If the API refuses the request.
        """
        if self._me is None:
            self._me = await self._resolve_me()
        return self._me

    async def get_issue(self, key: IssueKey) -> Issue:
        """Fetch a single issue by its key, naming its project and milestone.

        Args:
            key: The key of the issue to fetch.

        Returns:
            The issue, with the names of its project and milestone when the workspace
            still lists them.

        Raises:
            KeyError: If the workspace has no such issue.
            StanduplessAPIError: If the API refuses a request.
        """
        issue = await self.issue_from_wire(await self._read_issue(key))
        if issue.project_id is None:
            return issue
        milestone_name = None
        if issue.milestone_id is not None:
            milestone_name = await self._milestone_name(issue.project_id, issue.milestone_id)
        return replace(
            issue,
            project_name=await self._project_name(issue.project_id),
            milestone_name=milestone_name,
        )

    async def list_scope(self, scope: Scope) -> Sequence[Issue]:
        """List the open issues, triage included, inside an agent's scope.

        Teams and projects are filtered by the API; labels are matched by name after
        the issues are read, since label ids differ between teams.

        Args:
            scope: The scope to list.

        Returns:
            Every open issue the scope contains, in key order.

        Raises:
            StanduplessAPIError: If the API refuses a request.
        """
        query: dict[str, QueryValue] = {
            "include_triage": True,
            "status_category_not": list(CLOSED_CATEGORIES),
            "sort": "key_asc",
            "limit": PAGE_LIMIT,
        }
        if scope.team_keys:
            team_ids = await self._team_ids_by_key_map()
            wanted = sorted(team_ids[key] for key in scope.team_keys if key in team_ids)
            if not wanted:
                return ()
            query["team_id_in"] = wanted
        if scope.project_ids:
            query["project_id"] = sorted(scope.project_ids)
        issues: list[Issue] = []
        for raw in await self._http.pages(f"{self._workspace_path}/issues", "issues", query):
            issue = await self.issue_from_wire(raw)
            if scope.contains(issue) and issue.status.category not in CLOSED_CATEGORIES:
                issues.append(issue)
        return issues

    async def list_comments(self, key: IssueKey) -> Sequence[Comment]:
        """List an issue's comments, replies included.

        Args:
            key: The issue whose comments to list.

        Returns:
            The comments, oldest first.

        Raises:
            KeyError: If the workspace has no such issue.
            StanduplessAPIError: If the API refuses a request.
        """
        issue_id = string(await self._read_issue(key), "id")
        path = f"{self._workspace_path}/issues/{quote(issue_id, safe='')}/comments"
        rows = await self._http.pages(path, "comments", {"limit": PAGE_LIMIT})
        return [self.comment_from_wire(key, row) for row in rows]

    async def comment(self, key: IssueKey, body: str, *, parent_id: str | None = None) -> Comment:
        """Post a comment on an issue as the API key's actor.

        Args:
            key: The key of the issue to comment on.
            body: The text of the comment, as Markdown.
            parent_id: The comment to reply to, or None for a top-level comment.

        Returns:
            The posted comment.

        Raises:
            KeyError: If the workspace has no such issue.
            StanduplessAPIError: If the API refuses the request.
        """
        issue_id = string(await self._read_issue(key), "id")
        payload: JsonObject = {"body": body}
        if parent_id is not None:
            payload["parent_comment_id"] = parent_id
        path = f"{self._workspace_path}/issues/{quote(issue_id, safe='')}/comments"
        posted = await self._http.request("POST", path, json=payload, missing=key)
        return self.comment_from_wire(key, posted)

    async def update_comment(self, key: IssueKey, comment_id: str, body: str) -> Comment:
        """Rewrite the body of a comment the API key's actor posted, in place.

        Args:
            key: The issue the comment is on.
            comment_id: The comment to rewrite.
            body: The comment's new text, as Markdown.

        Returns:
            The comment after the edit.

        Raises:
            KeyError: If the workspace has no such issue or comment.
            StanduplessAPIError: If the API refuses the request, such as for a comment
                another actor wrote.
        """
        issue_id = string(await self._read_issue(key), "id")
        path = f"{self._workspace_path}/comments/{quote(comment_id, safe='')}"
        payload: JsonObject = {"issue_id": issue_id, "body": body}
        edited = await self._http.request("PATCH", path, json=payload, missing=comment_id)
        return self.comment_from_wire(key, edited)

    async def set_status(self, key: IssueKey, category: StatusCategory) -> Issue:
        """Move an issue to its team's first visible status in a category.

        Triage is not a status row in Standupless; moving to it sends the issue to the
        team's triage queue.

        Args:
            key: The issue to move.
            category: The workflow stage to move it to.

        Returns:
            The issue after the move.

        Raises:
            KeyError: If the workspace has no such issue.
            ValueError: If the issue's team has no visible status in the category.
            StanduplessAPIError: If the API refuses a request.
        """
        raw = await self._read_issue(key)
        issue_id = identifier(raw, "id")
        if category is StatusCategory.TRIAGE:
            status_id = TRIAGE_STATUS_ID
        else:
            status_id = await self._default_status_id(identifier(raw, "team_id"), category)
        path = f"{self._workspace_path}/issues/{quote(issue_id, safe='')}"
        moved = await self._http.request("PATCH", path, json={"status_id": status_id}, missing=key)
        return await self.issue_from_wire(moved)

    async def move_to_project(
        self, key: IssueKey, project_id: str, *, milestone_id: str | None = None
    ) -> Issue:
        """Move an issue into a project its team is on, and into one of its milestones.

        Args:
            key: The issue to move.
            project_id: The project to move it into.
            milestone_id: The project milestone to put it in, or None to set none.

        Returns:
            The issue after the move.

        Raises:
            KeyError: If the workspace has no such issue.
            StanduplessAPIError: If the API refuses the move, such as for a project the
                issue's team is not on.
        """
        raw = await self._read_issue(key)
        path = f"{self._workspace_path}/issues/{quote(identifier(raw, 'id'), safe='')}"
        payload: JsonObject = {"project_id": project_id}
        if milestone_id is not None:
            payload["project_milestone_id"] = milestone_id
        moved = await self._http.request("PATCH", path, json=payload, missing=key)
        return await self.issue_from_wire(moved)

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
        """Edit an issue, sending only the fields given, and creating labels the team lacks.

        Args:
            key: The issue to edit.
            title: The new title, or None to keep it.
            body: The new description, as Markdown, or None to keep it.
            priority: The new priority, or None to keep it.
            labels: The label names to replace the issue's labels with, or None to keep.
            estimate: The new estimate in the team's scale, such as "M", or None to keep.

        Returns:
            The issue after the edit.

        Raises:
            KeyError: If the workspace has no such issue.
            StanduplessAPIError: If the API refuses a request, such as for an estimate
                outside the team's scale.
        """
        raw = await self._read_issue(key)
        payload: JsonObject = {}
        if title is not None:
            payload["title"] = title
        if body is not None:
            payload["body"] = body
        if priority is not None:
            payload["priority"] = priority.value
        if labels is not None:
            team_id = identifier(raw, "team_id")
            payload["label_ids"] = list(await self._label_ids(team_id, labels))
        if estimate is not None:
            payload["estimate"] = estimate
        if not payload:
            return await self.issue_from_wire(raw)
        path = f"{self._workspace_path}/issues/{quote(identifier(raw, 'id'), safe='')}"
        edited = await self._http.request("PATCH", path, json=payload, missing=key)
        return await self.issue_from_wire(edited)

    async def search_issues(self, team_key: str, query: str) -> Sequence[IssueSummary]:
        """Search a team's issues through the workspace search, best match first.

        Args:
            team_key: The key prefix of the team to search.
            query: The words to search for; the API takes 2 to 128 characters, so a
                shorter query finds nothing and a longer one is cut.

        Returns:
            The matching issues, at most a page of them.

        Raises:
            KeyError: If the workspace has no such team.
            StanduplessAPIError: If the API refuses the request.
        """
        text = query.strip()[:SEARCH_QUERY_MAX]
        team_id = await self._team_id(team_key)
        if len(text) < SEARCH_QUERY_MIN:
            return ()
        body = await self._http.request(
            "GET",
            f"{self._workspace_path}/search",
            params={"q": text, "team_id": team_id, "type": "issues", "limit": SEARCH_LIMIT},
            missing=team_key,
        )
        return [
            IssueSummary(
                key=IssueKey(identifier(row, "key")),
                title=string(row, "title"),
                status=await self._status_of(row),
                url=await self._issue_url(identifier(row, "key")),
            )
            for row in objects(body, "results")
        ]

    async def archive_issue(self, key: IssueKey) -> None:
        """Archive an issue; Standupless keeps it searchable and restorable.

        Args:
            key: The issue to archive.

        Raises:
            KeyError: If the workspace has no such issue.
            StanduplessAPIError: If the API refuses the request.
        """
        await self._issue_action(key, "archive")

    async def unarchive_issue(self, key: IssueKey) -> None:
        """Restore an archived issue to its lists and board.

        Args:
            key: The issue to restore.

        Raises:
            KeyError: If the workspace has no such issue.
            StanduplessAPIError: If the API refuses the request.
        """
        await self._issue_action(key, "unarchive")

    async def _issue_action(self, key: IssueKey, action: str) -> None:
        """Post an issue action, such as archive, that takes no body.

        Args:
            key: The issue.
            action: The action's path segment.

        Raises:
            KeyError: If the workspace has no such issue.
        """
        issue_id = quote(identifier(await self._read_issue(key), "id"), safe="")
        path = f"{self._workspace_path}/issues/{issue_id}/{action}"
        await self._http.request("POST", path, missing=key)

    async def attach_link(self, key: IssueKey, url: str, title: str) -> None:
        """Attach a URL to an issue unless the issue already carries it.

        Args:
            key: The issue to attach the link to.
            url: The link's target.
            title: The link's display text.

        Raises:
            KeyError: If the workspace has no such issue.
            StanduplessAPIError: If the API refuses a request.
        """
        issue_id = string(await self._read_issue(key), "id")
        attachments = await self._http.pages(
            f"{self._workspace_path}/attachments",
            "attachments",
            {"issue_id": issue_id, "limit": PAGE_LIMIT},
        )
        if any(optional_string(attachment, "url") == url for attachment in attachments):
            return
        await self._http.request(
            "POST",
            f"{self._workspace_path}/attachments/url",
            json={"issue_id": issue_id, "url": url, "title": title},
            missing=key,
        )

    async def create_issue(self, draft: IssueDraft) -> Issue:
        """Create an issue, creating any label the team lacks first.

        A triage draft goes to the team's triage queue, and a draft with a parent is
        filed as that issue's sub-issue. The estimate is sent in the team's scale. A
        named status is sent as its identifier, and the name Triage files into the
        triage queue.

        Args:
            draft: What to create, and where.

        Returns:
            The created issue.

        Raises:
            KeyError: If the workspace has no team with the draft's key prefix, or no
                issue with the draft's parent key.
            ValueError: If the team has no status the draft's status names.
            StanduplessAPIError: If the API refuses a request.
        """
        team_id = await self._team_id(draft.team_key)
        parent_id = (
            None if draft.parent is None else string(await self._read_issue(draft.parent), "id")
        )
        payload: JsonObject = {
            "team_id": team_id,
            "title": draft.title,
            "body": draft.body,
            "priority": draft.priority.value,
            "label_ids": list(await self._label_ids(team_id, draft.labels)),
            "triage": draft.triage,
        }
        if draft.status is not None:
            status_id = await self._named_status_id(team_id, draft.team_key, draft.status)
            if status_id is None:
                payload["triage"] = True
            else:
                payload["status_id"] = status_id
        if draft.project_id is not None:
            payload["project_id"] = draft.project_id
        if draft.milestone_id is not None:
            payload["project_milestone_id"] = draft.milestone_id
        if draft.estimate is not None:
            payload["estimate"] = draft.estimate
        if parent_id is not None:
            payload["parent_id"] = parent_id
        created = await self._http.request(
            "POST", f"{self._workspace_path}/issues", json=payload, missing=draft.team_key
        )
        return await self.issue_from_wire(created)

    async def relate_issues(self, issue: IssueKey, target: IssueKey, kind: RelationKind) -> None:
        """Relate one issue to another through the issue's links.

        Standupless stores the inverse on the target itself, and answers a link it already
        holds with that link, so repeating a call is safe. It takes no `duplicated_by` link,
        so that one is posted from the target as `duplicate_of`.

        Args:
            issue: The issue the relation is read from.
            target: The other issue.
            kind: How `issue` relates to `target`.

        Raises:
            KeyError: If the workspace has no such issue or target.
            ValueError: If the issue and the target are the same issue.
            StanduplessAPIError: If the API refuses the request.
        """
        if issue == target:
            msg = f"issue {issue} cannot be related to itself"
            raise ValueError(msg)
        issue_id = string(await self._read_issue(issue), "id")
        target_id = string(await self._read_issue(target), "id")
        source, source_id, linked_id = issue, issue_id, target_id
        if kind is RelationKind.DUPLICATED_BY:
            kind = RelationKind.DUPLICATE_OF
            source, source_id, linked_id = target, target_id, issue_id
        await self._http.request(
            "POST",
            f"{self._workspace_path}/issues/{quote(source_id, safe='')}/links",
            json={"type": kind.value, "target_issue_id": linked_id},
            missing=source,
        )

    async def upload_attachment(self, key: IssueKey, upload: FileUpload) -> str:
        """Upload a file to the workspace's attachment store and attach it to an issue.

        The API mints a presigned PUT, the bytes go straight to storage, and a commit
        records the stored object on the issue.

        Args:
            key: The issue to attach the file to.
            upload: The file.

        Returns:
            The API URL that serves the attachment's content.

        Raises:
            KeyError: If the workspace has no such issue.
            StanduplessAPIError: If the API or the store refuses a request.
        """
        issue_id = identifier(await self._read_issue(key), "id")
        ticket = await self._http.request(
            "POST",
            f"{self._workspace_path}/attachments/uploads",
            json={
                "issue_id": issue_id,
                "filename": upload.filename,
                "content_type": upload.content_type,
                "size_bytes": len(upload.data),
            },
            missing=key,
        )
        signed = as_object(ticket.get("headers"), "an upload ticket's headers")
        headers = {name: string(signed, name) for name in signed}
        await self._http.put_object(string(ticket, "url"), upload.data, headers)
        committed = await self._http.request(
            "POST",
            f"{self._workspace_path}/attachments",
            json={
                "issue_id": issue_id,
                "upload_id": identifier(ticket, "upload_id"),
                "ticket": string(ticket, "ticket"),
                "title": upload.filename,
            },
            missing=key,
        )
        attachment_id = quote(identifier(committed, "attachment_id"), safe="")
        base = self._config.api_url.rstrip("/")
        return f"{base}{self._workspace_path}/attachments/{attachment_id}/content"

    async def scope_directive(self, scope: TrackerScope) -> Directive | None:
        """Read the directive in a project's or initiative's description.

        The API does not say who last edited a description, so the directive's author is
        unknown and it is never trusted as instructions; see STUP-964.

        Args:
            scope: The project or initiative.

        Returns:
            The directive, or None if the scope is ad hoc or the description has no
            non-empty `Agent directive` section.

        Raises:
            KeyError: If the workspace has no such project or initiative.
            StanduplessAPIError: If the API refuses a request.
        """
        if scope.kind not in DIRECTIVE_COLLECTIONS:
            return None
        collection = DIRECTIVE_COLLECTIONS[scope.kind]
        path = f"{self._workspace_path}/{collection}/{quote(scope.id, safe='')}"
        row = await self._http.request("GET", path, missing=scope.id)
        return directive_from_description(
            optional_string(row, "description"),
            updated_at=timestamp(row, "updated_at"),
            author_ids=(),
            author_is_human=False,
            url=await self._web_url(collection, scope.id),
        )

    async def list_documents(self, project_id: str) -> Sequence[Document]:
        """List the documents of a project or initiative, with their content.

        Args:
            project_id: The project or initiative whose documents to list.

        Returns:
            The documents, in the order the API lists them.

        Raises:
            KeyError: If the workspace has no such project or initiative.
            StanduplessAPIError: If the API refuses a request.
        """
        listing = await self._document_listing(project_id)
        documents: list[Document] = []
        for summary in objects(listing, "documents"):
            document_id = identifier(summary, "document_id")
            path = f"{self._workspace_path}/documents/{quote(document_id, safe='')}"
            full = await self._http.request("GET", path, missing=document_id)
            documents.append(
                Document(
                    document_id=document_id,
                    title=string(full, "title"),
                    content=string(full, "body"),
                )
            )
        return documents

    async def save_document(
        self, scope_id: str, title: str, content: str, document_id: str | None = None
    ) -> Document:
        """Create a document on a project or initiative, or rewrite one of its documents.

        The scope is tried as a project, then as an initiative, as `list_documents`
        does. A rewrite first checks that the scope lists the document, so an id from
        another scope is refused. Standupless has no team documents.

        Args:
            scope_id: The project or initiative id.
            title: The document's title.
            content: The document's Markdown.
            document_id: The scope's document to rewrite, or None to create one.

        Returns:
            The saved document.

        Raises:
            KeyError: If the workspace has no such project, initiative or team, or the
                scope does not list the document.
            ValueError: If the id names a team, which cannot hold documents.
            StanduplessAPIError: If the API refuses a request.
        """
        try:
            path, listing = await self._document_scope(scope_id)
        except KeyError:
            if await self._is_team(scope_id):
                msg = (
                    f"Standupless has no team documents: {scope_id} is a team, so keep the "
                    "document on one of its projects or initiatives instead"
                )
                raise ValueError(msg) from None
            raise
        payload: JsonObject = {"title": title, "body": content}
        if document_id is None:
            saved = await self._http.request("POST", path, json=payload, missing=scope_id)
        else:
            listed = {identifier(row, "document_id") for row in objects(listing, "documents")}
            if document_id not in listed:
                raise KeyError(document_id)
            document_path = f"{self._workspace_path}/documents/{quote(document_id, safe='')}"
            saved = await self._http.request(
                "PATCH", document_path, json=payload, missing=document_id
            )
        return Document(
            document_id=identifier(saved, "document_id"),
            title=optional_string(saved, "title") or title,
            content=optional_string(saved, "body") or content,
        )

    async def list_milestones(self, project_id: str) -> Sequence[ProjectMilestone]:
        """List a project's milestones in its manual order.

        A Standupless milestone has no completed or archived field of its own, and its
        issue counts are no such signal: a milestone whose issues are all closed may
        still be the one an active project is working toward. So a milestone counts as
        completed only when its project is no longer open, that is archived or with a
        completed or cancelled status. The project is read only when it has milestones.
        Each milestone's target date is read when it has one.

        Args:
            project_id: The project whose milestones to list.

        Returns:
            The milestones.

        Raises:
            KeyError: If the workspace has no such project.
            StanduplessAPIError: If the API refuses the request.
        """
        project_path = f"{self._workspace_path}/projects/{quote(project_id, safe='')}"
        rows = await self._http.pages(
            f"{project_path}/milestones", "milestones", {"limit": PAGE_LIMIT}
        )
        if not rows:
            return []
        project = await self._http.request("GET", project_path, missing=project_id)
        completed = _project_state(project) is not TrackerScopeState.OPEN
        return [
            ProjectMilestone(
                milestone_id=identifier(row, "milestone_id"),
                name=string(row, "name"),
                completed=completed,
                target_date=_target_date(row),
            )
            for row in rows
        ]

    async def open_agent_session(self, key: IssueKey) -> AgentSessionRef:
        """Reuse this agent's open session on an issue, or open one.

        Standupless answers the agent's open session on the issue when it has one, so
        asking again before the session ends reuses it. A refusal that means the key
        cannot use sessions at all withdraws the `AGENT_SESSIONS` capability for the
        tracker's lifetime.

        Args:
            key: The issue the session is for.

        Returns:
            The session.

        Raises:
            KeyError: If the workspace has no such issue.
            AgentSessionsUnavailableError: If the deployment has no session routes, or
                the key may not open sessions.
            StanduplessAPIError: If the API refuses the request for another reason, such
                as a suspended agent or one that cannot see the issue.
        """
        issue_id = identifier(await self._read_issue(key), "id")
        path = f"{self._workspace_path}/issues/{quote(issue_id, safe='')}/agent-sessions"
        try:
            body = await self._http.request("POST", path, missing=key, json={})
        except KeyError as error:
            self._sessions_available = False
            msg = "this Standupless deployment has no agent session routes"
            raise AgentSessionsUnavailableError(msg) from error
        except StanduplessAPIError as error:
            if error.status_code not in SESSION_REFUSED_STATUSES:
                raise
            self._sessions_available = False
            msg = "this Standupless key may not open agent sessions"
            raise AgentSessionsUnavailableError(msg) from error
        return AgentSessionRef(session_id=session_from_wire(body).session_id, issue=key)

    async def post_activity(self, session: AgentSessionRef, activity: AgentActivity) -> None:
        """Record an activity in a native Standupless agent session.

        Every kind is recorded, not only final ones; Standupless derives the session's
        state from them.

        Args:
            session: The session to report into.
            activity: The progress to report.

        Raises:
            KeyError: If Standupless has no such session, or the key cannot see it.
            StanduplessAPIError: If the API refuses the request, such as for a session
                another agent owns.
        """
        await self._http.request(
            "POST",
            f"{self._session_path(session)}/activities",
            missing=session.session_id,
            json=activity_to_wire(activity),
        )

    async def update_agent_session(
        self,
        session: AgentSessionRef,
        *,
        external_urls: Sequence[SessionLink] = (),
        plan: Sequence[PlanStep] | None = None,
        summary: str | None = None,
    ) -> None:
        """Show links or a plan on a native Standupless agent session.

        Sends one `PATCH` with only the fields given, and nothing at all when none are.
        Standupless replaces a session's links whole, so the session is read first and
        the links it already shows are kept. Standupless sessions have no summary, so a
        summary is checked and dropped.

        Args:
            session: The session to update.
            external_urls: Links to add to the session.
            plan: The plan to show in place of the current one, or None to keep it.
            summary: The session's one-line title, or None to keep it.

        Raises:
            KeyError: If Standupless has no such session, or the key cannot see it.
            ValueError: If `plan` is empty, or `summary` is blank or spans lines.
            StanduplessAPIError: If the API refuses the request.
        """
        check_session_update(plan, summary)
        path = self._session_path(session)
        update: JsonObject = {}
        if plan is not None:
            update["plan"] = plan_to_wire(plan)
        if external_urls:
            current = await self._http.request("GET", path, missing=session.session_id)
            update["external_urls"] = links_to_wire(
                session_from_wire(current).external_urls, external_urls
            )
        if not update:
            return
        await self._http.request("PATCH", path, missing=session.session_id, json=update)

    def _session_path(self, session: AgentSessionRef) -> str:
        """Build the API path of an agent session.

        Args:
            session: The session.

        Returns:
            The session's path under the API's base URL.
        """
        return f"{self._workspace_path}/agent-sessions/{quote(session.session_id, safe='')}"

    async def list_projects(self) -> Sequence[TrackerProject]:
        """List the workspace's projects, archived ones included.

        Returns:
            The projects, archived ones as archived, and completed or cancelled ones as
            closed, each with its phase, team keys and label names.

        Raises:
            StanduplessAPIError: If the API refuses a request.
        """
        rows = await self._http.pages(
            f"{self._workspace_path}/projects",
            "projects",
            {"include_archived": True, "limit": PAGE_LIMIT},
        )
        return await self._projects_from_wire(rows)

    async def _project_label_names(self) -> dict[str, str]:
        """Read the workspace's project labels and every team's, by id.

        Returns:
            Each project label's name by its id.
        """
        body = await self._http.request(
            "GET", f"{self._workspace_path}/project-labels", missing="project-labels"
        )
        return {identifier(row, "id"): string(row, "name") for row in objects(body, "labels")}

    async def list_initiatives(self) -> Sequence[TrackerInitiative]:
        """List the workspace's initiatives with the projects each holds directly.

        A sub-initiative's projects belong to the sub-initiative, not to its parent, so
        each initiative's SME sees only its own projects.

        Returns:
            The initiatives, completed ones as closed, each with its lead team's key, or None
            for a workspace level initiative.

        Raises:
            StanduplessAPIError: If the API refuses a request.
        """
        rows = await self._http.pages(
            f"{self._workspace_path}/initiatives", "initiatives", {"limit": PAGE_LIMIT}
        )
        return await self._initiatives_from_wire(rows)

    async def create_project(self, draft: ProjectDraft) -> TrackerProject:
        """Create a project on the draft's teams, in the draft's initiative if it names one.

        Args:
            draft: What to create.

        Returns:
            The created project.

        Raises:
            KeyError: If the workspace has no team with one of the draft's keys, or no
                such initiative.
            StanduplessAPIError: If the API refuses a request.
        """
        team_ids = [await self._team_id(team_key) for team_key in draft.team_keys]
        payload: JsonObject = {
            "team_ids": list(dict.fromkeys(team_ids)),
            "name": draft.name,
            "description": draft.description,
            "status": PROJECT_STATUSES[draft.status],
        }
        if draft.initiative_id is not None:
            payload["initiative_ids"] = [draft.initiative_id]
        created = await self._http.request(
            "POST", f"{self._workspace_path}/projects", json=payload, missing=draft.name
        )
        return (await self._projects_from_wire([created]))[0]

    async def update_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        status: ProjectStatus | None = None,
        initiative_id: str | None = None,
    ) -> TrackerProject:
        """Edit a project in one request, sending only the fields given.

        Adding an initiative sends the project's whole initiative set, read first, with
        the initiative added, so the project stays in the initiatives it was in.

        Args:
            project_id: The project to edit.
            name: The new name, or None to keep it.
            description: The new description, as Markdown, or None to keep it.
            status: The new stage, or None to keep it.
            initiative_id: An initiative to add the project to, or None.

        Returns:
            The project after the edit.

        Raises:
            KeyError: If the workspace has no such project or initiative.
            StanduplessAPIError: If the API refuses a request.
        """
        path = f"{self._workspace_path}/projects/{quote(project_id, safe='')}"
        payload: JsonObject = {}
        if name is not None:
            payload["name"] = name
        if description is not None:
            payload["description"] = description
        if status is not None:
            payload["status"] = PROJECT_STATUSES[status]
        current: JsonObject | None = None
        if initiative_id is not None:
            current = await self._http.request("GET", path, missing=project_id)
            held = list(strings(current, "initiative_ids"))
            if initiative_id not in held:
                payload["initiative_ids"] = [*held, initiative_id]
        if not payload:
            if current is None:
                current = await self._http.request("GET", path, missing=project_id)
            return (await self._projects_from_wire([current]))[0]
        edited = await self._http.request("PATCH", path, json=payload, missing=project_id)
        return (await self._projects_from_wire([edited]))[0]

    async def archive_project(self, project_id: str) -> None:
        """Archive a project; Standupless keeps it readable and restorable.

        Args:
            project_id: The project to archive.

        Raises:
            KeyError: If the workspace has no such project.
            StanduplessAPIError: If the API refuses the request.
        """
        path = f"{self._workspace_path}/projects/{quote(project_id, safe='')}/archive"
        await self._http.request("POST", path, missing=project_id)

    async def unarchive_project(self, project_id: str) -> None:
        """Restore an archived project to the projects list.

        Args:
            project_id: The project to restore.

        Raises:
            KeyError: If the workspace has no such project.
            StanduplessAPIError: If the API refuses the request.
        """
        path = f"{self._workspace_path}/projects/{quote(project_id, safe='')}/unarchive"
        await self._http.request("POST", path, missing=project_id)

    async def create_initiative(
        self, name: str, *, description: str = "", lead_team_key: str | None = None
    ) -> TrackerInitiative:
        """Create a planned initiative with no projects.

        Args:
            name: The initiative's name.
            description: The initiative's description, as Markdown.
            lead_team_key: The team that leads it, or None for a workspace initiative.

        Returns:
            The created initiative.

        Raises:
            ValueError: If the name is blank.
            KeyError: If the workspace has no such team.
            StanduplessAPIError: If the API refuses the request.
        """
        if not name.strip():
            msg = "an initiative needs a name"
            raise ValueError(msg)
        payload: JsonObject = {"name": name, "description": description}
        if lead_team_key is not None:
            payload["team_id"] = await self._team_id(lead_team_key)
        created = await self._http.request(
            "POST", f"{self._workspace_path}/initiatives", json=payload, missing=name
        )
        return (await self._initiatives_from_wire([created]))[0]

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
            KeyError: If the workspace has no such initiative or team.
            StanduplessAPIError: If the API refuses the request.
        """
        team_id = None if lead_team_key is None else await self._team_id(lead_team_key)
        path = f"{self._workspace_path}/initiatives/{quote(initiative_id, safe='')}"
        edited = await self._http.request(
            "PATCH", path, json={"team_id": team_id}, missing=initiative_id
        )
        return (await self._initiatives_from_wire([edited]))[0]

    async def _projects_from_wire(self, rows: Sequence[JsonObject]) -> list[TrackerProject]:
        """Convert the API's projects, resolving team ids to keys and label ids to names.

        Args:
            rows: The projects as the API returns them.

        Returns:
            The projects, in order, each with its phase, team keys and label names.
        """
        team_keys: dict[str, str] = {}
        if any(strings(row, "team_ids") for row in rows):
            team_keys = {
                team_id: key for key, team_id in (await self._team_ids_by_key_map()).items()
            }
        label_names: dict[str, str] = {}
        if any(strings(row, "label_ids") for row in rows):
            label_names = await self._project_label_names()
        return [
            TrackerProject(
                project_id=identifier(row, "project_id"),
                name=string(row, "name"),
                state=_project_state(row),
                phase=project_phase(string(row, "status")),
                team_keys=frozenset(
                    team_keys[team_id]
                    for team_id in strings(row, "team_ids")
                    if team_id in team_keys
                ),
                labels=frozenset(
                    label_names[label_id]
                    for label_id in strings(row, "label_ids")
                    if label_id in label_names
                ),
            )
            for row in rows
        ]

    async def _initiatives_from_wire(self, rows: Sequence[JsonObject]) -> list[TrackerInitiative]:
        """Convert the API's initiatives, resolving each lead team's id to its key.

        Args:
            rows: The initiatives as the API returns them.

        Returns:
            The initiatives, in order, completed ones as closed.
        """
        team_keys: dict[str, str] = {}
        if any(optional_identifier(row, "team_id") for row in rows):
            team_keys = {
                team_id: key for key, team_id in (await self._team_ids_by_key_map()).items()
            }
        return [
            TrackerInitiative(
                initiative_id=identifier(row, "initiative_id"),
                name=string(row, "name"),
                state=(
                    TrackerScopeState.CLOSED
                    if string(row, "status") in CLOSED_INITIATIVE_STATUSES
                    else TrackerScopeState.OPEN
                ),
                project_ids=frozenset(strings(row, "project_ids")),
                lead_team_key=team_keys.get(optional_identifier(row, "team_id") or ""),
                parent_id=optional_identifier(row, "parent_initiative_id"),
            )
            for row in rows
        ]

    async def _resolve_me(self) -> Actor:
        """Ask the API who the API key acts as.

        Returns:
            The person behind a personal key, the agent behind an agent key, or the
            workspace's app actor.

        Raises:
            StanduplessAPIError: If the API refuses the request for another reason.
        """
        try:
            me = await self._http.request("GET", "/api/users/me", missing="me")
        except StanduplessAPIError as error:
            if error.error_code != WORKSPACE_KEY_HAS_NO_USER:
                raise
            workspace = await self._http.request("GET", self._workspace_path, missing="workspace")
            return Actor(
                actor_id=f"{SERVICE_SUBJECT_PREFIX}{self._config.workspace_id}",
                name=string(workspace, "name"),
                kind=ActorKind.APP,
            )
        return Actor(
            actor_id=identifier(me, "id"), name=string(me, "display_name"), kind=_user_kind(me)
        )

    async def _parent_key(self, raw: JsonObject) -> str | None:
        """Find the key of an issue's parent, reading the parent when the issue lacks it.

        Standupless names the parent's key only on its list routes; a single-issue read or
        a create answer carries the parent's id alone (STUP-966).

        Args:
            raw: The issue as the API returns it.

        Returns:
            The parent's key, or None if the issue has no parent or its parent is gone.
        """
        parent_key = optional_identifier(raw, "parent_key")
        parent_id = optional_identifier(raw, "parent_id")
        if parent_key is not None or parent_id is None:
            return parent_key
        path = f"{self._workspace_path}/issues/{quote(parent_id, safe='')}"
        try:
            parent = await self._http.request("GET", path, missing=parent_id)
        except KeyError:
            return None
        return identifier(parent, "key")

    async def _project_name(self, project_id: str) -> str | None:
        """Read a project's name, once per project.

        Args:
            project_id: The project's id.

        Returns:
            The project's name, or None if the workspace no longer has it.
        """
        if project_id not in self._project_names:
            path = f"{self._workspace_path}/projects/{quote(project_id, safe='')}"
            try:
                row = await self._http.request("GET", path, missing=project_id)
            except KeyError:
                return None
            self._project_names[project_id] = string(row, "name")
        return self._project_names[project_id]

    async def _milestone_name(self, project_id: str, milestone_id: str) -> str | None:
        """Read a project milestone's name, rereading the project's milestones on a miss.

        Args:
            project_id: The project the milestone belongs to.
            milestone_id: The milestone's id.

        Returns:
            The milestone's name, or None if the project no longer lists it.
        """
        names = self._milestone_names.get(project_id)
        if names is None or milestone_id not in names:
            path = f"{self._workspace_path}/projects/{quote(project_id, safe='')}/milestones"
            try:
                rows = await self._http.pages(path, "milestones", {"limit": PAGE_LIMIT})
            except KeyError:
                return None
            names = {identifier(row, "milestone_id"): string(row, "name") for row in rows}
            self._milestone_names[project_id] = names
        return names.get(milestone_id)

    async def _read_issue(self, key: IssueKey) -> JsonObject:
        """Read an issue's raw representation by key.

        Args:
            key: The issue's key.

        Returns:
            The issue as the API returns it.

        Raises:
            KeyError: If the workspace has no such issue.
        """
        path = f"{self._workspace_path}/issues/by-key/{quote(key, safe='')}"
        return await self._http.request("GET", path, missing=key)

    async def _document_listing(self, project_id: str) -> JsonObject:
        """Read the document listing of a project, falling back to an initiative.

        Args:
            project_id: The project or initiative id.

        Returns:
            The listing as the API returns it.

        Raises:
            KeyError: If neither a project nor an initiative has the id.
        """
        return (await self._document_scope(project_id))[1]

    async def _document_scope(self, scope_id: str) -> tuple[str, JsonObject]:
        """Find whether an id is a project or an initiative, reading its document listing.

        Args:
            scope_id: The project or initiative id.

        Returns:
            The scope's documents path, such as `.../projects/<id>/documents`, and its
            listing as the API returns it.

        Raises:
            KeyError: If neither a project nor an initiative has the id.
        """
        encoded = quote(scope_id, safe="")
        project = f"{self._workspace_path}/projects/{encoded}/documents"
        try:
            return project, await self._http.request("GET", project, missing=scope_id)
        except KeyError:
            initiative = f"{self._workspace_path}/initiatives/{encoded}/documents"
            return initiative, await self._http.request("GET", initiative, missing=scope_id)

    async def _is_team(self, scope_id: str) -> bool:
        """Tell whether an id names one of the workspace's teams, by key or by id.

        Args:
            scope_id: The candidate team key, such as "OMNI", or team id.

        Returns:
            True if a team has that key, in any case, or that id, re-reading the teams
            once if none matches.
        """
        wanted = scope_id.casefold()
        for refresh in (False, True):
            if refresh:
                self._team_ids_by_key = None
            teams = await self._team_ids_by_key_map()
            if any(wanted == key.casefold() or scope_id == ident for key, ident in teams.items()):
                return True
        return False

    async def issue_from_wire(self, raw: JsonObject) -> Issue:
        """Convert the API's issue into the domain model.

        Args:
            raw: The issue as the API returns it.

        Returns:
            The issue.
        """
        key = identifier(raw, "key")
        team_id = identifier(raw, "team_id")
        assignee_id = optional_identifier(raw, "assignee_id")
        parent_key = await self._parent_key(raw)
        return Issue(
            key=IssueKey(key),
            title=string(raw, "title"),
            status=await self._status_of(raw),
            body=optional_string(raw, "body") or "",
            url=await self._issue_url(key),
            assignee=await self._member(assignee_id) if assignee_id else None,
            labels=await self._label_names(team_id, strings(raw, "label_ids")),
            project_id=optional_identifier(raw, "project_id"),
            parent=IssueKey(parent_key) if parent_key else None,
            milestone_id=optional_identifier(raw, "project_milestone_id"),
            estimate=optional_string(raw, "estimate"),
        )

    def comment_from_wire(self, key: IssueKey, raw: JsonObject) -> Comment:
        """Convert the API's comment into the domain model.

        Args:
            key: The key of the issue the comment is on.
            raw: The comment as the API returns it.

        Returns:
            The comment.
        """
        author = as_object(raw.get("author"), "a comment's author")
        author_id = identifier(author, "user_id")
        app = author_id.startswith(SERVICE_SUBJECT_PREFIX) or _user_kind(author) is ActorKind.APP
        kind = ActorKind.APP if app else ActorKind.HUMAN
        return Comment(
            comment_id=identifier(raw, "comment_id"),
            issue=key,
            author=Actor(
                actor_id=author_id,
                name=optional_string(author, "display_name") or author_id,
                kind=kind,
            ),
            body=string(raw, "body"),
            created_at=timestamp(raw, "created_at"),
            parent_id=optional_identifier(raw, "parent_comment_id"),
        )

    async def _status_of(self, raw: JsonObject) -> Status:
        """Resolve an issue's status, treating the triage queue as the triage category.

        Args:
            raw: The issue as the API returns it.

        Returns:
            The issue's status.

        Raises:
            StanduplessProtocolError: If the issue's team has no such status.
        """
        status_id = identifier(raw, "status_id")
        if status_id == TRIAGE_STATUS_ID or flag(raw, "in_triage"):
            return Status(TRIAGE_STATUS_NAME, StatusCategory.TRIAGE)
        team_id = identifier(raw, "team_id")
        statuses = await self._team_statuses(team_id)
        if status_id not in statuses:
            statuses = await self._team_statuses(team_id, refresh=True)
        if status_id not in statuses:
            msg = f"issue {string(raw, 'key')} names a status its team does not have"
            raise StanduplessProtocolError(msg)
        return statuses[status_id].status

    async def _default_status_id(self, team_id: str, category: StatusCategory) -> str:
        """Pick a team's first visible status in a category.

        Args:
            team_id: The team whose workflow to use.
            category: The category to pick from.

        Returns:
            The id of the lowest-positioned visible status in the category.

        Raises:
            ValueError: If the team has no visible status in the category.
        """
        candidates = [
            entry
            for entry in (await self._team_statuses(team_id, refresh=True)).values()
            if entry.status.category is category and not entry.hidden
        ]
        if not candidates:
            msg = f"team {team_id} has no visible {category.value} status"
            raise ValueError(msg)
        return min(candidates, key=lambda entry: entry.position).status_id

    async def _named_status_id(self, team_id: str, team_key: str, named: str) -> str | None:
        """Resolve a status a draft names, by identifier or by name in any case.

        Args:
            team_id: The team whose workflow to use.
            team_key: The team's key, for the error.
            named: The status's identifier or name.

        Returns:
            The status's identifier, or None when it names the triage queue.

        Raises:
            ValueError: If the team has no such status, listing the visible ones.
        """
        wanted = named.strip()
        if wanted.casefold() in {TRIAGE_STATUS_ID, TRIAGE_STATUS_NAME.casefold()}:
            return None
        statuses = await self._team_statuses(team_id, refresh=True)
        if wanted in statuses:
            return wanted
        for entry in sorted(statuses.values(), key=lambda entry: entry.position):
            if entry.status.name.casefold() == wanted.casefold():
                return entry.status_id
        names = ", ".join(
            entry.status.name
            for entry in sorted(statuses.values(), key=lambda entry: entry.position)
            if not entry.hidden
        )
        msg = f"team {team_key} has no status {named!r}; name one of {names}"
        raise ValueError(msg)

    async def _team_statuses(
        self, team_id: str, *, refresh: bool = False
    ) -> dict[str, _TeamStatus]:
        """Read a team's statuses, hidden ones included, from the cache or the API.

        Args:
            team_id: The team whose statuses to read.
            refresh: Whether to bypass the cache.

        Returns:
            The team's statuses by id.
        """
        if refresh or team_id not in self._statuses:
            body = await self._http.request(
                "GET",
                f"{self._workspace_path}/teams/{quote(team_id, safe='')}/statuses",
                params={"include_hidden": True},
                missing=team_id,
            )
            self._statuses[team_id] = {
                identifier(row, "id"): _TeamStatus(
                    status_id=identifier(row, "id"),
                    status=Status(string(row, "name"), _category(string(row, "category"))),
                    position=integer(row, "position"),
                    hidden=flag(row, "hidden"),
                )
                for row in objects(body, "statuses")
            }
        return self._statuses[team_id]

    async def _label_names(self, team_id: str, label_ids: tuple[str, ...]) -> tuple[str, ...]:
        """Resolve label ids to names through the team's effective labels.

        Args:
            team_id: The team the labelled issue belongs to.
            label_ids: The issue's label ids.

        Returns:
            The labels' names, skipping any id the team cannot see.
        """
        if not label_ids:
            return ()
        labels = self._labels.get(team_id)
        if labels is None or any(label_id not in labels for label_id in label_ids):
            body = await self._http.request(
                "GET",
                f"{self._workspace_path}/teams/{quote(team_id, safe='')}/labels",
                params={"include_hidden": True},
                missing=team_id,
            )
            labels = {identifier(row, "id"): string(row, "name") for row in objects(body, "labels")}
            self._labels[team_id] = labels
        return tuple(labels[label_id] for label_id in label_ids if label_id in labels)

    async def _team_id(self, team_key: str) -> str:
        """Resolve a team's key prefix to its id, re-reading the teams once if unseen.

        Args:
            team_key: The team's key prefix, such as "OMNI".

        Returns:
            The team's id.

        Raises:
            KeyError: If the workspace has no such team.
        """
        teams = await self._team_ids_by_key_map()
        if team_key not in teams:
            self._team_ids_by_key = None
            teams = await self._team_ids_by_key_map()
        return teams[team_key]

    async def _label_ids(self, team_id: str, names: Sequence[str]) -> tuple[str, ...]:
        """Resolve label names to ids on a team, creating the labels it lacks.

        Args:
            team_id: The team the labels must apply to.
            names: The label names.

        Returns:
            The labels' ids, in the order named, without repeats.
        """
        wanted = tuple(dict.fromkeys(names))
        if not wanted:
            return ()
        body = await self._http.request(
            "GET",
            f"{self._workspace_path}/teams/{quote(team_id, safe='')}/labels",
            params={"include_hidden": True},
            missing=team_id,
        )
        rows = objects(body, "labels")
        labels = {identifier(row, "id"): string(row, "name") for row in rows}
        self._labels[team_id] = labels
        ids_by_name = {name: label_id for label_id, name in labels.items()}
        resolved: list[str] = []
        for name in wanted:
            label_id = ids_by_name.get(name)
            if label_id is None:
                created = await self._http.request(
                    "POST",
                    f"{self._workspace_path}/teams/{quote(team_id, safe='')}/labels",
                    json={"name": name, "color": NEW_LABEL_COLOR},
                    missing=team_id,
                )
                label_id = identifier(created, "id")
                labels[label_id] = name
            resolved.append(label_id)
        return tuple(resolved)

    async def _member(self, user_id: str) -> Actor:
        """Resolve a workspace member to an actor.

        Args:
            user_id: The member's user id.

        Returns:
            The member, named by display name, or by id when the workspace no longer
            lists them.
        """
        if self._members is None or user_id not in self._members:
            body = await self._http.request(
                "GET", f"{self._workspace_path}/members", missing="members"
            )
            self._members = {
                identifier(row, "user_id"): string(row, "display_name")
                for row in objects(body, "members")
            }
        return Actor(actor_id=user_id, name=self._members.get(user_id, user_id))

    async def _team_ids_by_key_map(self) -> dict[str, str]:
        """Read the workspace's teams, mapping each key prefix to its team id.

        Returns:
            Team ids by key prefix, such as "OMNI".
        """
        if self._team_ids_by_key is None:
            body = await self._http.request("GET", f"{self._workspace_path}/teams", missing="teams")
            self._team_ids_by_key = {
                string(row, "key_prefix"): identifier(row, "id") for row in objects(body, "teams")
            }
        return self._team_ids_by_key

    async def _issue_url(self, key: str) -> str:
        """Build an issue's web URL from the workspace's slug.

        Args:
            key: The issue's key.

        Returns:
            The issue's URL in the web app.
        """
        return await self._web_url("issues", key)

    async def _web_url(self, collection: str, entity_id: str) -> str:
        """Build an entity's web URL from the workspace's slug.

        Args:
            collection: The entity's collection in the web app, such as "issues".
            entity_id: The entity's key or ID.

        Returns:
            The entity's URL in the web app.
        """
        if self._slug is None:
            workspace = await self._http.request("GET", self._workspace_path, missing="workspace")
            self._slug = string(workspace, "slug")
        base = self._config.web_url.rstrip("/")
        return f"{base}/w/{quote(self._slug, safe='')}/{collection}/{quote(entity_id, safe='')}"


def _project_state(row: JsonObject) -> TrackerScopeState:
    """Classify a project as open, closed or archived.

    Args:
        row: The project as the API returns it.

    Returns:
        Archived when the project is archived, closed when its status is completed or
        cancelled, and open otherwise.
    """
    if optional_string(row, "archived_at") is not None:
        return TrackerScopeState.ARCHIVED
    if string(row, "status") in CLOSED_PROJECT_STATUSES:
        return TrackerScopeState.CLOSED
    return TrackerScopeState.OPEN


def _target_date(row: JsonObject) -> date | None:
    """Read a milestone's target date.

    Args:
        row: The milestone as the API lists it.

    Returns:
        The day it is due, or None when it has none.

    Raises:
        StanduplessProtocolError: If the target date is not an ISO 8601 date.
    """
    raw = optional_string(row, "target_date")
    if raw is None:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as error:
        msg = f"expected 'target_date' to be an ISO 8601 date, not {raw!r}"
        raise StanduplessProtocolError(msg) from error


def _category(raw: str) -> StatusCategory:
    """Parse a Standupless status category.

    Args:
        raw: The category as the API names it.

    Returns:
        The matching category.

    Raises:
        StanduplessProtocolError: If the category is unknown.
    """
    try:
        return StatusCategory(raw)
    except ValueError as error:
        msg = f"unknown status category {raw!r}"
        raise StanduplessProtocolError(msg) from error


def _user_kind(user: JsonObject) -> ActorKind:
    """Read whether a Standupless user is an agent or a person.

    Args:
        user: The user, or a comment's author, as the API returns it.

    Returns:
        An app for a user whose `kind` is "app", and a human otherwise, including when
        the API does not send the field.
    """
    return ActorKind.APP if user.get("kind") == APP_USER_KIND else ActorKind.HUMAN
