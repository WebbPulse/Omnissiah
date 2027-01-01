"""In-memory implementations of every core Protocol, for tests."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import itertools
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import anyio.lowlevel

from omnissiah.core import (
    MERGEABLE_STATES,
    AgentSessionRef,
    AuthMode,
    BudgetRefusal,
    Comment,
    DailyLedger,
    Document,
    EventPage,
    Issue,
    IssueKey,
    IssueSummary,
    Lease,
    LeaseLostError,
    ProjectStatus,
    PullRequest,
    PullRequestState,
    Reservation,
    Review,
    ReviewState,
    RuntimeStatus,
    Status,
    StatusCategory,
    TrackerCapability,
    TrafficState,
    TurnOutcome,
    TurnResult,
    check_session_update,
    merge_wakes,
    merged_not_before,
    split_due,
    unseen_entries,
)
from omnissiah.core.constraints import Constraint, authorize_lift
from omnissiah.core.directive import directive_from_description
from omnissiah.core.escalation import DecisionRequest, EscalationKind, EscalationReceipt
from omnissiah.core.manifest import normalize_path
from omnissiah.core.merging import RuleSuite, RuleSuiteResult
from omnissiah.core.models import RebaseOutcome
from omnissiah.core.registry import (
    KillSwitchState,
    TrackerInitiative,
    TrackerProject,
    TrackerScopeState,
    merge_change,
    with_status,
    with_wake,
)
from omnissiah.core.subagents import SubagentReply
from omnissiah.core.verification import CheckEvidence, CheckStatus, VerificationRecord
from omnissiah.core.watches import Watch
from omnissiah.core.worktrees import WorktreeEntry

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable, Mapping, Sequence
    from pathlib import Path

    from omnissiah.core import (
        Actor,
        AgentActivity,
        AgentId,
        AuditEvent,
        CheckRun,
        CredentialProvider,
        Directive,
        Event,
        FileUpload,
        IssueDraft,
        IssuePriority,
        MergeMethod,
        PlanStep,
        ProjectDraft,
        ProjectMilestone,
        PullRequestDraft,
        RelationKind,
        RuntimeConfig,
        Scope,
        SdkEnv,
        Secret,
        SessionKey,
        SessionLink,
        SessionListSubkeysKey,
        SessionRef,
        SessionStoreEntry,
        SessionStoreListEntry,
        Wake,
    )
    from omnissiah.core.constraints import Rule
    from omnissiah.core.escalation import DecisionAnswer, Escalation
    from omnissiah.core.manifest import Autonomy, TrackerScope, VerificationCheck
    from omnissiah.core.merging import MergeHalt, MergeWait
    from omnissiah.core.models import CheckReport, ReviewThread
    from omnissiah.core.ownership import Principal
    from omnissiah.core.registry import Sme, SmeChange, SmeStatus
    from omnissiah.core.repair import Repair, RepairKind
    from omnissiah.core.subagents import SubagentSpec
    from omnissiah.core.watches import WatchDraft
    from omnissiah.core.worktrees import Worktree
    from omnissiah.tools import ReviewVerdict

EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
BASE_SHA = "0" * 40
CLOSED = frozenset({StatusCategory.COMPLETED, StatusCategory.CANCELLED})
CLOSED_PROJECT_STATUSES = frozenset({ProjectStatus.COMPLETED, ProjectStatus.CANCELLED})
MIN_SEARCH_LENGTH = 2
WORKFLOW = (
    Status("Triage", StatusCategory.TRIAGE),
    Status("Backlog", StatusCategory.BACKLOG),
    Status("Todo", StatusCategory.UNSTARTED),
    Status("In Progress", StatusCategory.STARTED),
    Status("Done", StatusCategory.COMPLETED),
    Status("Cancelled", StatusCategory.CANCELLED),
)


@dataclass(slots=True)
class ManualClock:
    """A clock that moves only when told to.

    Attributes:
        now: The current time.
    """

    now: datetime = EPOCH

    def __call__(self) -> datetime:
        """Return the current time.

        Returns:
            The current time.
        """
        return self.now

    def advance(self, delta: timedelta) -> None:
        """Move the clock forward.

        Args:
            delta: How far to move it.
        """
        self.now += delta


class InMemoryEventSource:
    """An event source over a list of published events, paged by index."""

    def __init__(self, page_size: int = 100) -> None:
        """Create an empty source.

        Args:
            page_size: The most events returned by one poll.
        """
        self.page_size = page_size
        self.events: list[Event] = []

    def publish(self, *events: Event) -> None:
        """Make events available to later polls.

        Args:
            *events: The events to publish, oldest first.
        """
        self.events.extend(events)

    async def poll(self, cursor: str | None) -> EventPage:
        """Read the events after a cursor.

        Args:
            cursor: The index to read from, as a string, or None for the beginning.

        Returns:
            The next page of events and the cursor after it.
        """
        start = int(cursor) if cursor is not None else 0
        end = min(start + self.page_size, len(self.events))
        return EventPage(
            events=tuple(self.events[start:end]),
            cursor=str(end),
            has_more=end < len(self.events),
        )


class InMemoryTracker:
    """A tracker held in dictionaries, with or without native agent sessions."""

    def __init__(
        self,
        me: Actor,
        *,
        capabilities: frozenset[TrackerCapability] = frozenset(TrackerCapability),
        clock: ManualClock | None = None,
    ) -> None:
        """Create an empty tracker.

        Args:
            me: The actor Omnissiah acts as.
            capabilities: The features to advertise. Without `AGENT_SESSIONS`, final
                activities become comments.
            clock: The clock that stamps comments.
        """
        self.me = me
        self.capabilities = capabilities
        self.clock = clock or ManualClock()
        self.issues: dict[IssueKey, Issue] = {}
        self.comments: dict[IssueKey, list[Comment]] = {}
        self.links: dict[IssueKey, dict[str, str]] = {}
        self.documents: dict[str, list[Document]] = {}
        self.sessions: dict[IssueKey, AgentSessionRef] = {}
        self.activities: dict[str, list[AgentActivity]] = {}
        self.session_links: dict[str, list[SessionLink]] = {}
        self.session_plans: dict[str, tuple[PlanStep, ...]] = {}
        self.session_summaries: dict[str, str] = {}
        self.projects: dict[str, TrackerProject] = {}
        self.initiatives: dict[str, TrackerInitiative] = {}
        self.teams: set[str] | None = None
        self.drafts: list[IssueDraft] = []
        self.relations: dict[IssueKey, set[tuple[RelationKind, IssueKey]]] = {}
        self.uploads: dict[IssueKey, list[FileUpload]] = {}
        self.priorities: dict[IssueKey, IssuePriority] = {}
        self.estimates: dict[IssueKey, str] = {}
        self.milestones: dict[IssueKey, str | None] = {}
        self.project_milestones: dict[str, list[ProjectMilestone]] = {}
        self.workflow: tuple[Status, ...] = WORKFLOW
        self.archived_issues: set[IssueKey] = set()
        self.archived_projects: set[str] = set()
        self.project_statuses: dict[str, ProjectStatus] = {}
        self.descriptions: dict[str, str] = {}
        self.directives: dict[str, Directive | None] = {}
        self.directive_reads: list[str] = []
        self._ids = itertools.count(1)

    def add_project(self, project: TrackerProject) -> None:
        """Store or replace a project.

        Args:
            project: The project to store.
        """
        self.projects[project.project_id] = project

    def add_initiative(self, initiative: TrackerInitiative) -> None:
        """Store or replace an initiative.

        Args:
            initiative: The initiative to store.
        """
        self.initiatives[initiative.initiative_id] = initiative

    def add_issue(self, issue: Issue) -> None:
        """Store or replace an issue.

        Args:
            issue: The issue to store.
        """
        self.issues[issue.key] = issue
        self.comments.setdefault(issue.key, [])

    def _issue(self, key: IssueKey) -> Issue:
        """Look up an issue.

        Args:
            key: The issue's key.

        Returns:
            The issue.

        Raises:
            KeyError: If there is no such issue.
        """
        return self.issues[key]

    async def whoami(self) -> Actor:
        """Return the actor Omnissiah acts as.

        Returns:
            The configured actor.
        """
        return self.me

    async def get_issue(self, key: IssueKey) -> Issue:
        """Fetch a single issue with its project, milestone and estimate.

        Args:
            key: The key of the issue to fetch.

        Returns:
            The issue, its estimate and milestone read from `estimates` and `milestones`
            when they hold the key, and its project and milestone named from `projects`
            and `project_milestones` when they list them.
        """
        issue = self._issue(key)
        milestone_id = self.milestones.get(key, issue.milestone_id)
        project = self.projects.get(issue.project_id) if issue.project_id else None
        listed = self.project_milestones.get(issue.project_id or "", [])
        milestone = next((m for m in listed if m.milestone_id == milestone_id), None)
        milestone_name = issue.milestone_name if milestone is None else milestone.name
        return replace(
            issue,
            project_name=issue.project_name if project is None else project.name,
            milestone_id=milestone_id,
            milestone_name=None if milestone_id is None else milestone_name,
            estimate=self.estimates.get(key, issue.estimate),
        )

    async def list_scope(self, scope: Scope) -> Sequence[Issue]:
        """List the open issues inside a scope.

        Args:
            scope: The scope to list.

        Returns:
            The matching open issues, by key.
        """
        return sorted(
            (
                issue
                for issue in self.issues.values()
                if scope.contains(issue)
                and issue.status.category not in CLOSED
                and issue.key not in self.archived_issues
            ),
            key=lambda issue: issue.key,
        )

    async def list_comments(self, key: IssueKey) -> Sequence[Comment]:
        """List an issue's comments.

        Args:
            key: The issue whose comments to list.

        Returns:
            The comments, oldest first.
        """
        self._issue(key)
        return tuple(self.comments[key])

    async def comment(self, key: IssueKey, body: str, *, parent_id: str | None = None) -> Comment:
        """Post a comment as Omnissiah.

        Args:
            key: The issue to comment on.
            body: The comment's text.
            parent_id: The comment to reply to, if any.

        Returns:
            The posted comment.
        """
        self._issue(key)
        posted = Comment(
            comment_id=f"c{next(self._ids)}",
            issue=key,
            author=self.me,
            body=body,
            created_at=self.clock(),
            parent_id=parent_id,
        )
        self.comments[key].append(posted)
        return posted

    async def update_comment(self, key: IssueKey, comment_id: str, body: str) -> Comment:
        """Rewrite a comment's body in place, keeping its position and author.

        Args:
            key: The issue the comment is on.
            comment_id: The comment to rewrite.
            body: The comment's new text.

        Returns:
            The comment after the edit.

        Raises:
            KeyError: If there is no such issue or comment.
        """
        self._issue(key)
        comments = self.comments[key]
        for index, existing in enumerate(comments):
            if existing.comment_id == comment_id:
                comments[index] = replace(existing, body=body)
                return comments[index]
        raise KeyError(comment_id)

    async def set_status(self, key: IssueKey, category: StatusCategory) -> Issue:
        """Move an issue to a category, using the category's name as the status name.

        Args:
            key: The issue to move.
            category: The category to move it to.

        Returns:
            The moved issue.
        """
        moved = replace(self._issue(key), status=Status(category.value.title(), category))
        self.issues[key] = moved
        return moved

    async def move_to_project(
        self, key: IssueKey, project_id: str, *, milestone_id: str | None = None
    ) -> Issue:
        """Move an issue into a project, and into one of its milestones or none.

        Args:
            key: The issue to move.
            project_id: The project to move it into.
            milestone_id: The milestone to put it in, or None for none.

        Returns:
            The moved issue.
        """
        moved = replace(self._issue(key), project_id=project_id)
        self.issues[key] = moved
        self.milestones[key] = milestone_id
        return moved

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
        """Edit an issue, changing only the fields given.

        Args:
            key: The issue to edit.
            title: The new title, or None to keep it.
            body: The new description, or None to keep it.
            priority: The new priority, or None to keep it.
            labels: The label names to replace the issue's labels with, or None to keep.
            estimate: The new estimate, or None to keep it.

        Returns:
            The edited issue.

        Raises:
            ValueError: If the estimate is blank.
        """
        issue = self._issue(key)
        if estimate is not None and not estimate.strip():
            msg = "an estimate must not be blank"
            raise ValueError(msg)
        edited = replace(
            issue,
            title=issue.title if title is None else title,
            body=issue.body if body is None else body,
            labels=issue.labels if labels is None else tuple(dict.fromkeys(labels)),
        )
        self.issues[key] = edited
        if priority is not None:
            self.priorities[key] = priority
        if estimate is not None:
            self.estimates[key] = estimate
        return edited

    async def search_issues(self, team_key: str, query: str) -> Sequence[IssueSummary]:
        """Find a team's unarchived issues whose title or body holds every query word.

        Args:
            team_key: The team to search.
            query: The words to search for, matched without regard to case.

        Returns:
            The matching issues, by key, or none for a query under two characters.

        Raises:
            KeyError: If `teams` is set and lacks the team.
        """
        if self.teams is not None and team_key not in self.teams:
            raise KeyError(team_key)
        words = query.casefold().split()
        if len(query.strip()) < MIN_SEARCH_LENGTH or not words:
            return ()
        return [
            IssueSummary(key=issue.key, title=issue.title, status=issue.status, url=issue.url)
            for issue in sorted(self.issues.values(), key=lambda issue: issue.key)
            if issue.team_key == team_key
            and issue.key not in self.archived_issues
            and all(word in f"{issue.title}\n{issue.body}".casefold() for word in words)
        ]

    async def archive_issue(self, key: IssueKey) -> None:
        """Archive an issue, leaving it readable but out of scopes and searches.

        Args:
            key: The issue to archive.
        """
        self._issue(key)
        self.archived_issues.add(key)

    async def unarchive_issue(self, key: IssueKey) -> None:
        """Restore an archived issue.

        Args:
            key: The issue to restore.
        """
        self._issue(key)
        self.archived_issues.discard(key)

    async def attach_link(self, key: IssueKey, url: str, title: str) -> None:
        """Attach a link once.

        Args:
            key: The issue to attach to.
            url: The link's target.
            title: The link's display text.
        """
        self._issue(key)
        self.links.setdefault(key, {}).setdefault(url, title)

    async def create_issue(self, draft: IssueDraft) -> Issue:
        """Create an issue in the draft's team, numbered after the team's highest issue.

        Args:
            draft: What to create.

        Returns:
            The created issue, in the named status of `workflow`, else in triage or the
            backlog.

        Raises:
            KeyError: If `teams` is set and lacks the draft's team, or the draft's parent
                is not an issue here.
            ValueError: If the draft names a status `workflow` lacks.
        """
        if self.teams is not None and draft.team_key not in self.teams:
            raise KeyError(draft.team_key)
        if draft.parent is not None:
            self._issue(draft.parent)
        if draft.status is not None:
            status = self._workflow_status(draft.team_key, draft.status)
        elif draft.triage:
            status = Status("Triage", StatusCategory.TRIAGE)
        else:
            status = Status("Backlog", StatusCategory.BACKLOG)
        self.drafts.append(draft)
        taken = [
            int(number)
            for team, _, number in (key.rpartition("-") for key in self.issues)
            if team == draft.team_key and number.isdigit()
        ]
        created = Issue(
            key=IssueKey(f"{draft.team_key}-{max(taken, default=0) + 1}"),
            title=draft.title,
            status=status,
            body=draft.body,
            labels=tuple(dict.fromkeys(draft.labels)),
            project_id=draft.project_id,
            parent=draft.parent,
        )
        self.add_issue(created)
        self.priorities[created.key] = draft.priority
        if draft.estimate is not None:
            self.estimates[created.key] = draft.estimate
        if draft.milestone_id is not None:
            self.milestones[created.key] = draft.milestone_id
        return created

    def _workflow_status(self, team_key: str, named: str) -> Status:
        """Resolve a status a draft names in the workflow, by name in any case.

        Args:
            team_key: The draft's team, for the error.
            named: The status's name.

        Returns:
            The status.

        Raises:
            ValueError: If the workflow has no such status, listing the ones it has.
        """
        for status in self.workflow:
            if status.name.casefold() == named.strip().casefold():
                return status
        names = ", ".join(status.name for status in self.workflow)
        msg = f"team {team_key} has no status {named!r}; name one of {names}"
        raise ValueError(msg)

    async def relate_issues(self, issue: IssueKey, target: IssueKey, kind: RelationKind) -> None:
        """Relate two issues once, keeping the inverse on the target.

        Args:
            issue: The issue the relation is read from.
            target: The other issue.
            kind: How `issue` relates to `target`.

        Raises:
            ValueError: If the issue and the target are the same issue.
        """
        self._issue(issue)
        self._issue(target)
        if issue == target:
            msg = f"issue {issue} cannot be related to itself"
            raise ValueError(msg)
        self.relations.setdefault(issue, set()).add((kind, target))
        self.relations.setdefault(target, set()).add((kind.inverse, issue))

    async def upload_attachment(self, key: IssueKey, upload: FileUpload) -> str:
        """Keep an uploaded file against its issue.

        Args:
            key: The issue to attach to.
            upload: The file.

        Returns:
            A fake URL naming the file.
        """
        self._issue(key)
        self.uploads.setdefault(key, []).append(upload)
        return f"https://files.test/{key}/{upload.filename}"

    async def list_milestones(self, project_id: str) -> Sequence[ProjectMilestone]:
        """List a project's milestones.

        Args:
            project_id: The project whose milestones to list.

        Returns:
            The milestones, or none for a project without any.
        """
        return tuple(self.project_milestones.get(project_id, ()))

    async def list_documents(self, project_id: str) -> Sequence[Document]:
        """List a project's documents.

        Args:
            project_id: The project whose documents to list.

        Returns:
            The documents.
        """
        return tuple(self.documents[project_id])

    async def save_document(
        self, scope_id: str, title: str, content: str, document_id: str | None = None
    ) -> Document:
        """Create a document on a scope, or rewrite one of its documents.

        A scope is known if it has documents, is a stored project or initiative, or is
        one of `teams` when that is set.

        Args:
            scope_id: The project, initiative or team key.
            title: The document's title.
            content: The document's Markdown.
            document_id: The scope's document to rewrite, or None to create one.

        Returns:
            The saved document.

        Raises:
            KeyError: If the scope is unknown, or has no such document.
        """
        if document_id is None:
            teams = self.teams or set()
            known = {*self.documents, *self.projects, *self.initiatives, *teams}
            if scope_id not in known:
                raise KeyError(scope_id)
            created = Document(f"doc-{next(self._ids)}", title, content)
            self.documents.setdefault(scope_id, []).append(created)
            return created
        documents = self.documents.get(scope_id, [])
        for index, document in enumerate(documents):
            if document.document_id == document_id:
                documents[index] = replace(document, title=title, content=content)
                return documents[index]
        raise KeyError(document_id)

    def describe_scope(
        self,
        scope_id: str,
        description: str | None,
        *,
        author_ids: tuple[str, ...] = ("user-owner",),
        author_is_human: bool = True,
    ) -> None:
        """Store a project's or initiative's description, as edited now.

        Args:
            scope_id: The project or initiative.
            description: Its Markdown description, or None for none.
            author_ids: Who edited it, or empty if unknown.
            author_is_human: Whether those authors are human members of the workspace.
        """
        self.directives[scope_id] = directive_from_description(
            description,
            updated_at=self.clock(),
            author_ids=author_ids,
            author_is_human=author_is_human,
            url=f"https://tracker.test/{scope_id}",
        )

    async def scope_directive(self, scope: TrackerScope) -> Directive | None:
        """Read the directive of a project or initiative given a description.

        Args:
            scope: The project or initiative.

        Returns:
            Its directive, or None if it has no description or no directive section.
        """
        self.directive_reads.append(scope.id)
        return self.directives.get(scope.id)

    async def open_agent_session(self, key: IssueKey) -> AgentSessionRef:
        """Open, or reuse, the agent session on an issue.

        Args:
            key: The issue the session is for.

        Returns:
            The session.
        """
        self._issue(key)
        if key not in self.sessions:
            session = AgentSessionRef(session_id=f"s{next(self._ids)}", issue=key)
            self.sessions[key] = session
            self.activities[session.session_id] = []
        return self.sessions[key]

    async def post_activity(self, session: AgentSessionRef, activity: AgentActivity) -> None:
        """Record an activity, or post it as a comment without native sessions.

        Args:
            session: The session to report into.
            activity: The progress to report.
        """
        log = self.activities[session.session_id]
        if TrackerCapability.AGENT_SESSIONS in self.capabilities:
            log.append(activity)
        elif activity.is_final:
            log.append(activity)
            await self.comment(session.issue, activity.body)

    async def update_agent_session(
        self,
        session: AgentSessionRef,
        *,
        external_urls: Sequence[SessionLink] = (),
        plan: Sequence[PlanStep] | None = None,
        summary: str | None = None,
    ) -> None:
        """Record links, a plan and a summary, or drop them without native sessions.

        Args:
            session: The session to update.
            external_urls: Links to add to the session.
            plan: The plan to show, or None to keep it.
            summary: The session's one-line title, or None to keep it.

        Raises:
            KeyError: If the tracker has no such session.
        """
        check_session_update(plan, summary)
        if session.session_id not in self.activities:
            raise KeyError(session.session_id)
        if TrackerCapability.AGENT_SESSIONS not in self.capabilities:
            return
        links = self.session_links.setdefault(session.session_id, [])
        links.extend(link for link in external_urls if link not in links)
        if plan is not None:
            self.session_plans[session.session_id] = tuple(plan)
        if summary is not None:
            self.session_summaries[session.session_id] = summary

    async def list_projects(self) -> Sequence[TrackerProject]:
        """List every stored project.

        Returns:
            The projects, in insertion order.
        """
        return tuple(self.projects.values())

    async def list_initiatives(self) -> Sequence[TrackerInitiative]:
        """List every stored initiative.

        Returns:
            The initiatives, in insertion order.
        """
        return tuple(self.initiatives.values())

    async def create_project(self, draft: ProjectDraft) -> TrackerProject:
        """Store a new project, and add it to the draft's initiative if it names one.

        Args:
            draft: What to create.

        Returns:
            The created project.

        Raises:
            KeyError: If `teams` is set and lacks one of the draft's teams, or the draft
                names an initiative that is not stored.
        """
        if self.teams is not None:
            for team_key in draft.team_keys:
                if team_key not in self.teams:
                    raise KeyError(team_key)
        if draft.initiative_id is not None and draft.initiative_id not in self.initiatives:
            raise KeyError(draft.initiative_id)
        project_id = f"project-{next(self._ids)}"
        self.project_statuses[project_id] = draft.status
        self.descriptions[project_id] = draft.description
        project = TrackerProject(
            project_id=project_id,
            name=draft.name,
            state=self._project_state(project_id),
            team_keys=frozenset(draft.team_keys),
        )
        self.add_project(project)
        if draft.initiative_id is not None:
            self._link(draft.initiative_id, project_id)
        return project

    async def update_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        status: ProjectStatus | None = None,
        initiative_id: str | None = None,
    ) -> TrackerProject:
        """Edit a stored project, changing only the fields given.

        Args:
            project_id: The project to edit.
            name: The new name, or None to keep it.
            description: The new description, or None to keep it.
            status: The new stage, or None to keep it.
            initiative_id: An initiative to add the project to, or None.

        Returns:
            The edited project.

        Raises:
            KeyError: If there is no such project or initiative.
        """
        project = self.projects[project_id]
        if initiative_id is not None:
            self._link(initiative_id, project_id)
        if description is not None:
            self.descriptions[project_id] = description
        if status is not None:
            self.project_statuses[project_id] = status
        edited = replace(
            project,
            name=project.name if name is None else name,
            state=self._project_state(project_id),
        )
        self.add_project(edited)
        return edited

    async def archive_project(self, project_id: str) -> None:
        """Archive a stored project.

        Args:
            project_id: The project to archive.

        Raises:
            KeyError: If there is no such project.
        """
        if project_id not in self.projects:
            raise KeyError(project_id)
        self.archived_projects.add(project_id)
        self._restate(project_id)

    async def unarchive_project(self, project_id: str) -> None:
        """Restore an archived project to its stage's state.

        Args:
            project_id: The project to restore.

        Raises:
            KeyError: If there is no such project.
        """
        if project_id not in self.projects:
            raise KeyError(project_id)
        self.archived_projects.discard(project_id)
        self._restate(project_id)

    async def create_initiative(
        self, name: str, *, description: str = "", lead_team_key: str | None = None
    ) -> TrackerInitiative:
        """Store a new initiative with no projects.

        Args:
            name: The initiative's name.
            description: The initiative's description.
            lead_team_key: The team that leads it, or None for a workspace initiative.

        Returns:
            The created initiative.

        Raises:
            ValueError: If the name is blank.
            KeyError: If `teams` is set and lacks the lead team.
        """
        if not name.strip():
            msg = "an initiative needs a name"
            raise ValueError(msg)
        self._known_team(lead_team_key)
        initiative = TrackerInitiative(
            initiative_id=f"initiative-{next(self._ids)}", name=name, lead_team_key=lead_team_key
        )
        self.descriptions[initiative.initiative_id] = description
        self.add_initiative(initiative)
        return initiative

    async def set_initiative_lead_team(
        self, initiative_id: str, lead_team_key: str | None
    ) -> TrackerInitiative:
        """Set a stored initiative's lead team, or clear it.

        Args:
            initiative_id: The initiative.
            lead_team_key: The lead team's key, or None for a workspace initiative.

        Returns:
            The initiative after the change.

        Raises:
            KeyError: If there is no such initiative, or `teams` is set and lacks the team.
        """
        initiative = self.initiatives[initiative_id]
        self._known_team(lead_team_key)
        updated = replace(initiative, lead_team_key=lead_team_key)
        self.add_initiative(updated)
        return updated

    def _known_team(self, team_key: str | None) -> None:
        """Refuse a team key that `teams` lacks.

        Args:
            team_key: The team's key, or None for no team.

        Raises:
            KeyError: If `teams` is set and lacks the team.
        """
        if team_key is not None and self.teams is not None and team_key not in self.teams:
            raise KeyError(team_key)

    def _link(self, initiative_id: str, project_id: str) -> None:
        """Add a project to a stored initiative, keeping its other projects.

        Args:
            initiative_id: The initiative.
            project_id: The project to add.

        Raises:
            KeyError: If there is no such initiative.
        """
        initiative = self.initiatives[initiative_id]
        self.add_initiative(replace(initiative, project_ids=initiative.project_ids | {project_id}))

    def _project_state(self, project_id: str) -> TrackerScopeState:
        """Work out a project's state from whether it is archived and its stage.

        Args:
            project_id: The project.

        Returns:
            Archived, closed for a completed or cancelled stage, or open. A project stored
            without a stage keeps its stored open or closed state.
        """
        if project_id in self.archived_projects:
            return TrackerScopeState.ARCHIVED
        status = self.project_statuses.get(project_id)
        if status is None:
            stored = self.projects.get(project_id)
            if stored is not None and stored.state is TrackerScopeState.CLOSED:
                return TrackerScopeState.CLOSED
            return TrackerScopeState.OPEN
        if status in CLOSED_PROJECT_STATUSES:
            return TrackerScopeState.CLOSED
        return TrackerScopeState.OPEN

    def _restate(self, project_id: str) -> None:
        """Store a project again with the state its archive flag and stage give it.

        Args:
            project_id: The project.

        Raises:
            KeyError: If there is no such project.
        """
        project = self.projects[project_id]
        self.add_project(replace(project, state=self._project_state(project_id)))


class InMemoryForge:
    """A single-repository forge held in dictionaries.

    Attributes:
        readied: The numbers of the pull requests taken out of draft, in order.
        actions: The writes that change branches, in order, such as `merge 2`,
            `retarget 3 onto main` and `delete feature`.
        review_threads: How many unresolved review threads each pull request has.
        suites: The rule suites each branch reports, newest first.
        suites_hidden: Whether reading rule suites is refused, as for an installation
            without administration read.
    """

    def __init__(self, me: Actor, repo_id: int = 1) -> None:
        """Create an empty forge.

        Args:
            me: The actor Omnissiah acts as.
            repo_id: The repository's identifier.
        """
        self.me = me
        self.repo_id = repo_id
        self.heads: dict[str, str] = {}
        self.pull_requests: dict[int, PullRequest] = {}
        self.comments: dict[int, list[str]] = {}
        self.bodies: dict[int, str] = {}
        self.reviews: dict[int, list[Review]] = {}
        self.checks: dict[str, list[CheckRun]] = {}
        self.requested: dict[int, list[str]] = {}
        self.merges: list[tuple[int, MergeMethod]] = []
        self.files: dict[int, tuple[str, ...]] = {}
        self.readied: list[int] = []
        self.reports: dict[str, CheckReport] = {}
        self.threads: dict[int, list[ReviewThread]] = {}
        self.replies: list[tuple[str, str]] = []
        self.resolved: list[str] = []
        self.actions: list[str] = []
        self.review_threads: dict[int, int] = {}
        self.suites: dict[str, list[RuleSuite]] = {}
        self.suites_hidden = False
        self.broken: set[str] = set()
        self.break_on_merge: set[str] = set()
        self.suite_on_merge: RuleSuiteResult | None = RuleSuiteResult.PASS
        self.yield_on_merge = False
        self._numbers = itertools.count(1)

    def _fail_if_broken(self, operation: str) -> None:
        """Fail an operation a test broke.

        Args:
            operation: The method's name.

        Raises:
            ConnectionError: If the operation is in `broken`.
        """
        if operation in self.broken:
            msg = f"{operation} is broken"
            raise ConnectionError(msg)

    def add_pull_request(self, pull_request: PullRequest) -> None:
        """Store or replace a pull request, such as one opened by someone else.

        Args:
            pull_request: The pull request to store.
        """
        self.pull_requests[pull_request.number] = pull_request

    def _pull_request(self, number: int) -> PullRequest:
        """Look up a pull request.

        Args:
            number: The pull request number.

        Returns:
            The pull request.

        Raises:
            KeyError: If there is no such pull request.
        """
        return self.pull_requests[number]

    async def get_pull_request(self, number: int) -> PullRequest:
        """Fetch a single pull request.

        Args:
            number: The pull request number.

        Returns:
            The pull request.
        """
        self._fail_if_broken("get_pull_request")
        return self._pull_request(number)

    async def open_pull_request(self, draft: PullRequestDraft) -> PullRequest:
        """Open a pull request from a branch in this repository.

        Args:
            draft: What to open.

        Returns:
            The opened pull request.
        """
        number = next(self._numbers)
        opened = PullRequest(
            number=number,
            title=draft.title,
            url=f"https://forge.invalid/pull/{number}",
            head_ref=draft.head_ref,
            base_ref=draft.base_ref,
            head_sha=self.heads.get(draft.head_ref, "0" * 40),
            head_repo_id=self.repo_id,
            base_repo_id=self.repo_id,
            author=self.me,
            draft=draft.draft,
        )
        self.pull_requests[number] = opened
        self.bodies[number] = draft.body
        return opened

    async def update_pull_request(
        self, number: int, *, title: str | None = None, body: str | None = None
    ) -> PullRequest:
        """Change a pull request's title or description.

        Args:
            number: The pull request number.
            title: The new title, or None to keep it.
            body: The new description, or None to keep it.

        Returns:
            The updated pull request.
        """
        self._fail_if_broken("update_pull_request")
        pull_request = self._pull_request(number)
        updated = replace(
            pull_request,
            title=pull_request.title if title is None else title,
            body=pull_request.body if body is None else body,
        )
        self.pull_requests[number] = updated
        if body is not None:
            self.bodies[number] = body
        self.actions.append(f"edit {number}")
        return updated

    async def comment_on_pull_request(self, number: int, body: str) -> None:
        """Record a comment on a pull request.

        Args:
            number: The pull request number.
            body: The comment's text.
        """
        self._pull_request(number)
        self.comments.setdefault(number, []).append(body)

    async def list_reviews(self, number: int) -> Sequence[Review]:
        """List a pull request's reviews.

        Args:
            number: The pull request number.

        Returns:
            The reviews, oldest first.
        """
        self._pull_request(number)
        return tuple(self.reviews.get(number, ()))

    async def list_files(self, number: int) -> Sequence[str]:
        """List the files a pull request changes, as set on `files`.

        Args:
            number: The pull request number.

        Returns:
            The files, or none if `files` has no entry for it.
        """
        self._pull_request(number)
        return self.files.get(number, ())

    async def check_report(self, check_id: str) -> CheckReport:
        """Read a check run's report, as set on `reports`.

        Args:
            check_id: The run's identifier.

        Returns:
            The report.

        Raises:
            KeyError: If `reports` has no entry for it.
        """
        return self.reports[check_id]

    async def list_review_threads(self, number: int) -> Sequence[ReviewThread]:
        """List a pull request's review threads, as set on `threads`.

        Args:
            number: The pull request number.

        Returns:
            The threads, or none if `threads` has no entry for it.
        """
        self._pull_request(number)
        return tuple(self.threads.get(number, ()))

    async def reply_to_review_thread(self, thread_id: str, body: str) -> None:
        """Record a reply on `replies`.

        Args:
            thread_id: The thread.
            body: The reply.
        """
        self.replies.append((thread_id, body))

    async def resolve_review_thread(self, thread_id: str) -> None:
        """Record a resolved thread on `resolved`.

        Args:
            thread_id: The thread.
        """
        self.resolved.append(thread_id)

    async def list_checks(self, sha: str) -> Sequence[CheckRun]:
        """List the check runs on a commit.

        Args:
            sha: The commit.

        Returns:
            The check runs.
        """
        return tuple(self.checks.get(sha, ()))

    async def request_review(self, number: int, reviewers: Sequence[str]) -> None:
        """Record a review request.

        Args:
            number: The pull request number.
            reviewers: The logins to request.
        """
        self._pull_request(number)
        self.requested.setdefault(number, []).extend(reviewers)

    async def merge(self, number: int, *, method: MergeMethod, expected_head_sha: str) -> None:
        """Merge a pull request at the expected commit.

        Args:
            number: The pull request number.
            method: How to merge.
            expected_head_sha: The head commit the merge must match.

        Raises:
            PermissionError: If the pull request comes from a fork.
            ValueError: If the head moved, the pull request is not open, or its merge
                state says the forge would not merge it.
        """
        if self.yield_on_merge:
            await anyio.lowlevel.checkpoint()
        pull_request = self._pull_request(number)
        if pull_request.is_fork:
            msg = "refusing to merge a fork pull request"
            raise PermissionError(msg)
        if pull_request.state is not PullRequestState.OPEN:
            msg = "pull request is not open"
            raise ValueError(msg)
        if pull_request.head_sha != expected_head_sha:
            msg = "head moved since review"
            raise ValueError(msg)
        if pull_request.merge_state is not None and pull_request.merge_state not in (
            MERGEABLE_STATES
        ):
            msg = f"the forge reports {pull_request.merge_state}"
            raise ValueError(msg)
        merge_sha = format(number, "040x")
        self.pull_requests[number] = replace(
            pull_request, state=PullRequestState.MERGED, merge_commit_sha=merge_sha
        )
        if self.suite_on_merge is not None:
            self.suites.setdefault(pull_request.base_ref, []).append(
                RuleSuite(
                    ref=f"refs/heads/{pull_request.base_ref}",
                    after_sha=merge_sha,
                    result=self.suite_on_merge,
                    actor_name=self.me.name,
                )
            )
        self.broken |= self.break_on_merge
        self.merges.append((number, method))
        self.actions.append(f"merge {number}")

    async def close_pull_request(self, number: int) -> PullRequest:
        """Close an open pull request without merging it.

        Args:
            number: The pull request number.

        Returns:
            The closed pull request.

        Raises:
            PermissionError: If the pull request comes from a fork.
            ValueError: If the pull request is not open.
        """
        self._fail_if_broken("close_pull_request")
        pull_request = self._pull_request(number)
        if pull_request.is_fork:
            msg = "refusing to close a fork pull request"
            raise PermissionError(msg)
        if pull_request.state is not PullRequestState.OPEN:
            msg = "pull request is not open"
            raise ValueError(msg)
        closed = replace(pull_request, state=PullRequestState.CLOSED)
        self.pull_requests[number] = closed
        self.actions.append(f"close {number}")
        return closed

    async def list_pull_requests(
        self, *, base_ref: str | None = None, head_ref: str | None = None
    ) -> Sequence[PullRequest]:
        """List the open pull requests, optionally by base or head branch.

        Args:
            base_ref: Only pull requests that merge into this branch, if given.
            head_ref: Only pull requests from this branch, if given.

        Returns:
            The open pull requests, by number.
        """
        return [
            replace(pull_request, merge_state=None)
            for _, pull_request in sorted(self.pull_requests.items())
            if pull_request.state is PullRequestState.OPEN
            and base_ref in {None, pull_request.base_ref}
            and head_ref in {None, pull_request.head_ref}
        ]

    async def unresolved_review_threads(self, number: int) -> int:
        """Count a pull request's unresolved review threads.

        Args:
            number: The pull request number.

        Returns:
            The count set in `review_threads`, zero by default.
        """
        self._pull_request(number)
        return self.review_threads.get(number, 0)

    async def retarget(self, number: int, base_ref: str) -> PullRequest:
        """Change the branch a pull request merges into.

        Args:
            number: The pull request number.
            base_ref: The new base branch.

        Returns:
            The pull request afterwards.
        """
        retargeted = replace(self._pull_request(number), base_ref=base_ref)
        self.pull_requests[number] = retargeted
        self.actions.append(f"retarget {number} onto {base_ref}")
        return retargeted

    async def delete_branch(self, branch: str) -> None:
        """Delete a branch, closing every open pull request based on it as GitHub does.

        Args:
            branch: The branch's name.
        """
        self._fail_if_broken("delete_branch")
        self.heads.pop(branch, None)
        for number, pull_request in self.pull_requests.items():
            if pull_request.state is PullRequestState.OPEN and pull_request.base_ref == branch:
                self.pull_requests[number] = replace(pull_request, state=PullRequestState.CLOSED)
        self.actions.append(f"delete {branch}")

    async def rule_suites(self, branch: str) -> Sequence[RuleSuite]:
        """Read the rule suites set for a branch.

        Args:
            branch: The branch's name.

        Returns:
            The suites in `suites`, none by default.

        Raises:
            PermissionError: If `suites_hidden` is set.
        """
        if self.suites_hidden:
            msg = "administration read is not granted"
            raise PermissionError(msg)
        return list(self.suites.get(branch, ()))

    async def mark_ready_for_review(self, number: int) -> PullRequest:
        """Take a pull request out of draft.

        Args:
            number: The pull request number.

        Returns:
            The pull request afterwards; one already ready is returned as it is.

        Raises:
            PermissionError: If the pull request comes from a fork.
            ValueError: If the pull request is not open.
        """
        pull_request = self._pull_request(number)
        if pull_request.is_fork:
            msg = "refusing to mark a fork pull request ready"
            raise PermissionError(msg)
        if pull_request.state is not PullRequestState.OPEN:
            msg = "pull request is not open"
            raise ValueError(msg)
        if not pull_request.draft:
            return pull_request
        ready = replace(pull_request, draft=False)
        self.pull_requests[number] = ready
        self.readied.append(number)
        return ready

    async def submit_review(
        self, number: int, body: str, *, event: ReviewVerdict = "COMMENT"
    ) -> Review:
        """Record a review by Omnissiah on a pull request's current head.

        Args:
            number: The pull request number.
            body: The review's summary.
            event: Whether to comment, approve or request changes.

        Returns:
            The submitted review.
        """
        pull_request = self._pull_request(number)
        review = Review(
            review_id=str(next(self._numbers)),
            author=self.me,
            state=_VERDICT_STATES[event],
            body=body,
            submitted_at=EPOCH,
            commit_sha=pull_request.head_sha,
        )
        self.reviews.setdefault(number, []).append(review)
        return review


_VERDICT_STATES: dict[ReviewVerdict, ReviewState] = {
    "COMMENT": ReviewState.COMMENTED,
    "APPROVE": ReviewState.APPROVED,
    "REQUEST_CHANGES": ReviewState.CHANGES_REQUESTED,
}


class InMemoryWorkspace:
    """Local git work simulated in dictionaries, pushing into an `InMemoryForge`."""

    def __init__(self, forge: InMemoryForge) -> None:
        """Create a workspace for a forge's repository.

        Args:
            forge: The forge whose branch heads pushes update.
        """
        self.forge = forge
        self.worktrees: dict[Path, str] = {}
        self.dirty: set[Path] = set()
        self.commits: dict[Path, str] = {}
        self.changed: dict[Path, set[str]] = {}
        self.bases: list[str | None] = []
        self.conflicts: dict[Path, tuple[str, ...]] = {}
        self.rebasing: set[Path] = set()
        self.rebased: list[tuple[Path, str]] = []
        self.rebase_origins: dict[Path, str] = {}
        self.force_pushes: list[tuple[str, str, str]] = []
        self.attached: list[Path] = []
        self._shas = itertools.count(1)

    def edit(self, worktree: Path, *paths: str) -> None:
        """Mark a worktree as having uncommitted changes.

        Args:
            worktree: The worktree.
            *paths: The repository-relative files changed, if any are of interest.
        """
        self.dirty.add(worktree)
        self.changed.setdefault(worktree, set()).update(paths)

    async def create_worktree(self, path: Path, branch: str, *, base: str | None = None) -> Path:
        """Record a new branch's worktree.

        Args:
            path: Where the worktree would live.
            branch: The new branch.
            base: The branch to cut from, or None for the default.

        Returns:
            The worktree's path.

        Raises:
            ValueError: If the branch is protected or already has a worktree.
        """
        if branch in {"main", "staging", base} or branch in self.worktrees.values():
            msg = f"cannot create branch {branch!r}"
            raise ValueError(msg)
        self.worktrees[path] = branch
        return path

    async def commit(self, worktree: Path, message: str) -> str:
        """Commit a worktree's changes.

        Args:
            worktree: The worktree.
            message: The commit message, which must not be empty.

        Returns:
            The new commit's SHA.

        Raises:
            ValueError: If the worktree is unknown or has no changes.
        """
        if worktree not in self.worktrees or worktree not in self.dirty or not message:
            msg = "nothing to commit"
            raise ValueError(msg)
        self.dirty.discard(worktree)
        sha = f"{next(self._shas):040x}"
        self.commits[worktree] = sha
        return sha

    async def push(self, worktree: Path, branch: str) -> None:
        """Point the forge's branch at the worktree's last commit, or `BASE_SHA` before one.

        Args:
            worktree: The worktree.
            branch: The branch to update.
        """
        self.forge.heads[branch] = self.commits.get(worktree, BASE_SHA)

    async def head(self, worktree: Path) -> str:
        """Read a worktree's last commit.

        Args:
            worktree: The worktree.

        Returns:
            Its last commit, or `BASE_SHA` before its first.

        Raises:
            KeyError: If the worktree is unknown.
        """
        if worktree not in self.worktrees:
            raise KeyError(worktree)
        return self.commits.get(worktree, BASE_SHA)

    async def changed_paths(self, worktree: Path, base: str | None = None) -> Sequence[str]:
        """List the files edited in a worktree.

        Args:
            worktree: The worktree.
            base: The branch compared against, recorded on `bases`.

        Returns:
            Every path passed to `edit` for the worktree, sorted.

        Raises:
            KeyError: If the worktree is unknown.
        """
        if worktree not in self.worktrees:
            raise KeyError(worktree)
        self.bases.append(base)
        return tuple(sorted(self.changed.get(worktree, set())))

    async def checkout_worktree(self, path: Path, branch: str) -> Path:
        """Record an existing branch's worktree, at the forge's head for the branch.

        A worktree already recorded at the path is kept as it is.

        Args:
            path: Where the worktree would live.
            branch: The branch, which must have a head on the forge.

        Returns:
            The worktree's path.

        Raises:
            ValueError: If the branch is protected or the forge has no head for it.
        """
        if branch in {"main", "staging"} or branch not in self.forge.heads:
            msg = f"cannot check out branch {branch!r}"
            raise ValueError(msg)
        if path in self.worktrees:
            return path
        self.worktrees[path] = branch
        self.commits[path] = self.forge.heads[branch]
        return path

    async def attach_worktree(self, path: Path, branch: str, *, prefer: Path | None = None) -> Path:
        """Find a branch's recorded worktree, or record one at the forge's head for it.

        Args:
            path: Where the worktree would live.
            branch: The branch.
            prefer: A worktree to use first, if recorded.

        Returns:
            `prefer` or `path` if recorded, else a recorded worktree under `path`'s
            parent with the branch, else `path`, newly recorded on the branch.

        Raises:
            ValueError: If the branch is protected, or neither a recorded worktree nor
                the forge has it.
        """
        if branch in {"main", "staging"}:
            msg = f"cannot attach branch {branch!r}"
            raise ValueError(msg)
        for candidate in (prefer, path):
            if candidate is not None and candidate in self.worktrees:
                return candidate
        for recorded, held in self.worktrees.items():
            if held == branch and recorded.is_relative_to(path.parent):
                return recorded
        if branch not in self.forge.heads:
            msg = f"no branch {branch!r} to attach"
            raise ValueError(msg)
        self.worktrees[path] = branch
        self.commits[path] = self.forge.heads[branch]
        self.attached.append(path)
        return path

    async def rebase(self, worktree: Path, onto: str) -> RebaseOutcome:
        """Rebase a worktree, stopping on the paths set on `conflicts` for it.

        Args:
            worktree: The worktree.
            onto: The branch rebased onto, recorded on `rebased`.

        Returns:
            A new commit, or the conflicted paths.

        Raises:
            KeyError: If the worktree is unknown.
        """
        if worktree not in self.worktrees:
            raise KeyError(worktree)
        self.rebased.append((worktree, onto))
        started_from = self.commits.get(worktree, BASE_SHA)
        conflicts = self.conflicts.pop(worktree, ())
        if conflicts:
            self.rebasing.add(worktree)
            self.rebase_origins[worktree] = started_from
            return RebaseOutcome(sha=None, started_from=started_from, conflicts=conflicts)
        return RebaseOutcome(sha=self._new_commit(worktree), started_from=started_from)

    async def continue_rebase(self, worktree: Path) -> RebaseOutcome:
        """Finish a stopped rebase.

        Args:
            worktree: The worktree.

        Returns:
            A new commit.

        Raises:
            ValueError: If no rebase is in progress.
        """
        if worktree not in self.rebasing:
            msg = "no rebase is in progress"
            raise ValueError(msg)
        self.rebasing.discard(worktree)
        self.dirty.discard(worktree)
        started_from = self.rebase_origins.pop(worktree)
        return RebaseOutcome(sha=self._new_commit(worktree), started_from=started_from)

    async def abort_rebase(self, worktree: Path) -> str:
        """Abandon a stopped rebase.

        Args:
            worktree: The worktree.

        Returns:
            The worktree's commit, unchanged.

        Raises:
            ValueError: If no rebase is in progress.
        """
        if worktree not in self.rebasing:
            msg = "no rebase is in progress"
            raise ValueError(msg)
        self.rebasing.discard(worktree)
        self.rebase_origins.pop(worktree, None)
        return self.commits.get(worktree, BASE_SHA)

    async def force_push(self, worktree: Path, branch: str, *, expected_sha: str) -> None:
        """Replace the forge's branch head if it is still at `expected_sha`.

        Args:
            worktree: The worktree.
            branch: The branch to replace.
            expected_sha: The commit the branch must still be at.

        Raises:
            ValueError: If the branch is protected or moved since `expected_sha`.
        """
        if branch in {"main", "staging"} or self.forge.heads.get(branch) != expected_sha:
            msg = f"refusing to force-push {branch!r}"
            raise ValueError(msg)
        self.force_pushes.append((branch, expected_sha, self.commits[worktree]))
        self.forge.heads[branch] = self.commits[worktree]

    def _new_commit(self, worktree: Path) -> str:
        """Give a worktree a new commit.

        Args:
            worktree: The worktree.

        Returns:
            The new commit's SHA.
        """
        sha = f"{next(self._shas):040x}"
        self.commits[worktree] = sha
        return sha


class InMemoryAuditSink:
    """An audit sink that keeps every event in a list."""

    def __init__(self) -> None:
        """Create an empty sink."""
        self.events: list[AuditEvent] = []

    async def record(self, event: AuditEvent) -> None:
        """Keep one event.

        Args:
            event: The event.
        """
        self.events.append(event)


class RecordingNotifier:
    """A notifier that keeps every escalation and returns the answers a test scripts.

    Attributes:
        escalations: Every escalation delivered, in order.
        answers: The scripted answer for each receipt, as `answer` sets it.
    """

    CHANNEL = "recording"

    def __init__(self) -> None:
        """Create a notifier with nothing delivered and nothing answered."""
        self.escalations: list[Escalation] = []
        self.answers: dict[EscalationReceipt, DecisionAnswer] = {}

    async def escalate(self, escalation: Escalation) -> EscalationReceipt:
        """Keep an escalation and make up where it went.

        Args:
            escalation: The escalation.

        Returns:
            A receipt: a decision on its own issue with comment id `n{count}`, or a human
            action on a made-up `HUMAN-{count}` issue.
        """
        self.escalations.append(escalation)
        number = len(self.escalations)
        if isinstance(escalation, DecisionRequest):
            return EscalationReceipt(
                EscalationKind.DECISION, self.CHANNEL, escalation.issue, f"n{number}"
            )
        return EscalationReceipt(
            EscalationKind.HUMAN_ACTION, self.CHANNEL, IssueKey(f"HUMAN-{number}")
        )

    def answer(self, receipt: EscalationReceipt, answer: DecisionAnswer) -> None:
        """Script the answer `read_answer` returns for a receipt.

        Args:
            receipt: The receipt, with any channel.
            answer: The answer.
        """
        self.answers[replace(receipt, channel=self.CHANNEL)] = answer

    async def read_answer(self, receipt: EscalationReceipt) -> DecisionAnswer | None:
        """Return the scripted answer for a receipt.

        Args:
            receipt: The receipt, with any channel.

        Returns:
            The scripted answer, or None.
        """
        return self.answers.get(replace(receipt, channel=self.CHANNEL))


class InMemoryAutonomyOverrides:
    """Runtime autonomy overrides kept in a dict."""

    def __init__(self) -> None:
        """Create an empty store."""
        self.overrides: dict[str, Autonomy] = {}

    async def levels(self) -> Mapping[str, Autonomy]:
        """Read every override in force.

        Returns:
            A copy of the overrides by scope id.
        """
        return dict(self.overrides)

    async def set_level(self, scope_id: str, level: Autonomy | None) -> None:
        """Override one scope's level, or clear its override.

        Args:
            scope_id: The manifest scope id.
            level: The level to enforce, or None to clear.
        """
        if level is None:
            self.overrides.pop(scope_id, None)
        else:
            self.overrides[scope_id] = level


type _StoreKey = tuple[str, str, str | None]


class InMemorySessionStore:
    """A session store held in a dictionary, deduplicating on entry `uuid`."""

    def __init__(self, clock: ManualClock | None = None) -> None:
        """Create an empty store.

        Args:
            clock: The clock that stamps session write times. Defaults to the system clock.
        """
        self.clock = clock
        self.entries: dict[_StoreKey, list[SessionStoreEntry]] = {}
        self.uuids: dict[_StoreKey, set[str]] = {}
        self.mtimes: dict[tuple[str, str], int] = {}
        self.fences: dict[str, int] = {}

    def _now_ms(self) -> int:
        """Return the current time in Unix epoch milliseconds.

        Returns:
            The time from the clock, or from the system if there is none.
        """
        now = self.clock() if self.clock is not None else datetime.now(UTC)
        return int(now.timestamp() * 1000)

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        """Store the entries not already held for the key.

        Args:
            key: The transcript to append to.
            entries: The entries, in order.
        """
        if not entries:
            return
        store_key = (key["project_key"], key["session_id"], key.get("subpath"))
        seen = self.uuids.setdefault(store_key, set())
        fresh = unseen_entries(seen, entries)
        self.entries.setdefault(store_key, []).extend(copy.deepcopy(fresh))
        seen.update(entry["uuid"] for entry in fresh if "uuid" in entry)
        self.mtimes[key["project_key"], key["session_id"]] = self._now_ms()

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        """Load a whole transcript.

        Args:
            key: The transcript to load.

        Returns:
            A copy of the stored entries, or None if nothing was stored.
        """
        stored = self.entries.get((key["project_key"], key["session_id"], key.get("subpath")))
        return copy.deepcopy(stored) if stored is not None else None

    async def list_sessions(self, project_key: str) -> list[SessionStoreListEntry]:
        """List the main sessions under a project key.

        Args:
            project_key: The project key to list.

        Returns:
            Each main session's ID and last write time.
        """
        return [
            {"session_id": session_id, "mtime": self.mtimes[project, session_id]}
            for project, session_id, subpath in self.entries
            if project == project_key and subpath is None
        ]

    async def delete(self, key: SessionKey) -> None:
        """Delete a transcript, cascading from a main transcript to its subagents.

        Args:
            key: The transcript to delete.
        """
        subpath = key.get("subpath")
        doomed = [
            store_key
            for store_key in self.entries
            if store_key[:2] == (key["project_key"], key["session_id"])
            and (subpath is None or store_key[2] == subpath)
        ]
        for store_key in doomed:
            del self.entries[store_key]
            del self.uuids[store_key]
        if subpath is None:
            self.mtimes.pop((key["project_key"], key["session_id"]), None)

    async def list_subkeys(self, key: SessionListSubkeysKey) -> list[str]:
        """List the subagent transcripts under a session.

        Args:
            key: The main session.

        Returns:
            Each subagent transcript's subpath.
        """
        return [
            subpath
            for project, session_id, subpath in self.entries
            if (project, session_id) == (key["project_key"], key["session_id"])
            and subpath is not None
        ]

    async def fence(self, project_key: str, token: int) -> None:
        """Raise a project key's fence to a token.

        Args:
            project_key: The project key.
            token: The writer's fencing token.

        Raises:
            LeaseLostError: If the fence is already larger than the token.
        """
        current = self.fences.get(project_key, 0)
        if current > token:
            msg = f"{project_key}: fencing token {token} is superseded by {current}"
            raise LeaseLostError(msg)
        self.fences[project_key] = token

    async def append_fenced(
        self, key: SessionKey, entries: list[SessionStoreEntry], token: int
    ) -> None:
        """Append unless a larger token has been seen for the key's project.

        Args:
            key: The transcript to append to.
            entries: The entries, in order.
            token: The writer's fencing token.
        """
        if not entries:
            return
        await self.fence(key["project_key"], token)
        await self.append(key, entries)

    async def delete_fenced(self, key: SessionKey, token: int) -> None:
        """Delete unless a larger token has been seen for the key's project.

        Args:
            key: The transcript to delete.
            token: The writer's fencing token.
        """
        await self.fence(key["project_key"], token)
        await self.delete(key)


@dataclass(slots=True)
class _Pending:
    """A wake waiting to be claimed.

    Attributes:
        wake: The wake.
        not_before: The earliest time it may be claimed.
    """

    wake: Wake
    not_before: datetime


class InMemoryLockQueue:
    """A lock queue held in dictionaries, driven by a manual clock.

    Attributes:
        clock: The clock that decides claimability and lease expiry.
        pending: Each agent's pending wake.
        deferred: Each agent's events that `defer` backed off, claimable at their own time.
        leases: Each leased agent's live lease.
    """

    def __init__(self, clock: ManualClock) -> None:
        """Create an empty queue.

        Args:
            clock: The clock that decides claimability and lease expiry.
        """
        self.clock = clock
        self.pending: dict[AgentId, _Pending] = {}
        self.deferred: dict[AgentId, _Pending] = {}
        self.leases: dict[AgentId, Lease] = {}
        self._tokens = itertools.count(1)

    def _requeue(self, wake: Wake, not_before: datetime) -> None:
        """Merge a wake into the agent's pending wake.

        The merged wake's claimable time is chosen by `merged_not_before`.

        Args:
            wake: The wake to add.
            not_before: The earliest time it may be claimed.
        """
        current = self.pending.get(wake.agent_id)
        if current is None:
            self.pending[wake.agent_id] = _Pending(wake, not_before)
        else:
            current.not_before = merged_not_before(
                current.wake, current.not_before, wake, not_before
            )
            current.wake = merge_wakes(current.wake, wake)

    def _reap_expired(self) -> None:
        """Return the wakes of expired leases to the queue."""
        now = self.clock()
        for agent_id, lease in list(self.leases.items()):
            if lease.is_expired(now):
                del self.leases[agent_id]
                self._requeue(lease.wake, now)

    def _live(self, lease: Lease) -> None:
        """Check that a lease is still the live one for its agent.

        Args:
            lease: The lease to check.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
        """
        self._reap_expired()
        current = self.leases.get(lease.agent_id)
        if current is None or current.token != lease.token:
            msg = f"lease for {lease.agent_id} was lost"
            raise LeaseLostError(msg)

    async def enqueue(self, wake: Wake, *, not_before: datetime | None = None) -> None:
        """Add a wake, merging it into the agent's pending wake.

        Args:
            wake: The wake to add.
            not_before: The earliest time it may be claimed, or None for now.
        """
        self._requeue(wake, not_before or self.clock())

    async def claim(self, holder: str, ttl: timedelta) -> Lease | None:
        """Lease the oldest claimable wake of an unleased agent.

        Re-wakes not yet due stay pending until their due time, as `split_due` decides.

        Args:
            holder: Who is claiming.
            ttl: How long the lease lasts.

        Returns:
            The lease, or None if nothing is claimable.
        """
        self._reap_expired()
        now = self.clock()
        ready: dict[AgentId, Wake] = {}
        for queue in (self.pending, self.deferred):
            for agent_id, waiting in queue.items():
                if agent_id in self.leases or waiting.not_before > now:
                    continue
                current = ready.get(agent_id)
                ready[agent_id] = (
                    waiting.wake if current is None else merge_wakes(current, waiting.wake)
                )
        split = {agent_id: split_due(wake, now) for agent_id, wake in ready.items()}
        due = [wake for wake, _ in split.values() if wake is not None]
        if not due:
            return None
        chosen = min(due, key=lambda wake: (wake.earliest, wake.agent_id))
        for queue in (self.pending, self.deferred):
            waiting = queue.get(chosen.agent_id)
            if waiting is not None and waiting.not_before <= now:
                del queue[chosen.agent_id]
        early = split[chosen.agent_id][1]
        if early is not None:
            self._requeue(early, early.earliest)
        lease = Lease(
            agent_id=chosen.agent_id,
            wake=chosen,
            token=str(next(self._tokens)),
            holder=holder,
            expires_at=now + ttl,
        )
        self.leases[lease.agent_id] = lease
        return lease

    async def renew(self, lease: Lease, ttl: timedelta) -> Lease:
        """Extend a live lease.

        Args:
            lease: The lease to extend.
            ttl: How long the lease lasts from now.

        Returns:
            The extended lease.
        """
        self._live(lease)
        renewed = replace(lease, expires_at=self.clock() + ttl)
        self.leases[lease.agent_id] = renewed
        return renewed

    async def complete(self, lease: Lease) -> None:
        """End a handled lease.

        Args:
            lease: The lease to end.
        """
        self._live(lease)
        del self.leases[lease.agent_id]

    async def release(self, lease: Lease, *, retry_at: datetime | None = None) -> None:
        """End a lease and put its wake back.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the wake may be claimed again, or None for now.
        """
        self._live(lease)
        del self.leases[lease.agent_id]
        self._requeue(lease.wake, retry_at or self.clock())

    async def defer(self, lease: Lease, *, retry_at: datetime) -> None:
        """End a failed lease, backing off only its own events.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the lease's events may be claimed again.
        """
        self._live(lease)
        del self.leases[lease.agent_id]
        current = self.deferred.get(lease.agent_id)
        if current is None:
            self.deferred[lease.agent_id] = _Pending(lease.wake, retry_at)
        else:
            current.wake = merge_wakes(current.wake, lease.wake)
            current.not_before = max(current.not_before, retry_at)


@dataclass(slots=True)
class InMemoryKeychain:
    """An OS keychain held in memory, empty unless given entries.

    Attributes:
        entries: Stored values keyed by service and account.
    """

    entries: dict[tuple[str, str], str] = field(default_factory=dict[tuple[str, str], str])

    def get_password(self, service: str, username: str) -> str | None:
        """Look up a stored value.

        Args:
            service: The service name.
            username: The account name.

        Returns:
            The stored value, or None.
        """
        return self.entries.get((service, username))


@dataclass(slots=True)
class StaticCredentialProvider:
    """A credential provider that always returns the same credential.

    Attributes:
        auth_mode: How the credential authenticates.
        secret: The credential, or None for Bedrock.
    """

    auth_mode: AuthMode
    secret: Secret | None = None

    async def resolve(self) -> Secret | None:
        """Return the credential.

        Returns:
            The configured credential.
        """
        return self.secret


class ScriptedRuntime:
    """A runtime that returns scripted results and records the SDK env of each turn."""

    def __init__(
        self,
        config: RuntimeConfig,
        credentials: CredentialProvider,
        results: Sequence[TurnResult] = (),
        threshold_tokens: int = 185_000,
    ) -> None:
        """Create a runtime.

        Args:
            config: The runtime configuration.
            credentials: Where the credential comes from.
            results: The results to return, in order. Once they run out, turns complete.
            threshold_tokens: The autocompact threshold to report from preflight.
        """
        self.config = config
        self.credentials = credentials
        self.results = list(results)
        self.threshold_tokens = threshold_tokens
        self.envs: list[SdkEnv] = []
        self.turns: list[tuple[Wake, SessionRef | None]] = []

    async def preflight(self) -> RuntimeStatus:
        """Report the configured auth mode and threshold.

        Returns:
            The runtime status.
        """
        return RuntimeStatus(
            auth_mode=self.config.auth_mode, autocompact_threshold_tokens=self.threshold_tokens
        )

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Build the turn's SDK env and return the next scripted result.

        Args:
            wake: The wake that triggered the turn.
            session: The session to resume, if any.

        Returns:
            The next scripted result, or a completed turn with no cost.
        """
        self.envs.append(self.config.sdk_env(await self.credentials.resolve()))
        self.turns.append((wake, session))
        if self.results:
            return self.results.pop(0)
        return TurnResult(
            agent_id=wake.agent_id, outcome=TurnOutcome.COMPLETED, session=session, cost_micro_usd=0
        )


