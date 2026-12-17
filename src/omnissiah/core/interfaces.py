"""Protocols for the services that core depends on, implemented per deployment mode."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime, timedelta
    from pathlib import Path

    from omnissiah.core.escalation import DecisionAnswer, Escalation, EscalationReceipt
    from omnissiah.core.manifest import Autonomy, TrackerScope, VerificationCheck
    from omnissiah.core.models import (
        Actor,
        AgentActivity,
        AgentId,
        AgentSessionRef,
        AuditEvent,
        AuthMode,
        BudgetRefusal,
        CheckRun,
        Comment,
        Directive,
        Document,
        EventPage,
        FileUpload,
        Issue,
        IssueDraft,
        IssueKey,
        IssuePriority,
        IssueSummary,
        Lease,
        MergeMethod,
        PlanStep,
        ProjectDraft,
        ProjectMilestone,
        ProjectStatus,
        PullRequest,
        PullRequestDraft,
        RelationKind,
        Reservation,
        Review,
        RuntimeStatus,
        Scope,
        Secret,
        SessionKey,
        SessionLink,
        SessionListSubkeysKey,
        SessionRef,
        SessionStoreEntry,
        SessionStoreListEntry,
        StatusCategory,
        TrackerCapability,
        TurnResult,
        Wake,
    )
    from omnissiah.core.registry import (
        KillSwitchState,
        Sme,
        SmeChange,
        SmeStatus,
        TrackerInitiative,
        TrackerProject,
    )
    from omnissiah.core.verification import VerificationRecord


class EventSource(Protocol):
    """A cursor-paged source of events that can wake agents.

    Local mode polls trackers and forges; cloud mode drains what webhook ingress
    normalized. Either way an event arrives already routed to one agent.
    """

    async def poll(self, cursor: str | None) -> EventPage:
        """Read the events after a cursor.

        Delivery is at least once. Each `event_id` is an idempotency key from
        `omnissiah.core.events.event_key`, so a change seen by both a poll and a webhook
        carries one key. Callers deduplicate on `(agent_id, event_id)`, which `coalesce`
        does, and persist the returned cursor only after the events are enqueued.

        Args:
            cursor: The cursor from the previous page, or None to start from the
                beginning of what the source retains.

        Returns:
            The next page of events and the cursor after it.
        """
        ...


class Tracker(Protocol):
    """An issue tracker that agents read from and report into, such as Linear or Standupless.

    Linear has native agent sessions and delegation, and acts as an app actor. A tracker
    without them advertises fewer capabilities, and its adapter emulates sessions with
    comments.
    """

    @property
    def capabilities(self) -> frozenset[TrackerCapability]:
        """The optional features this tracker supports natively."""
        ...

    async def whoami(self) -> Actor:
        """Return the actor Omnissiah acts as on this tracker.

        Returns:
            The app or user actor, so that its own events can be dropped.
        """
        ...

    async def get_issue(self, key: IssueKey) -> Issue:
        """Fetch a single issue.

        Args:
            key: The key of the issue to fetch.

        Returns:
            The issue.

        Raises:
            KeyError: If the tracker has no such issue.
        """
        ...

    async def list_scope(self, scope: Scope) -> Sequence[Issue]:
        """List the open issues inside an agent's scope.

        Args:
            scope: The scope to list.

        Returns:
            Every issue the scope contains that is not completed or cancelled.
        """
        ...

    async def list_comments(self, key: IssueKey) -> Sequence[Comment]:
        """List an issue's comments.

        Args:
            key: The issue whose comments to list.

        Returns:
            The comments, oldest first.

        Raises:
            KeyError: If the tracker has no such issue.
        """
        ...

    async def comment(self, key: IssueKey, body: str, *, parent_id: str | None = None) -> Comment:
        """Post a comment on an issue.

        Args:
            key: The key of the issue to comment on.
            body: The text of the comment, as Markdown.
            parent_id: The comment to reply to, or None for a top-level comment.

        Returns:
            The posted comment.

        Raises:
            KeyError: If the tracker has no such issue.
        """
        ...

    async def update_comment(self, key: IssueKey, comment_id: str, body: str) -> Comment:
        """Rewrite the body of a comment Omnissiah posted, in place.

        Args:
            key: The issue the comment is on.
            comment_id: The comment to rewrite.
            body: The comment's new text, as Markdown.

        Returns:
            The comment after the edit.

        Raises:
            KeyError: If the tracker has no such issue or comment.
        """
        ...

    async def set_status(self, key: IssueKey, category: StatusCategory) -> Issue:
        """Move an issue to its team's default status in a category.

        Args:
            key: The issue to move.
            category: The workflow stage to move it to.

        Returns:
            The issue after the move.

        Raises:
            KeyError: If the tracker has no such issue.
        """
        ...

    async def move_to_project(
        self, key: IssueKey, project_id: str, *, milestone_id: str | None = None
    ) -> Issue:
        """Move an issue into a project, keeping its team, status and labels.

        Args:
            key: The issue to move.
            project_id: The project to move it into.
            milestone_id: The project milestone to put it in, or None for none.

        Returns:
            The issue after the move.

        Raises:
            KeyError: If the tracker has no such issue.
        """
        ...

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
            body: The new description, as Markdown, or None to keep it.
            priority: The new priority, or None to keep it.
            labels: The label names to replace the issue's labels with, or None to keep
                them. A label the team lacks is created.
            estimate: The new estimate, such as "M" or "3", or None to keep it.

        Returns:
            The issue after the edit.

        Raises:
            KeyError: If the tracker has no such issue.
            ValueError: If the estimate is not one the tracker can store.
        """
        ...

    async def search_issues(self, team_key: str, query: str) -> Sequence[IssueSummary]:
        """Search a team's issues by text, such as to find one a new issue would duplicate.

        Args:
            team_key: The key prefix of the team to search, such as "OMNI".
            query: The words to search for.

        Returns:
            The matching issues, best match first, or none for a query too short to search.

        Raises:
            KeyError: If the tracker has no such team.
        """
        ...

    async def archive_issue(self, key: IssueKey) -> None:
        """Archive an issue, hiding it from lists while keeping it readable and restorable.

        Archiving an archived issue changes nothing.

        Args:
            key: The issue to archive.

        Raises:
            KeyError: If the tracker has no such issue.
        """
        ...

    async def unarchive_issue(self, key: IssueKey) -> None:
        """Restore an archived issue to its lists.

        Restoring an issue that is not archived changes nothing.

        Args:
            key: The issue to restore.

        Raises:
            KeyError: If the tracker has no such issue.
        """
        ...

    async def attach_link(self, key: IssueKey, url: str, title: str) -> None:
        """Attach a link, such as a pull request, to an issue.

        Adapters skip links the tracker already holds, so repeating a call is safe.

        Args:
            key: The issue to attach the link to.
            url: The link's target.
            title: The link's display text.

        Raises:
            KeyError: If the tracker has no such issue.
        """
        ...

    async def create_issue(self, draft: IssueDraft) -> Issue:
        """Create an issue.

        Labels the team lacks are created on the team first. A tracker or team without
        a triage queue files a triage draft into the team's default status. A draft with
        a parent is filed as that issue's sub-issue, and reads back with it as `parent`.
        The draft's estimate and milestone are set when it names them, and a draft that
        names a status starts in that status of the team's workflow, matched by
        identifier or by name in any case.

        Args:
            draft: What to create, and where.

        Returns:
            The created issue.

        Raises:
            KeyError: If the tracker has no team with the draft's team key, or no issue
                with the draft's parent key.
            ValueError: If the estimate is not one the tracker can store, or the team has
                no status the draft's status names, listing the ones it has.
        """
        ...

    async def relate_issues(self, issue: IssueKey, target: IssueKey, kind: RelationKind) -> None:
        """Relate one issue to another, such as marking that it blocks the other.

        The relation reads back from the target as its inverse: `A blocks B` reads from B
        as `B blocked_by A`. Adapters skip a relation the tracker already holds, so
        repeating a call is safe.

        Args:
            issue: The issue the relation is read from.
            target: The other issue.
            kind: How `issue` relates to `target`.

        Raises:
            KeyError: If the tracker has no such issue or target.
            ValueError: If the issue and the target are the same issue.
        """
        ...

    async def upload_attachment(self, key: IssueKey, upload: FileUpload) -> str:
        """Upload a file, such as a screenshot, and attach it to an issue.

        Args:
            key: The issue to attach the file to.
            upload: The file.

        Returns:
            The attachment's URL.

        Raises:
            KeyError: If the tracker has no such issue.
        """
        ...

    async def list_documents(self, project_id: str) -> Sequence[Document]:
        """List the documents of a project or initiative.

        Args:
            project_id: The project or initiative whose documents to list.

        Returns:
            The documents, with their content.

        Raises:
            KeyError: If the tracker has no such project or initiative.
        """
        ...

    async def save_document(
        self, scope_id: str, title: str, content: str, document_id: str | None = None
    ) -> Document:
        """Create a document on a scope, or rewrite one of its documents.

        This is how an SME keeps its scope's document as durable memory.

        Args:
            scope_id: The initiative, project or team the document belongs to. A team is
                named by its key, such as "OMNI".
            title: The document's title.
            content: The document's text, as Markdown.
            document_id: The scope's document to replace the title and content of, or
                None to create a new document on the scope.

        Returns:
            The saved document.

        Raises:
            KeyError: If the tracker has no such scope, or `document_id` names no
                document of the scope.
            ValueError: If the tracker cannot keep documents on that kind of scope.
        """
        ...

    async def list_milestones(self, project_id: str) -> Sequence[ProjectMilestone]:
        """List a project's milestones, completed ones included, with their target dates.

        Args:
            project_id: The project whose milestones to list.

        Returns:
            The milestones, in the project's order.

        Raises:
            KeyError: If the tracker has no such project.
        """
        ...

    async def scope_directive(self, scope: TrackerScope) -> Directive | None:
        """Read the standing directive of a tracker project or initiative.

        The directive is the `Agent directive` section of its long-form description; see
        `omnissiah.core.directive`. The author fields name who last edited the
        description, and are unknown when the tracker cannot say.

        Args:
            scope: The project or initiative. An ad-hoc scope has no directive.

        Returns:
            The directive, or None if the description has no non-empty such section.

        Raises:
            KeyError: If the tracker has no such project or initiative.
        """
        ...

    async def open_agent_session(self, key: IssueKey) -> AgentSessionRef:
        """Open, or reuse, the agent session on an issue.

        Args:
            key: The issue the session is for.

        Returns:
            The session, synthetic when the tracker lacks native agent sessions.

        Raises:
            KeyError: If the tracker has no such issue.
        """
        ...

    async def post_activity(self, session: AgentSessionRef, activity: AgentActivity) -> None:
        """Report progress into an agent session.

        Without native agent sessions, final activities become comments on the session's
        issue and the rest may be dropped.

        Args:
            session: The session to report into.
            activity: The progress to report.

        Raises:
            KeyError: If the tracker has no such session.
        """
        ...

    async def update_agent_session(
        self,
        session: AgentSessionRef,
        *,
        external_urls: Sequence[SessionLink] = (),
        plan: Sequence[PlanStep] | None = None,
        summary: str | None = None,
    ) -> None:
        """Show links, a plan or a summary on an agent session.

        A no-op on trackers without `TrackerCapability.AGENT_SESSIONS`; link a pull
        request to the issue with `attach_link` there instead.

        Args:
            session: The session to update.
            external_urls: Links to add to the session, such as its pull request. Links
                it already shows are kept.
            plan: The plan to show in place of the current one, or None to keep it.
            summary: The session's one-line title, or None to keep it.

        Raises:
            KeyError: If the tracker has no such session.
            ValueError: If `plan` is empty, or `summary` is blank or spans lines.
        """
        ...

    async def list_projects(self) -> Sequence[TrackerProject]:
        """List the tracker's projects, open and closed.

        Archived projects may be left out. The registry retires the SME of a project that
        is closed, archived or missing alike.

        Returns:
            The projects, in any order.
        """
        ...

    async def list_initiatives(self) -> Sequence[TrackerInitiative]:
        """List the tracker's initiatives, open and closed, with their projects.

        Archived initiatives may be left out. The registry retires the SME of an
        initiative that is closed, archived or missing alike.

        Returns:
            The initiatives, in any order.
        """
        ...

    async def create_project(self, draft: ProjectDraft) -> TrackerProject:
        """Create a project, and put it in an initiative if the draft names one.

        Args:
            draft: What to create.

        Returns:
            The created project.

        Raises:
            KeyError: If the tracker has no team with one of the draft's keys, or no such
                initiative.
        """
        ...

    async def update_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        status: ProjectStatus | None = None,
        initiative_id: str | None = None,
    ) -> TrackerProject:
        """Edit a project, changing only the fields given.

        Args:
            project_id: The project to edit.
            name: The new name, or None to keep it.
            description: The new description, as Markdown, or None to keep it.
            status: The new stage, or None to keep it.
            initiative_id: An initiative to add the project to, keeping the ones it is
                already in, or None to leave its initiatives alone.

        Returns:
            The project after the edit.

        Raises:
            KeyError: If the tracker has no such project or initiative.
        """
        ...

    async def archive_project(self, project_id: str) -> None:
        """Archive a project, hiding it from lists while keeping it readable and restorable.

        Archiving an archived project changes nothing.

        Args:
            project_id: The project to archive.

        Raises:
            KeyError: If the tracker has no such project.
        """
        ...

    async def unarchive_project(self, project_id: str) -> None:
        """Restore an archived project to its lists.

        Restoring a project that is not archived changes nothing.

        Args:
            project_id: The project to restore.

        Raises:
            KeyError: If the tracker has no such project.
        """
        ...

    async def create_initiative(
        self, name: str, *, description: str = "", lead_team_key: str | None = None
    ) -> TrackerInitiative:
        """Create an initiative with no projects.

        Args:
            name: The initiative's name.
            description: The initiative's description, as Markdown.
            lead_team_key: The team that leads it, or None for a workspace initiative.

        Returns:
            The created initiative.

        Raises:
            ValueError: If the name is blank.
            KeyError: If the tracker has no such team.
        """
        ...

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
            KeyError: If the tracker has no such initiative or team.
        """
        ...


class Forge(Protocol):
    """A code forge that hosts one repository's pull requests and checks.

    Adapters act only on pull requests whose `is_fork` is False, and never run pull
    request code while holding a write credential.
    """

    async def get_pull_request(self, number: int) -> PullRequest:
        """Fetch a single pull request.

        Args:
            number: The pull request number.

        Returns:
            The pull request.

        Raises:
            KeyError: If the forge has no such pull request.
        """
        ...

    async def open_pull_request(self, draft: PullRequestDraft) -> PullRequest:
        """Open a pull request.

        Args:
            draft: What to open.

        Returns:
            The opened pull request.
        """
        ...

    async def comment_on_pull_request(self, number: int, body: str) -> None:
        """Post a comment on a pull request.

        Args:
            number: The pull request number.
            body: The text of the comment, as Markdown.

        Raises:
            KeyError: If the forge has no such pull request.
        """
        ...

    async def list_reviews(self, number: int) -> Sequence[Review]:
        """List a pull request's reviews.

        Args:
            number: The pull request number.

        Returns:
            The reviews, oldest first.

        Raises:
            KeyError: If the forge has no such pull request.
        """
        ...

    async def list_checks(self, sha: str) -> Sequence[CheckRun]:
        """List the check runs on a commit.

        Args:
            sha: The commit to list checks for.

        Returns:
            The latest run of each check. Combine them with `combine_checks`.
        """
        ...

    async def request_review(self, number: int, reviewers: Sequence[str]) -> None:
        """Ask people to review a pull request, such as owners whose sign-off it needs.

        Args:
            number: The pull request number.
            reviewers: The logins to request.

        Raises:
            KeyError: If the forge has no such pull request.
        """
        ...

    async def merge(self, number: int, *, method: MergeMethod, expected_head_sha: str) -> None:
        """Merge a pull request, but only at the commit that was reviewed.

        The forge's branch protection still decides whether the merge is allowed.

        Args:
            number: The pull request number.
            method: How to merge.
            expected_head_sha: The head commit the merge must match.

        Raises:
            KeyError: If the forge has no such pull request.
            PermissionError: If the pull request comes from a fork.
            ValueError: If the pull request is not open, or its head is no longer
                `expected_head_sha`.
        """
        ...

    async def close_pull_request(self, number: int) -> PullRequest:
        """Close an open pull request without merging it.

        Args:
            number: The pull request number.

        Returns:
            The pull request afterwards.

        Raises:
            KeyError: If the forge has no such pull request.
            PermissionError: If the pull request comes from a fork.
            ValueError: If the pull request is not open.
        """
        ...


class SessionStore(Protocol):
    """Durable storage for Agent SDK session transcripts.

    This mirrors the SDK's own `SessionStore` protocol method for method, so an
    implementation can be passed straight to the SDK. Unlike the SDK, which treats
    everything but `append` and `load` as optional, every method here is required:
    `list_subkeys` restores subagent transcripts on resume, and a write-once backend
    implements `delete` as a no-op.

    Only the lease holder for an agent writes to its sessions.
    """

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        """Store a batch of transcript entries after any already stored for the key.

        Entries with a `uuid` that the key already holds are skipped, so a retried batch
        is harmless; `unseen_entries` implements this. Entries without one are always
        stored. An empty batch is a no-op.

        Args:
            key: The transcript to append to.
            entries: The entries, in order.
        """
        ...

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        """Load a whole transcript.

        Args:
            key: The transcript to load.

        Returns:
            The stored entries in append order, deep-equal to what was appended, or None
            if nothing was ever stored for the key.
        """
        ...

    async def list_sessions(self, project_key: str) -> list[SessionStoreListEntry]:
        """List the main sessions under a project key.

        Args:
            project_key: The project key to list.

        Returns:
            Each session's ID and last write time in Unix epoch milliseconds, in any
            order, excluding subagent transcripts.
        """
        ...

    async def delete(self, key: SessionKey) -> None:
        """Delete a transcript.

        Deleting a main transcript also deletes its subagent transcripts. Deleting a key
        with a `subpath` deletes only that one.

        Args:
            key: The transcript to delete.
        """
        ...

    async def list_subkeys(self, key: SessionListSubkeysKey) -> list[str]:
        """List the subagent transcripts under a session.

        Args:
            key: The main session.

        Returns:
            The `subpath` of each subagent transcript, excluding the main transcript.
        """
        ...


class FencedSessionStore(SessionStore, Protocol):
    """A `SessionStore` that refuses writes from a lease holder that has been superseded.

    Each project key has a fence: the largest fencing token (`lease_fence`) the store has
    seen for it. A fenced write carries its writer's token. The store refuses it with
    `LeaseLostError` when the fence is already larger, and raises the fence when the token
    is larger. A holder whose lease was reclaimed therefore cannot write once its successor
    has raised the fence, which `TurnFence` does before a turn starts. The unfenced
    `append` and `delete` stay available for callers that hold no lease.
    """

    async def fence(self, project_key: str, token: int) -> None:
        """Raise a project key's fence to a token.

        Raising it to its current value is a no-op.

        Args:
            project_key: The project key the token guards.
            token: The writer's fencing token.

        Raises:
            LeaseLostError: If the fence is already larger than the token.
        """
        ...

    async def append_fenced(
        self, key: SessionKey, entries: list[SessionStoreEntry], token: int
    ) -> None:
        """Append like `append`, but only while the token is not superseded.

        Args:
            key: The transcript to append to.
            entries: The entries, in order.
            token: The writer's fencing token.

        Raises:
            LeaseLostError: If the key's project fence is larger than the token. Nothing
                was stored.
        """
        ...

    async def delete_fenced(self, key: SessionKey, token: int) -> None:
        """Delete like `delete`, but only while the token is not superseded.

        Args:
            key: The transcript to delete.
            token: The writer's fencing token.

        Raises:
            LeaseLostError: If the key's project fence is larger than the token. Nothing
                was deleted.
        """
        ...


class LockQueue(Protocol):
    """A queue of pending wakes with one exclusive lease per agent.

    Each agent has at most one pending wake. A wake enqueued while one is pending is
    merged into it with `merge_wakes`. An agent with a live lease is never claimed again
    until the lease ends or expires, which keeps at most one instance of each agent
    running and makes the holder its session's only writer.
    """

    async def enqueue(self, wake: Wake, *, not_before: datetime | None = None) -> None:
        """Add a wake, merging it into the agent's pending wake if there is one.

        Args:
            wake: The wake to add.
            not_before: The earliest time the wake may be claimed, or None for now. When
                merging, `merged_not_before` chooses the merged wake's time.
        """
        ...

    async def claim(self, holder: str, ttl: timedelta) -> Lease | None:
        """Lease the oldest claimable wake whose agent is not already leased.

        A timed re-wake not yet due is never leased: it stays pending until its due
        time, as `split_due` decides.

        Args:
            holder: Who is claiming, such as a worker or task identifier.
            ttl: How long the lease lasts unless it is renewed.

        Returns:
            The lease, or None if nothing is claimable.
        """
        ...

    async def renew(self, lease: Lease, ttl: timedelta) -> Lease:
        """Extend a live lease.

        Args:
            lease: The lease to extend.
            ttl: How long the lease lasts from now.

        Returns:
            The extended lease.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
        """
        ...

    async def complete(self, lease: Lease) -> None:
        """End a lease whose wake was handled.

        Any wake enqueued during the lease stays pending.

        Args:
            lease: The lease to end.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
        """
        ...

    async def release(self, lease: Lease, *, retry_at: datetime | None = None) -> None:
        """End a lease without handling its wake, which goes back on the queue.

        This is how a worker parks on a usage limit: it releases with `retry_at` set to
        the time `RateLimit.park_until` returned.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the wake may be claimed again, or None for now.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
        """
        ...

    async def defer(self, lease: Lease, *, retry_at: datetime) -> None:
        """End a failed lease, backing off only its own events.

        This is how a worker retries a failed turn: unlike `release`, the backoff holds
        back the lease's events alone, so events enqueued for the agent before or after
        stay claimable on their own time and a new request is not kept waiting behind a
        failing one. A backend that cannot park events one by one may park the agent's
        whole pending wake instead, as `release` does.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the lease's events may be claimed again.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
        """
        ...


class CredentialProvider(Protocol):
    """Resolves the runtime's credential, from a keychain, the environment or elsewhere."""

    @property
    def auth_mode(self) -> AuthMode:
        """How the credential authenticates the Agent SDK."""
        ...

    async def resolve(self) -> Secret | None:
        """Resolve the current credential.

        The runtime calls this before every turn, so a rotated credential is picked up
        without a restart.

        Returns:
            The OAuth token or API key, or None for Bedrock, which uses the AWS
            credential chain.
        """
        ...


@runtime_checkable
class RenewableCredential(Protocol):
    """A credential provider that holds what it resolved until told the value went stale.

    A client that sees its credential refused, such as an HTTP 401, calls `invalidate` and
    resolves again, so a rotated credential is read once more instead of on every request.
    """

    def invalidate(self) -> None:
        """Forget the held credential, so the next resolve reads it afresh."""
        ...


class Runtime(Protocol):
    """The runtime that executes agent turns on the Agent SDK.

    An implementation takes a `RuntimeConfig` and a `CredentialProvider`, and passes
    `RuntimeConfig.sdk_env` to the SDK on every query, including resumes and forks, so
    that the auth and the autocompact window are always set explicitly.
    """

    async def preflight(self) -> RuntimeStatus:
        """Check auth and read the settings the SDK actually applies.

        Run this before taking work, and refuse work if the reported autocompact
        threshold is not the one configured.

        Returns:
            The runtime's auth mode, autocompact threshold and usage-limit state.
        """
        ...

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Run one agent turn in response to a wake.

        Usage limits and auth failures are reported in the result, not raised: a
        `RATE_LIMITED` result carries the `RateLimit` to park on, and an `AUTH_FAILED`
        result is fatal and needs a human.

        Args:
            wake: The wake that triggered the turn.
            session: The session to resume, or None to start a new one.

        Returns:
            The outcome of the turn.
        """
        ...


class Budget(Protocol):
    """The daily spending budgets that agent turns reserve against before they run.

    There is one global daily ceiling, and each manifest scope may have its own daily
    budget beneath it.
    """

    async def reserve(
        self, agent_id: AgentId, micro_usd: int, scope_ids: Sequence[str] = ()
    ) -> Reservation | BudgetRefusal:
        """Try to hold an amount against the global ceiling and each scope's budget.

        The amount must fit the global ceiling and the budget of every scope given that
        has one; otherwise nothing is held.

        Args:
            agent_id: The agent the turn is for.
            micro_usd: The amount to hold, in millionths of a US dollar.
            scope_ids: The manifest scopes the agent serves, or empty for an agent, such
                as the ad-hoc SME, that charges the global ceiling only.

        Returns:
            The reservation, or a refusal naming the cap the amount would exceed.

        Raises:
            ValueError: If the amount is negative.
        """
        ...

    async def settle(self, reservation: Reservation, spent_micro_usd: int) -> None:
        """Replace a reservation with the amount actually spent.

        Settling the same reservation twice has no further effect.

        Args:
            reservation: The reservation to settle.
            spent_micro_usd: The amount actually spent, in millionths of a US dollar.

        Raises:
            ValueError: If the spent amount is negative.
        """
        ...

    async def remaining_micro_usd(self) -> int:
        """Return what remains of today's budget.

        Returns:
            The amount still available, in millionths of a US dollar, never below zero.
        """
        ...


class AutonomyOverrides(Protocol):
    """Runtime autonomy levels by manifest scope id, set without editing the manifest.

    An override replaces its scope's manifest level in either direction, so a scope can be
    promoted or held back without a redeploy. Clearing it returns the scope to its
    manifest level. `effective_autonomy` applies them at the start of every turn.
    """

    async def levels(self) -> Mapping[str, Autonomy]:
        """Read every override in force.

        Returns:
            The overriding level by scope id.
        """
        ...

    async def set_level(self, scope_id: str, level: Autonomy | None) -> None:
        """Override one scope's level, or clear its override.

        Args:
            scope_id: The manifest scope id.
            level: The level to enforce, or None to return to the manifest's level.
        """
        ...


class RegistryStore(Protocol):
    """Durable storage for the SME registry.

    A registry sync owns each SME's definition and its creation, retirement and revival;
    the runner owns its session pointer, last wake and live status. Each method is
    atomic, and `apply` keeps the runner's fields as stored, so the two never clobber one
    another. `merge_change`, `with_status` and `with_wake` implement the rules.
    """

    async def list_smes(self) -> list[Sme]:
        """List every SME, retired ones included.

        Returns:
            The SMEs, sorted by agent ID.
        """
        ...

    async def get(self, agent_id: AgentId) -> Sme:
        """Fetch one SME.

        Args:
            agent_id: The SME's agent ID.

        Returns:
            The SME.

        Raises:
            KeyError: If the registry has no such SME.
        """
        ...

    async def apply(self, changes: Sequence[SmeChange]) -> None:
        """Apply a sync's changes in one transaction, each merged by `merge_change`.

        Args:
            changes: The changes to apply. An empty sequence is a no-op.
        """
        ...

    async def set_status(self, agent_id: AgentId, status: SmeStatus) -> Sme:
        """Move a live SME between dormant, running and paused, as `with_status` does.

        Args:
            agent_id: The SME's agent ID.
            status: The status to move it to.

        Returns:
            The SME after the move.

        Raises:
            KeyError: If the registry has no such SME.
            ValueError: If the SME is retired, or `status` is `RETIRED`.
        """
        ...

    async def record_wake(self, agent_id: AgentId, at: datetime, session: SessionRef | None) -> Sme:
        """Record a wake and the session to resume next, as `with_wake` does.

        Args:
            agent_id: The SME's agent ID.
            at: When it woke. Must be timezone-aware.
            session: The session to resume next time, or None to keep the current one.

        Returns:
            The SME after the update.

        Raises:
            KeyError: If the registry has no such SME.
            ValueError: If `at` is naive, or `session` belongs to another agent.
        """
        ...


class KillSwitch(Protocol):
    """Durable storage for the global kill switch, read before every claim.

    Local mode keeps it in the registry's SQLite database, so `omnissiah kill-switch on`
    in one process stops a supervisor in another. Cloud mode keeps it in a parameter or
    table that every dequeue reads. Either way it survives a restart.
    """

    async def kill_switch(self) -> KillSwitchState | None:
        """Read the switch.

        Returns:
            The switch's state if it is engaged, or None if it is not.
        """
        ...

    async def engage_kill_switch(self, reason: str, at: datetime) -> KillSwitchState:
        """Engage the switch, keeping the original time and reason if already engaged.

        Args:
            reason: Why, as the operator gave it.
            at: When. Must be timezone-aware.

        Returns:
            The switch's state after the call.

        Raises:
            ValueError: If `at` is naive.
        """
        ...

    async def release_kill_switch(self) -> KillSwitchState | None:
        """Release the switch.

        Returns:
            The state it was released from, or None if it was not engaged.
        """
        ...


class StopSignal(Protocol):
    """Where a human's request to stop an agent reaches the turn it is running.

    A tracker reports the request as a `WakeReason.STOP` event. The turn runner waits on
    this while the runtime runs and cancels the turn when a stop arrives, so the agent
    stops mid-turn instead of after it.
    """

    async def stopped(self, agent_id: AgentId) -> None:
        """Wait until a stop is requested for an agent after this call begins.

        Args:
            agent_id: The agent whose turn is running.
        """
        ...


class AuditSink(Protocol):
    """Where the tool layer records every action an agent attempts, allowed or not."""

    async def record(self, event: AuditEvent) -> None:
        """Record one attempted action.

        Args:
            event: The action and its outcome. Its detail is already redacted.
        """
        ...


class Verifier(Protocol):
    """Runs a change's required checks in a worktree and reports the evidence."""

    async def verify(
        self, checks: Sequence[VerificationCheck], worktree: Path, sha: str
    ) -> VerificationRecord:
        """Run each check in turn and record what it produced.

        A check that fails, times out or cannot start is reported in its evidence, not
        raised, so one bad check never hides the others.

        Args:
            checks: The checks to run, from `plan_checks`.
            worktree: The root of the worktree to run them in.
            sha: The commit checked out in the worktree, recorded on the evidence.

        Returns:
            One piece of evidence per check, in the order given.
        """
        ...


class Notifier(Protocol):
    """A channel that escalates to the owner and reads their answers back.

    The tracker implementation, `omnissiah.core.escalation.TrackerNotifier`, comments
    decisions on their issue and files human actions in a configured queue. Other
    channels, such as Slack, implement the same two calls.
    """

    async def escalate(self, escalation: Escalation) -> EscalationReceipt:
        """Deliver an escalation to the owner.

        Args:
            escalation: A decision to ask or a human action to request.

        Returns:
            Where it was delivered, to read its answer back from.

        Raises:
            KeyError: If the channel cannot find the issue or queue it names.
        """
        ...

    async def read_answer(self, receipt: EscalationReceipt) -> DecisionAnswer | None:
        """Read the owner's answer to an escalation this notifier delivered.

        Args:
            receipt: What `escalate` returned.

        Returns:
            The answer, or None while there is none or for an escalation that is not
            answered by a reply.

        Raises:
            KeyError: If the escalation is no longer where the receipt says.
        """
        ...