class InMemoryBudget:
    """A global ledger and per-scope ledgers over `DailyLedger`, with idempotent settlement.

    Like `SqliteBudget`, a scope whose budget is below the amount holds its whole budget.
    """

    def __init__(
        self,
        cap_micro_usd: int,
        scope_caps: Mapping[str, int] | None = None,
        *,
        resets_at: datetime = EPOCH + timedelta(days=1),
    ) -> None:
        """Create a budget.

        Args:
            cap_micro_usd: The global daily cap, in millionths of a US dollar.
            scope_caps: Each budgeted scope's daily cap, by scope id.
            resets_at: The reset time every refusal names.
        """
        self.ledger = DailyLedger(cap_micro_usd=cap_micro_usd)
        self.scopes = {
            scope_id: DailyLedger(cap_micro_usd=cap) for scope_id, cap in (scope_caps or {}).items()
        }
        self.resets_at = resets_at
        self.settled: set[str] = set()
        self.reserved: list[tuple[AgentId, tuple[str, ...]]] = []
        self._holds: dict[str, dict[str, int]] = {}
        self._ids = itertools.count(1)

    async def reserve(
        self, agent_id: AgentId, micro_usd: int, scope_ids: Sequence[str] = ()
    ) -> Reservation | BudgetRefusal:
        """Hold an amount if it fits the global cap and every budgeted scope.

        Args:
            agent_id: The agent the turn is for.
            micro_usd: The amount to hold.
            scope_ids: The agent's scopes.

        Returns:
            The reservation, or a refusal naming the first cap it would exceed.
        """
        self.reserved.append((agent_id, tuple(scope_ids)))
        if micro_usd > self.ledger.remaining_micro_usd:
            return BudgetRefusal(scope_id=None, resets_at=self.resets_at)
        holds = {
            scope_id: min(micro_usd, self.scopes[scope_id].cap_micro_usd)
            for scope_id in dict.fromkeys(scope_ids)
            if scope_id in self.scopes
        }
        for scope_id, held in holds.items():
            if held > self.scopes[scope_id].remaining_micro_usd:
                return BudgetRefusal(scope_id=scope_id, resets_at=self.resets_at)
        self.ledger.try_reserve(micro_usd)
        for scope_id, held in holds.items():
            self.scopes[scope_id].try_reserve(held)
        reservation = Reservation(
            reservation_id=f"r{next(self._ids)}", agent_id=agent_id, micro_usd=micro_usd
        )
        self._holds[reservation.reservation_id] = holds
        return reservation

    async def settle(self, reservation: Reservation, spent_micro_usd: int) -> None:
        """Settle a reservation once.

        Args:
            reservation: The reservation to settle.
            spent_micro_usd: The amount actually spent.
        """
        if reservation.reservation_id in self.settled:
            return
        self.ledger.settle(reservation.micro_usd, spent_micro_usd)
        for scope_id, held in self._holds.pop(reservation.reservation_id, {}).items():
            self.scopes[scope_id].settle(held, spent_micro_usd)
        self.settled.add(reservation.reservation_id)

    async def remaining_micro_usd(self) -> int:
        """Return what remains of the cap.

        Returns:
            The remaining amount.
        """
        return self.ledger.remaining_micro_usd


class InMemoryRegistryStore:
    """An SME registry held in a dictionary."""

    def __init__(self) -> None:
        """Create an empty registry."""
        self.smes: dict[AgentId, Sme] = {}

    async def list_smes(self) -> list[Sme]:
        """List every SME.

        Returns:
            The SMEs, sorted by agent ID.
        """
        return [self.smes[agent_id] for agent_id in sorted(self.smes)]

    async def get(self, agent_id: AgentId) -> Sme:
        """Fetch one SME.

        Args:
            agent_id: The SME's agent ID.

        Returns:
            The SME.
        """
        return self.smes[agent_id]

    async def apply(self, changes: Sequence[SmeChange]) -> None:
        """Apply a sync's changes.

        Args:
            changes: The changes to apply.
        """
        for change in changes:
            self.smes[change.agent_id] = merge_change(self.smes.get(change.agent_id), change)

    async def set_status(self, agent_id: AgentId, status: SmeStatus) -> Sme:
        """Move a live SME to another status.

        Args:
            agent_id: The SME's agent ID.
            status: The status to move it to.

        Returns:
            The SME after the move.
        """
        self.smes[agent_id] = with_status(self.smes[agent_id], status)
        return self.smes[agent_id]

    async def record_wake(self, agent_id: AgentId, at: datetime, session: SessionRef | None) -> Sme:
        """Record a wake and the session to resume next.

        Args:
            agent_id: The SME's agent ID.
            at: When it woke.
            session: The session to resume next time, or None to keep the current one.

        Returns:
            The SME after the update.
        """
        self.smes[agent_id] = with_wake(self.smes[agent_id], at, session)
        return self.smes[agent_id]


class InMemoryKillSwitch:
    """A global kill switch held in memory.

    Attributes:
        state: The switch's state while it is engaged, or None.
        reads: How many times the switch was read.
    """

    def __init__(self) -> None:
        """Start released."""
        self.state: KillSwitchState | None = None
        self.reads = 0

    async def kill_switch(self) -> KillSwitchState | None:
        """Read the switch.

        Returns:
            The state if it is engaged, or None.
        """
        self.reads += 1
        return self.state

    async def engage_kill_switch(self, reason: str, at: datetime) -> KillSwitchState:
        """Engage the switch unless it is already engaged.

        Args:
            reason: Why.
            at: When.

        Returns:
            The state after the call.
        """
        if self.state is None:
            self.state = KillSwitchState(engaged_at=at, reason=reason)
        return self.state

    async def release_kill_switch(self) -> KillSwitchState | None:
        """Release the switch.

        Returns:
            The state it was released from, or None.
        """
        released, self.state = self.state, None
        return released


class InMemoryWorktreeBackend:
    """A `WorktreeBackend` that tracks worktrees and branches in memory.

    Attributes:
        main: The main checkout, always listed first.
        worktrees: Each worktree's path, mapped to its branch.
        branches: The local branches, mapped to the base each was cut from.
        stale: Worktrees whose directories are gone, forgotten by the next prune.
    """

    def __init__(self, main: Path) -> None:
        """Start with only the main checkout.

        Args:
            main: The main checkout's path.
        """
        self.main = main
        self.worktrees: dict[Path, str] = {}
        self.branches: dict[str, str | None] = {}
        self.stale: set[Path] = set()

    async def create_worktree(self, path: Path, branch: str, *, base: str | None = None) -> Path:
        """Record a worktree on a branch, continuing the branch if it already exists.

        Stale worktrees are forgotten first, as git prunes them. An existing branch
        keeps the base it was cut from.

        Args:
            path: Where the worktree goes.
            branch: The branch.
            base: The branch a new branch is cut from.

        Returns:
            The worktree's path.

        Raises:
            ValueError: If the path is in use or a worktree has the branch checked out.
        """
        await self.prune_worktrees()
        if path in self.worktrees or branch in self.worktrees.values():
            msg = f"{path} or {branch} already exists"
            raise ValueError(msg)
        self.worktrees[path] = branch
        self.branches.setdefault(branch, base)
        return path

    async def remove_worktree(self, path: Path) -> None:
        """Forget a worktree, keeping its branch.

        Args:
            path: The worktree.

        Raises:
            KeyError: If there is no such worktree.
        """
        del self.worktrees[path]

    async def list_worktrees(self) -> Sequence[WorktreeEntry]:
        """List the main checkout and every worktree.

        Returns:
            The worktrees.
        """
        listed = [WorktreeEntry(self.main, "main")]
        listed += [WorktreeEntry(path, branch) for path, branch in self.worktrees.items()]
        return listed

    async def delete_branch(self, branch: str) -> None:
        """Delete a branch that no worktree has checked out.

        Args:
            branch: The branch.

        Raises:
            ValueError: If a worktree has it checked out.
            KeyError: If there is no such branch.
        """
        if branch in self.worktrees.values():
            msg = f"{branch} is checked out"
            raise ValueError(msg)
        del self.branches[branch]

    async def prune_worktrees(self) -> None:
        """Forget the worktrees marked stale."""
        for path in self.stale:
            self.worktrees.pop(path, None)
        self.stale.clear()


class ScriptedVerifier:
    """A verifier that reports scripted outcomes instead of running commands."""

    def __init__(self, statuses: Mapping[str, CheckStatus] | None = None) -> None:
        """Create a verifier.

        Args:
            statuses: The outcome to report per check name. Unlisted checks pass.
        """
        self.statuses = dict(statuses or {})
        self.calls: list[tuple[tuple[VerificationCheck, ...], Path, str]] = []

    async def verify(
        self, checks: Sequence[VerificationCheck], worktree: Path, sha: str
    ) -> VerificationRecord:
        """Record the call and report each check's scripted outcome.

        Args:
            checks: The checks to run.
            worktree: The worktree they would run in.
            sha: The commit checked out there.

        Returns:
            One piece of evidence per check, with exit code 0 for a pass and 1 for a
            failure.
        """
        self.calls.append((tuple(checks), worktree, sha))
        evidence: list[CheckEvidence] = []
        for check in checks:
            status = self.statuses.get(check.name, CheckStatus.PASSED)
            exit_codes = {CheckStatus.PASSED: 0, CheckStatus.FAILED: 1}
            evidence.append(
                CheckEvidence(
                    name=check.name,
                    command=check.command,
                    cwd=check.cwd,
                    status=status,
                    exit_code=exit_codes.get(status),
                    duration_seconds=0.0,
                    output=f"{check.name} {status.value}",
                )
            )
        return VerificationRecord(sha=sha, evidence=tuple(evidence))


class InMemoryTrafficStore:
    """A traffic store held in a dictionary."""

    def __init__(self) -> None:
        """Create an empty store."""
        self.states: dict[AgentId, TrafficState] = {}

    async def load(self, agent_id: AgentId) -> TrafficState:
        """Read an agent's state.

        Args:
            agent_id: The agent.

        Returns:
            The stored state, or a fresh one.
        """
        return self.states.get(agent_id, TrafficState())

    async def save(self, agent_id: AgentId, state: TrafficState) -> None:
        """Store an agent's state.

        Args:
            agent_id: The agent.
            state: The state.
        """
        self.states[agent_id] = state


class InMemoryMergeLedger:
    """A merge ledger held in memory.

    Attributes:
        waits: The deferrals, oldest first.
        stopped: Each stop on merging, by repository in lower case.
        locked: The repositories whose merge lock is held, in lower case.
        held_during: For each `halted` call, whether that repository's lock was held.
    """

    def __init__(self) -> None:
        """Create an empty ledger."""
        self.waits: list[MergeWait] = []
        self.stopped: dict[str, MergeHalt] = {}
        self.locked: set[str] = set()
        self.held_during: list[bool] = []
        self._locks: dict[str, asyncio.Lock] = {}

    async def defer(self, wait: MergeWait) -> None:
        """Record a deferral, replacing any earlier one for the same pull request and SME.

        Args:
            wait: The deferral.
        """
        self.waits = [
            held
            for held in self.waits
            if (held.agent_id, held.repo.lower(), held.number)
            != (wait.agent_id, wait.repo.lower(), wait.number)
        ]
        self.waits.append(wait)

    async def waiting_on(self, repo: str, merged: int) -> Sequence[MergeWait]:
        """Read every wait on a pull request, without dropping any.

        Args:
            repo: The repository as `owner/name`.
            merged: The pull request that merged or closed.

        Returns:
            The waits, oldest first.
        """
        waiting = [
            wait
            for wait in self.waits
            if wait.repo.lower() == repo.lower() and merged in wait.waiting_for
        ]
        return sorted(waiting, key=lambda wait: wait.deferred_at)

    async def forget(self, waits: Sequence[MergeWait]) -> None:
        """Drop waits whose wakes were delivered. A wait deferred again since is kept.

        Args:
            waits: The waits, as `waiting_on` returned them.
        """
        self.waits = [wait for wait in self.waits if wait not in waits]

    async def halt(self, repo: str, halt: MergeHalt) -> None:
        """Stop merging in a repository.

        Args:
            repo: The repository as `owner/name`.
            halt: Why and after which merge.
        """
        self.stopped[repo.lower()] = halt

    async def halted(self, repo: str) -> MergeHalt | None:
        """Tell whether merging in a repository has stopped.

        Args:
            repo: The repository as `owner/name`.

        Returns:
            The stop, or None.
        """
        self.held_during.append(repo.lower() in self.locked)
        return self.stopped.get(repo.lower())

    async def clear(self, repo: str) -> bool:
        """Let SMEs merge in a repository again.

        Args:
            repo: The repository as `owner/name`.

        Returns:
            Whether merging there had stopped.
        """
        return self.stopped.pop(repo.lower(), None) is not None

    @contextlib.asynccontextmanager
    async def lock(self, repo: str) -> AsyncGenerator[None]:
        """Hold a repository's merge lock, recording that it is held.

        Args:
            repo: The repository as `owner/name`.

        Yields:
            Nothing, while the lock is held.
        """
        key = repo.lower()
        async with self._locks.setdefault(key, asyncio.Lock()):
            self.locked.add(key)
            try:
                yield
            finally:
                self.locked.discard(key)


class InMemorySummonsLedger:
    """A summons ledger held in a dictionary.

    Attributes:
        entries: When each SME was first summoned to each issue.
    """

    def __init__(self) -> None:
        """Create an empty ledger."""
        self.entries: dict[tuple[AgentId, IssueKey], datetime] = {}

    async def record(self, agent_id: AgentId, issue: IssueKey, at: datetime) -> None:
        """Remember a summons, keeping the earliest time.

        Args:
            agent_id: The SME.
            issue: The issue.
            at: When the summons happened.
        """
        key = (agent_id, issue)
        self.entries[key] = min(at, self.entries.get(key, at))

    async def summoned(self, agent_id: AgentId) -> frozenset[IssueKey]:
        """Read every issue an SME was summoned to.

        Args:
            agent_id: The SME.

        Returns:
            The issues' keys.
        """
        return frozenset(issue for sme, issue in self.entries if sme == agent_id)


type ScriptedReply = SubagentReply | Exception


class ScriptedSubagentSession:
    """A subagent session that answers from a script, optionally one wait at a time.

    Attributes:
        name: The subagent's name.
        messages: Every message it was sent, the prompt first.
        replies: The replies still to give, in order. An exception is raised instead.
        stopped: Whether it was stopped.
        waits: How many waits have returned or raised.
    """

    def __init__(self, name: str, replies: Sequence[ScriptedReply], *, hold: bool) -> None:
        """Create a session.

        Args:
            name: The subagent's name.
            replies: The replies to give, in order. Once they run out, it answers
                `done: <last message>`.
            hold: Whether each wait blocks until `proceed` lets it through.
        """
        self.name = name
        self.messages: list[str] = []
        self.replies = list(replies)
        self.stopped = False
        self.waits = 0
        self._hold = hold
        self._turn = asyncio.Event()
        if not hold:
            self._turn.set()

    def proceed(self) -> None:
        """Let the next held wait return."""
        self._turn.set()

    async def send(self, message: str) -> None:
        """Record a message.

        Args:
            message: The message text.
        """
        self.messages.append(message)

    async def wait(self) -> SubagentReply:
        """Answer with the next scripted reply, once allowed to.

        Returns:
            The reply.

        Raises:
            Exception: A scripted exception in place of a reply.
        """
        await self._turn.wait()
        if self._hold:
            self._turn.clear()
        self.waits += 1
        reply = self.replies.pop(0) if self.replies else SubagentReply(f"done: {self.messages[-1]}")
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def stop(self) -> None:
        """Record the stop."""
        self.stopped = True


class ScriptedSubagentLauncher:
    """A launcher whose subagents answer from scripts, tracking how many run at once.

    Attributes:
        sessions: Each launched subagent's session, by name.
        launched: Each launch's spec and worktree, in order.
        peak: The most subagents that were running at once.
    """

    def __init__(
        self,
        replies: Mapping[str, Sequence[ScriptedReply]] | None = None,
        *,
        hold: bool = False,
        failures: Mapping[str, Exception] | None = None,
    ) -> None:
        """Create a launcher.

        Args:
            replies: The replies each subagent gives, by name.
            hold: Whether each subagent's waits block until its session proceeds.
            failures: The exception launching a subagent raises, by name.
        """
        self.replies = dict(replies or {})
        self.hold = hold
        self.failures = dict(failures or {})
        self.sessions: dict[str, ScriptedSubagentSession] = {}
        self.launched: list[tuple[SubagentSpec, Worktree]] = []
        self.peak = 0

    @property
    def running(self) -> int:
        """How many launched subagents have not been stopped."""
        return sum(not session.stopped for session in self.sessions.values())

    async def launch(self, spec: SubagentSpec, worktree: Worktree) -> ScriptedSubagentSession:
        """Start a scripted subagent and send it its prompt.

        Args:
            spec: Its task.
            worktree: Its worktree.

        Returns:
            Its session.

        Raises:
            Exception: The scripted launch failure for its name.
        """
        if spec.name in self.failures:
            raise self.failures[spec.name]
        session = ScriptedSubagentSession(
            spec.name, self.replies.get(spec.name, ()), hold=self.hold
        )
        await session.send(spec.prompt)
        self.sessions[spec.name] = session
        self.launched.append((spec, worktree))
        self.peak = max(self.peak, self.running)
        return session


class StaticSnapshots:
    """Worktree snapshots over a dictionary of worktree commits.

    Attributes:
        shas: Each worktree's commit. Unlisted worktrees are at `BASE_SHA`.
        messages: Each snapshot's worktree and commit message, in order.
    """

    def __init__(self) -> None:
        """Start with every worktree at `BASE_SHA`."""
        self.shas: dict[Path, str] = {}
        self.messages: list[tuple[Path, str]] = []

    async def snapshot(self, worktree: Path, message: str) -> str:
        """Record a snapshot and report the worktree's commit.

        Args:
            worktree: The worktree.
            message: The commit message.

        Returns:
            Its commit.
        """
        self.messages.append((worktree, message))
        return self.shas.get(worktree, BASE_SHA)


class InMemoryRepairLedger:
    """Repair attempts counted in a dictionary."""

    def __init__(self) -> None:
        """Create an empty ledger."""
        self.counts: dict[tuple[AgentId, str, int, RepairKind], int] = {}

    async def record(self, agent_id: AgentId, repair: Repair) -> int:
        """Count one more attempt at a repair.

        Args:
            agent_id: The SME.
            repair: The repair.

        Returns:
            The attempts at this kind of repair on the pull request, this one included.
        """
        key = (agent_id, repair.repo.casefold(), repair.number, repair.kind)
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def clear(
        self, agent_id: AgentId, repo: str, number: int, kinds: Iterable[RepairKind]
    ) -> None:
        """Forget the attempts at some kinds of repair on a pull request.

        Args:
            agent_id: The SME.
            repo: The repository, as `owner/name`.
            number: The pull request number.
            kinds: The repair kinds to forget.
        """
        for kind in kinds:
            self.counts.pop((agent_id, repo.casefold(), number, kind), None)

    async def attempts(self, agent_id: AgentId) -> Mapping[tuple[str, int], int]:
        """Read the attempts an SME has made on each pull request.

        Args:
            agent_id: The SME.

        Returns:
            The highest count among the repair kinds on each pull request.
        """
        result: dict[tuple[str, int], int] = {}
        for (agent, repo, number, _), count in self.counts.items():
            if agent == agent_id:
                result[repo, number] = max(result.get((repo, number), 0), count)
        return result


class InMemoryConstraintStore:
    """Cross-area constraints in a list, numbered from 1.

    Attributes:
        clock: Stamps each add and lift.
    """

    def __init__(self, clock: ManualClock | None = None) -> None:
        """Start empty.

        Args:
            clock: Stamps each add and lift; a fresh `ManualClock` when None.
        """
        self.clock = clock or ManualClock()
        self._constraints: list[Constraint] = []

    async def add(self, rule: Rule, reason: str, principal: Principal) -> Constraint:
        """Record a new constraint.

        Args:
            rule: What it constrains.
            reason: Why it holds.
            principal: Who records it.

        Returns:
            The recorded constraint.
        """
        constraint = Constraint(
            str(len(self._constraints) + 1), rule, reason, principal, self.clock()
        )
        self._constraints.append(constraint)
        return constraint

    async def lift(self, constraint_id: str, principal: Principal) -> Constraint:
        """Lift a standing constraint.

        Args:
            constraint_id: The constraint.
            principal: Who lifts it.

        Returns:
            The lifted constraint, or it as it was if it was already lifted.

        Raises:
            KeyError: If there is no such constraint.
        """
        for index, constraint in enumerate(self._constraints):
            if constraint.id != constraint_id:
                continue
            if constraint.lifted_at is not None:
                return constraint
            authorize_lift(constraint, principal)
            lifted = replace(constraint, lifted_by=principal, lifted_at=self.clock())
            self._constraints[index] = lifted
            return lifted
        raise KeyError(constraint_id)

    async def constraints(self) -> list[Constraint]:
        """Read every recorded constraint.

        Returns:
            The constraints, oldest first.
        """
        return list(self._constraints)


class InMemoryFootprintStore:
    """A footprint store held in memory.

    Attributes:
        paths: Each footprint path, by scope id and repository in lower case.
    """

    def __init__(self) -> None:
        """Create an empty store."""
        self.paths: dict[tuple[str, str], set[str]] = {}

    async def record(self, scope_id: str, repo: str, paths: Iterable[str]) -> None:
        """Add paths to a scope's footprint in one repository, keeping what it held.

        Args:
            scope_id: The project scope the paths were changed for.
            repo: The repository as `owner/name`, matched case-insensitively.
            paths: Repository-relative paths, normalized before they are kept.
        """
        held = self.paths.setdefault((scope_id, repo.casefold()), set())
        held.update(normalize_path(path) for path in paths)

    async def footprints(self, repo: str) -> Mapping[str, frozenset[str]]:
        """Read every scope's footprint in one repository.

        Args:
            repo: The repository as `owner/name`, matched case-insensitively.

        Returns:
            Each scope id with a footprint there, mapped to its normalized paths.
        """
        target = repo.casefold()
        return {
            scope_id: frozenset(paths)
            for (scope_id, key), paths in self.paths.items()
            if key == target and paths
        }


class InMemoryWatchStore:
    """A watch store held in memory.

    Attributes:
        held: Every SME's watches, oldest first.
    """

    def __init__(self) -> None:
        """Create an empty store."""
        self.held: list[Watch] = []
        self._ids = itertools.count(1)

    async def add(self, agent_id: AgentId, draft: WatchDraft, at: datetime) -> Watch:
        """Add a watch for an SME, or return the same watch it already keeps.

        Args:
            agent_id: The SME that keeps the watch.
            draft: The watch, already normalized.
            at: When it is added.

        Returns:
            The stored watch.
        """
        repo = draft.repo.casefold() if draft.repo else None
        for watch in self.held:
            same_repo = (watch.repo.casefold() if watch.repo else None) == repo
            if (
                watch.agent_id == agent_id
                and watch.kind is draft.kind
                and watch.pattern == draft.pattern
                and same_repo
            ):
                return watch
        watch = Watch(
            watch_id=f"w{next(self._ids)}",
            agent_id=agent_id,
            kind=draft.kind,
            pattern=draft.pattern,
            repo=draft.repo,
            reason=draft.reason,
            created_at=at,
        )
        self.held.append(watch)
        return watch

    async def remove(self, agent_id: AgentId, watch_id: str) -> bool:
        """Remove one of an SME's watches.

        Args:
            agent_id: The SME that keeps the watch.
            watch_id: The watch's identifier.

        Returns:
            True if the SME kept such a watch and it is gone.
        """
        kept = [w for w in self.held if not (w.agent_id == agent_id and w.watch_id == watch_id)]
        removed = len(kept) < len(self.held)
        self.held = kept
        return removed

    async def watches(self, agent_id: AgentId | None = None) -> Sequence[Watch]:
        """List watches, oldest first.

        Args:
            agent_id: Only this SME's watches, or None for every SME's.

        Returns:
            The watches.
        """
        return [w for w in self.held if agent_id is None or w.agent_id == agent_id]
