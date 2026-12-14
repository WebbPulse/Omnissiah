"""Immutable domain models passed between core and its adapters."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import NewType, NoReturn, NotRequired, Required, Self, TypedDict

AgentId = NewType("AgentId", str)
IssueKey = NewType("IssueKey", str)

MIN_AUTOCOMPACT_WINDOW_TOKENS = 100_000
DEFAULT_AUTOCOMPACT_WINDOW_TOKENS = 218_000
DEFAULT_RATE_LIMIT_BACKOFF = timedelta(minutes=5)
WARNING_PAUSE_UTILIZATION = 0.9
WARN_ONLY_WINDOWS = frozenset({"overage"})
DEFAULT_MAX_BUDGET_USD = 5.0
CAPPED_RESULT_SUBTYPES = frozenset({"error_max_budget_usd", "error_max_turns"})


class ActorKind(StrEnum):
    """What kind of principal performed an action."""

    HUMAN = "human"
    APP = "app"


@dataclass(frozen=True, slots=True)
class Actor:
    """A user or app on a tracker or forge.

    Attributes:
        actor_id: The actor's stable identifier on its platform.
        name: The actor's display name or login.
        kind: Whether the actor is a human or an app.
    """

    actor_id: str
    name: str
    kind: ActorKind = ActorKind.HUMAN


class WakeReason(StrEnum):
    """Why an event wakes an agent: the normalized event type.

    Pollers and webhook ingress map every upstream change onto one of these, so the same
    change yields the same event whichever way it was seen.
    """

    ISSUE_ENTERED_SCOPE = "issue_entered_scope"
    COMMENT = "comment"
    MENTION = "mention"
    DELEGATION = "delegation"
    PR_REVIEW = "pr_review"
    CI_FAILED = "ci_failed"
    CI_PASSED = "ci_passed"
    MERGE_CONFLICT = "merge_conflict"
    PR_MERGEABLE = "pr_mergeable"
    PR_MERGED = "pr_merged"
    PR_CLOSED = "pr_closed"
    SIGNOFF_REQUESTED = "signoff_requested"
    ADVICE_REQUESTED = "advice_requested"
    ADVICE_GIVEN = "advice_given"
    TIMED_REWAKE = "timed_rewake"
    SUBAGENT_FINISHED = "subagent_finished"
    DELEGATION_REPLIED = "delegation_replied"
    MANUAL = "manual"
    STOP = "stop"


@dataclass(frozen=True, slots=True)
class Event:
    """Something that happened and should wake an agent.

    Attributes:
        event_id: The event's idempotency key, derived with `omnissiah.core.events.event_key`
            from the upstream change alone, so a poll and a webhook that see the same change
            produce the same key. Unique per agent.
        agent_id: The agent the event is for.
        reason: Why the event wakes the agent.
        occurred_at: When the change happened upstream, as the upstream reports it, never
            when it was observed. Must be timezone-aware.
        subject: What the event is about, or an empty string.
        actor: Who caused the event, if known.
        issue: The tracker issue the event concerns, if any.
        pull_request: The forge pull request number the event concerns, if any.
        agent_session_id: The tracker agent session the event belongs to, if any.
        source: The upstream stream the change came from, such as
            `github:WebbPulse/Omnissiah` or `standupless:OMNI`, named the same by the
            poller and the webhook. Events are ordered within a source.
    """

    event_id: str
    agent_id: AgentId
    reason: WakeReason
    occurred_at: datetime
    subject: str = ""
    actor: Actor | None = None
    issue: IssueKey | None = None
    pull_request: int | None = None
    agent_session_id: str | None = None
    source: str = ""


@dataclass(frozen=True, slots=True)
class EventPage:
    """One page of events read from an event source.

    Attributes:
        events: The events on this page, oldest first.
        cursor: The cursor to pass to the next poll, or None to restart from the beginning.
        has_more: Whether another poll would return more events right away.
    """

    events: tuple[Event, ...]
    cursor: str | None
    has_more: bool = False


@dataclass(frozen=True, slots=True)
class Wake:
    """A batch of events that wakes one agent once.

    Attributes:
        agent_id: The agent to wake.
        events: The events that caused the wake.
    """

    agent_id: AgentId
    events: tuple[Event, ...]

    @property
    def reasons(self) -> frozenset[WakeReason]:
        """The distinct reasons across the wake's events."""
        return frozenset(event.reason for event in self.events)

    @property
    def earliest(self) -> datetime:
        """The time of the wake's earliest event.

        Raises:
            ValueError: If the wake has no events.
        """
        return min(event.occurred_at for event in self.events)

    @property
    def latest(self) -> datetime:
        """The time of the wake's latest event.

        Raises:
            ValueError: If the wake has no events.
        """
        return max(event.occurred_at for event in self.events)

    @property
    def sources(self) -> frozenset[str]:
        """The distinct sources across the wake's events."""
        return frozenset(event.source for event in self.events)

    def from_source(self, source: str) -> tuple[Event, ...]:
        """Select the wake's events from one source, in order.

        Args:
            source: The source to select.

        Returns:
            The events whose source is `source`, in the order the wake holds them.
        """
        return tuple(event for event in self.events if event.source == source)


@dataclass(frozen=True, slots=True)
class Lease:
    """An exclusive, expiring claim on one agent's pending wake.

    Holding a lease is what makes an agent the single writer of its session.

    Attributes:
        agent_id: The agent the lease locks.
        wake: The wake the holder must handle.
        token: The lease's fencing token: a decimal integer larger than the token of any
            earlier lease on the same agent, so that a stale holder can neither complete
            or renew a lease that has since been reclaimed nor write to its sessions.
        holder: Who holds the lease, such as a worker or task identifier.
        expires_at: When the lease lapses unless it is renewed.
        trace_context: The W3C trace headers (`traceparent`, `tracestate`) the wake was
            enqueued under, so the turn joins the trace of the event that caused it.
            Empty when the queue carries none.
    """

    agent_id: AgentId
    wake: Wake
    token: str
    holder: str
    expires_at: datetime
    trace_context: Mapping[str, str] = field(default_factory=dict[str, str], compare=False)

    def is_expired(self, now: datetime) -> bool:
        """Report whether the lease has lapsed.

        Args:
            now: The current time.

        Returns:
            True if the lease expired at or before now.
        """
        return now >= self.expires_at


class StatusCategory(StrEnum):
    """The workflow stage of an issue, common to Linear and Standupless."""

    TRIAGE = "triage"
    BACKLOG = "backlog"
    UNSTARTED = "unstarted"
    STARTED = "started"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class Status:
    """A tracker workflow status.

    Attributes:
        name: The status's display name, such as "In Review".
        category: The workflow stage the status belongs to.
    """

    name: str
    category: StatusCategory


@dataclass(frozen=True, slots=True)
class Issue:
    """An issue in a tracker.

    Attributes:
        key: The issue's tracker key, such as "OMNI-12".
        title: The issue's title.
        status: The issue's workflow status.
        body: The issue's description, or an empty string.
        url: The issue's web URL, or an empty string.
        assignee: The person the issue is assigned to, if any.
        delegate: The agent app the issue is delegated to, if any.
        labels: The names of the issue's labels.
        project_id: The project the issue belongs to, if any.
        parent: The issue's parent, if any.
        project_name: The name of the project the issue belongs to, if the tracker read it.
        milestone_id: The project milestone the issue sits in, if any.
        milestone_name: The name of that milestone, if the tracker read it.
        estimate: The issue's estimate, such as "M" or "3", or None when it has none.
    """

    key: IssueKey
    title: str
    status: Status
    body: str = ""
    url: str = ""
    assignee: Actor | None = None
    delegate: Actor | None = None
    labels: tuple[str, ...] = ()
    project_id: str | None = None
    parent: IssueKey | None = None
    project_name: str | None = None
    milestone_id: str | None = None
    milestone_name: str | None = None
    estimate: str | None = None

    @property
    def team_key(self) -> str:
        """The team prefix of the issue's key, such as "OMNI" for "OMNI-12"."""
        return self.key.rpartition("-")[0]


@dataclass(frozen=True, slots=True)
class Scope:
    """The slice of a tracker that one agent owns.

    An issue is in scope when it satisfies every constraint that is set. At least one
    constraint must be set, so that an agent never owns a whole tracker by accident.

    Attributes:
        team_keys: The teams whose issues are in scope, or empty for any team.
        project_ids: The projects whose issues are in scope, or empty for any project.
        labels: Issues carrying any of these labels are in scope, or empty for any labels.
    """

    team_keys: frozenset[str] = frozenset()
    project_ids: frozenset[str] = frozenset()
    labels: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        """Validate that the scope is constrained.

        Raises:
            ValueError: If no constraint is set.
        """
        if not (self.team_keys or self.project_ids or self.labels):
            msg = "a scope needs at least one team, project or label"
            raise ValueError(msg)

    def contains(self, issue: Issue) -> bool:
        """Report whether an issue falls inside the scope.

        Args:
            issue: The issue to test.

        Returns:
            True if the issue satisfies every constraint that is set.
        """
        if self.team_keys and issue.team_key not in self.team_keys:
            return False
        if self.project_ids and issue.project_id not in self.project_ids:
            return False
        return not self.labels or not self.labels.isdisjoint(issue.labels)


@dataclass(frozen=True, slots=True)
class Comment:
    """A comment on a tracker issue.

    Attributes:
        comment_id: The comment's identifier.
        issue: The issue the comment is on.
        author: Who wrote the comment.
        body: The comment's text.
        created_at: When the comment was posted.
        parent_id: The comment this one replies to, if any.
    """

    comment_id: str
    issue: IssueKey
    author: Actor
    body: str
    created_at: datetime
    parent_id: str | None = None


@dataclass(frozen=True, slots=True)
class Document:
    """A document attached to a tracker project, initiative or team.

    Attributes:
        document_id: The document's identifier.
        title: The document's title.
        content: The document's text, as Markdown.
    """

    document_id: str
    title: str
    content: str


@dataclass(frozen=True, slots=True)
class Directive:
    """The standing directive a tracker project or initiative carries for its agent.

    It is the `Agent directive` section of the project's or initiative's description.

    Attributes:
        text: The section's text, without its heading.
        version: Identifies this text at this edit: a content hash and the edit time.
        updated_at: When the description was last edited, timezone-aware.
        author_ids: The tracker users whose edits made the current description, or empty
            if the tracker cannot say.
        author_is_human: Whether every one of them is an active, non-guest human member
            of the workspace. False when any is an app or an agent, or none is known.
        url: Where a person edits the description in the tracker, or an empty string.
    """

    text: str
    version: str
    updated_at: datetime
    author_ids: tuple[str, ...]
    author_is_human: bool
    url: str = ""


class IssuePriority(StrEnum):
    """How urgent a new issue is, in the scale both Linear and Standupless share."""

    NONE = "none"
    URGENT = "urgent"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class RelationKind(StrEnum):
    """How one issue relates to another, read from the first issue's side.

    Attributes:
        BLOCKS: The issue must be done before the other can be.
        BLOCKED_BY: The other issue must be done before this one can be.
        RELATES_TO: The issues are related, with no order between them.
        DUPLICATE_OF: The issue duplicates the other, which is the original.
        DUPLICATED_BY: The other issue duplicates this one, the original.
    """

    BLOCKS = "blocks"
    BLOCKED_BY = "blocked_by"
    RELATES_TO = "relates_to"
    DUPLICATE_OF = "duplicate_of"
    DUPLICATED_BY = "duplicated_by"

    @property
    def inverse(self) -> "RelationKind":
        """The same relation read from the other issue's side."""
        match self:
            case RelationKind.BLOCKS:
                return RelationKind.BLOCKED_BY
            case RelationKind.BLOCKED_BY:
                return RelationKind.BLOCKS
            case RelationKind.DUPLICATE_OF:
                return RelationKind.DUPLICATED_BY
            case RelationKind.DUPLICATED_BY:
                return RelationKind.DUPLICATE_OF
            case RelationKind.RELATES_TO:
                return self


@dataclass(frozen=True, slots=True)
class IssueDraft:
    """An issue to create in a tracker.

    Attributes:
        team_key: The key prefix of the team to file into, such as "OMNI".
        title: The issue's title.
        body: The issue's description, as Markdown.
        labels: The names of the labels to put on it. A label the team lacks is created.
        priority: How urgent the issue is.
        triage: Whether to file it into the team's triage queue rather than its
            default status.
        project_id: The project to put it in, or None.
        parent: The issue to file it under as a sub-issue, or None. It must be in the
            same team.
        estimate: The estimate in the team's scale, such as "M", or None for none.
        milestone_id: The milestone of the project to put it in, or None for none. It
            needs a project.
        status: The status in the team's workflow to file it into, by its name in any
            case or its identifier, or None for the team's default. It takes the place
            of `triage`.
    """

    team_key: str
    title: str
    body: str = ""
    labels: tuple[str, ...] = ()
    priority: IssuePriority = IssuePriority.NONE
    triage: bool = False
    project_id: str | None = None
    parent: IssueKey | None = None
    estimate: str | None = None
    milestone_id: str | None = None
    status: str | None = None

    def __post_init__(self) -> None:
        """Validate the draft.

        Raises:
            ValueError: If the team key or the title is blank, a label name, the
                estimate or the status is, the parent is in another team, a milestone is
                named without a project, or a status is named for a triage draft.
        """
        if not self.team_key.strip():
            msg = "an issue draft needs a team key"
            raise ValueError(msg)
        if not self.title.strip():
            msg = "an issue draft needs a title"
            raise ValueError(msg)
        if any(not label.strip() for label in self.labels):
            msg = "an issue draft's label names must not be blank"
            raise ValueError(msg)
        if self.parent is not None and self.parent.rpartition("-")[0] != self.team_key:
            msg = f"a sub-issue must be in its parent {self.parent}'s team, not {self.team_key}"
            raise ValueError(msg)
        if self.estimate is not None and not self.estimate.strip():
            msg = "an issue draft's estimate must not be blank"
            raise ValueError(msg)
        if self.milestone_id is not None and self.project_id is None:
            msg = "an issue draft's milestone needs a project"
            raise ValueError(msg)
        if self.status is not None and not self.status.strip():
            msg = "an issue draft's status must not be blank"
            raise ValueError(msg)
        if self.status is not None and self.triage:
            msg = "an issue draft names a status or goes to triage, not both"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class ProjectMilestone:
    """A milestone of a tracker project.

    Attributes:
        milestone_id: The tracker's identifier for the milestone.
        name: The milestone's display name.
        completed: Whether the milestone is done, so new issues no longer belong in it.
        target_date: The day the milestone is due, or None when it has none.
    """

    milestone_id: str
    name: str
    completed: bool = False
    target_date: date | None = None


class ProjectStatus(StrEnum):
    """Where a project is in its life, in the stages both Linear and Standupless share."""

    BACKLOG = "backlog"
    PLANNED = "planned"
    STARTED = "started"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class ProjectDraft:
    """A project to create in a tracker.

    Attributes:
        name: The project's name.
        team_keys: The key prefixes of the teams the project spans, at least one.
        description: The project's description, as Markdown.
        status: The stage the project starts in.
        initiative_id: The initiative to put it in, or None.
    """

    name: str
    team_keys: tuple[str, ...]
    description: str = ""
    status: ProjectStatus = ProjectStatus.BACKLOG
    initiative_id: str | None = None

    def __post_init__(self) -> None:
        """Validate the draft.

        Raises:
            ValueError: If the name is blank, or there is no team key or a blank one.
        """
        if not self.name.strip():
            msg = "a project draft needs a name"
            raise ValueError(msg)
        if not self.team_keys or any(not key.strip() for key in self.team_keys):
            msg = "a project draft needs at least one team key, none of them blank"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class IssueSummary:
    """An issue as a search lists it, enough to tell whether it duplicates another.

    Attributes:
        key: The issue's tracker key, such as "OMNI-12".
        title: The issue's title.
        status: The issue's workflow status.
        url: The issue's web URL, or an empty string.
    """

    key: IssueKey
    title: str
    status: Status
    url: str = ""


@dataclass(frozen=True, slots=True)
class FileUpload:
    """A file to attach to an issue.

    Attributes:
        filename: The file's name, as the tracker shows it.
        content_type: The file's media type, such as `image/png`.
        data: The file's bytes.
    """

    filename: str
    content_type: str
    data: bytes = field(repr=False)

    def __post_init__(self) -> None:
        """Validate the upload.

        Raises:
            ValueError: If the filename or content type is blank, or the file is empty.
        """
        if not self.filename.strip() or not self.content_type.strip():
            msg = "an upload needs a filename and a content type"
            raise ValueError(msg)
        if not self.data:
            msg = "an upload must not be empty"
            raise ValueError(msg)


class TrackerCapability(StrEnum):
    """An optional tracker feature that adapters advertise."""

    AGENT_SESSIONS = "agent_sessions"
    DELEGATION = "delegation"


class ActivityKind(StrEnum):
    """The kind of progress an agent reports in a tracker agent session."""

    THOUGHT = "thought"
    ACTION = "action"
    ELICITATION = "elicitation"
    RESPONSE = "response"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class AgentSessionRef:
    """A tracker-side agent session that an agent reports progress into.

    Attributes:
        session_id: The tracker's identifier for the session. Trackers without native
            agent sessions return a synthetic one.
        issue: The issue the session is attached to.
    """

    session_id: str
    issue: IssueKey


@dataclass(frozen=True, slots=True)
class AgentActivity:
    """One unit of progress an agent reports in a tracker agent session.

    An action carries its structure in `action`, `parameter` and `result`, which trackers
    with native agent sessions publish as such. `body` is the plain-text rendering that
    trackers without them fall back to; `AgentActivity.of_action` fills both.

    Attributes:
        kind: What the activity represents.
        body: The activity's text, as Markdown.
        ephemeral: Whether a later activity may replace this one in the tracker's view.
        action: For an action, what the agent did, such as `Commented`.
        parameter: For an action, what it acted on or with, such as an issue key.
        result: For an action, its outcome as Markdown, if any.
    """

    kind: ActivityKind
    body: str
    ephemeral: bool = False
    action: str | None = None
    parameter: str | None = None
    result: str | None = None

    def __post_init__(self) -> None:
        """Check that only actions carry action fields.

        Raises:
            ValueError: If a kind other than an action sets `action`, `parameter` or
                `result`, or an action sets `parameter` or `result` without `action`.
        """
        structured = (self.action, self.parameter, self.result)
        if self.kind is not ActivityKind.ACTION and any(f is not None for f in structured):
            msg = f"a {self.kind.value} activity cannot carry action fields"
            raise ValueError(msg)
        if self.action is None and (self.parameter is not None or self.result is not None):
            msg = "an action's parameter or result needs its action"
            raise ValueError(msg)

    @classmethod
    def of_action(
        cls, action: str, parameter: str, *, result: str | None = None, ephemeral: bool = False
    ) -> Self:
        """Build a structured action, with a plain-text body for trackers without sessions.

        Args:
            action: What the agent did.
            parameter: What it acted on or with.
            result: The action's outcome as Markdown, if any.
            ephemeral: Whether a later activity may replace this one.

        Returns:
            The action activity.
        """
        line = f"{action}: {parameter}" if parameter else action
        body = line if result is None else f"{line}\n\n{result}"
        return cls(
            ActivityKind.ACTION,
            body,
            ephemeral=ephemeral,
            action=action,
            parameter=parameter,
            result=result,
        )

    @property
    def is_final(self) -> bool:
        """Whether the activity ends the agent's turn in the session.

        Trackers without native agent sessions post final activities as comments and may
        drop the rest.
        """
        return self.kind in {ActivityKind.ELICITATION, ActivityKind.RESPONSE, ActivityKind.ERROR}


class PlanStepStatus(StrEnum):
    """Where one step of an agent's plan stands."""

    PENDING = "pending"
    IN_PROGRESS = "inProgress"
    COMPLETED = "completed"
    CANCELED = "canceled"


@dataclass(frozen=True, slots=True)
class PlanStep:
    """One step of the plan an agent shows on its tracker agent session.

    Attributes:
        content: What the step does.
        status: Where the step stands.
    """

    content: str
    status: PlanStepStatus = PlanStepStatus.PENDING


@dataclass(frozen=True, slots=True)
class SessionLink:
    """A link an agent shows on its tracker agent session, such as its pull request.

    Attributes:
        url: Where the link points.
        label: The link's display text.
    """

    url: str
    label: str


def check_session_update(plan: Sequence[PlanStep] | None, summary: str | None) -> None:
    """Check the plan and summary of an agent session update.

    Args:
        plan: The new plan, or None to keep the current one.
        summary: The new one-line title, or None to keep the current one.

    Raises:
        ValueError: If `plan` is empty, or `summary` is blank or spans lines.
    """
    if plan is not None and not plan:
        msg = "a session plan needs at least one step"
        raise ValueError(msg)
    if summary is not None and (not summary.strip() or "\n" in summary or "\r" in summary):
        msg = "a session summary must be one non-blank line"
        raise ValueError(msg)


class PullRequestState(StrEnum):
    """The lifecycle state of a pull request."""

    OPEN = "open"
    CLOSED = "closed"
    MERGED = "merged"


class MergeState(StrEnum):
    """Whether the forge would merge a pull request now, as the forge itself reports it.

    The values are GitHub's `mergeable_state`. Only `CLEAN`, `HAS_HOOKS` and `UNSTABLE`
    are mergeable; `UNSTABLE` means only checks the branch rules do not require failed.
    """

    CLEAN = "clean"
    HAS_HOOKS = "has_hooks"
    UNSTABLE = "unstable"
    BLOCKED = "blocked"
    BEHIND = "behind"
    DIRTY = "dirty"
    DRAFT = "draft"
    UNKNOWN = "unknown"


MERGEABLE_STATES = frozenset({MergeState.CLEAN, MergeState.HAS_HOOKS, MergeState.UNSTABLE})


@dataclass(frozen=True, slots=True)
class PullRequest:
    """A pull request on a forge.

    Attributes:
        number: The pull request number.
        title: The pull request's title.
        url: The pull request's web URL.
        head_ref: The branch the changes come from.
        base_ref: The branch the changes merge into.
        head_sha: The commit at the tip of the head branch.
        head_repo_id: The repository the head branch lives in, or None if it was deleted.
        base_repo_id: The repository the pull request targets.
        author: Who opened the pull request.
        state: The pull request's lifecycle state.
        draft: Whether the pull request is a draft.
        merge_state: Whether the forge would merge it now, or None when the forge did
            not say, as in a list of pull requests.
        body: The pull request's description, or an empty string.
        merge_commit_sha: The commit its merge made on the base branch, once merged.
    """

    number: int
    title: str
    url: str
    head_ref: str
    base_ref: str
    head_sha: str
    head_repo_id: int | None
    base_repo_id: int
    author: Actor
    state: PullRequestState = PullRequestState.OPEN
    draft: bool = False
    merge_state: MergeState | None = None
    body: str = ""
    merge_commit_sha: str | None = None

    @property
    def is_fork(self) -> bool:
        """Whether the pull request must be treated as untrusted fork code.

        A deleted head repository counts as a fork.
        """
        return self.head_repo_id is None or self.head_repo_id != self.base_repo_id


@dataclass(frozen=True, slots=True)
class PullRequestDraft:
    """What an agent asks a forge to open as a pull request.

    Attributes:
        title: The pull request's title.
        body: The pull request's description, as Markdown.
        head_ref: The branch the changes come from.
        base_ref: The branch the changes merge into.
        draft: Whether to open the pull request as a draft.
    """

    title: str
    body: str
    head_ref: str
    base_ref: str
    draft: bool = True


class ReviewState(StrEnum):
    """The verdict of a pull request review."""

    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    COMMENTED = "commented"
    DISMISSED = "dismissed"


@dataclass(frozen=True, slots=True)
class Review:
    """A review submitted on a pull request.

    Attributes:
        review_id: The review's identifier.
        author: Who submitted the review.
        state: The review's verdict.
        body: The review's summary text, or an empty string.
        submitted_at: When the review was submitted.
        commit_sha: The commit the review was made against.
    """

    review_id: str
    author: Actor
    state: ReviewState
    body: str
    submitted_at: datetime
    commit_sha: str


class CheckStatus(StrEnum):
    """Whether a check run has finished."""

    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


class CheckConclusion(StrEnum):
    """How a finished check run ended."""

    SUCCESS = "success"
    NEUTRAL = "neutral"
    SKIPPED = "skipped"
    FAILURE = "failure"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    ACTION_REQUIRED = "action_required"
    STALE = "stale"
    STARTUP_FAILURE = "startup_failure"


PASSING_CONCLUSIONS = frozenset(
    {CheckConclusion.SUCCESS, CheckConclusion.NEUTRAL, CheckConclusion.SKIPPED}
)


class ChecksState(StrEnum):
    """The combined state of every check on a commit."""

    NONE = "none"
    PENDING = "pending"
    SUCCESS = "success"
    FAILURE = "failure"


@dataclass(frozen=True, slots=True)
class CheckRun:
    """A CI check run on a commit.

    Attributes:
        name: The check's name.
        status: Whether the check has finished.
        conclusion: How the check ended, or None until it has finished.
        check_id: The forge's identifier for the run, to read its report and log by, or
            None when the forge did not give one.
    """

    name: str
    status: CheckStatus
    conclusion: CheckConclusion | None = None
    check_id: str | None = None


@dataclass(frozen=True, slots=True)
class CheckAnnotation:
    """A line a check run flagged, such as a failing assertion or a lint error.

    Attributes:
        path: The file the annotation is on.
        line: The first line it covers, or None when it covers no line.
        level: The forge's severity, such as `failure` or `warning`.
        message: What the check said.
    """

    path: str
    line: int | None
    level: str
    message: str


@dataclass(frozen=True, slots=True)
class CheckReport:
    """What a finished check run reported, read to repair a failure.

    Attributes:
        name: The check's name.
        conclusion: How the check ended, or None until it has finished.
        title: The run's output title, or an empty string.
        summary: The run's output summary, or an empty string.
        annotations: The lines the run flagged, at most a forge page of them.
        log: The raw log of the job behind the run, or None when the forge cannot read
            it, such as when the App may not read workflow logs.
    """

    name: str
    conclusion: CheckConclusion | None
    title: str
    summary: str
    annotations: tuple[CheckAnnotation, ...]
    log: str | None


@dataclass(frozen=True, slots=True)
class ThreadComment:
    """One comment in a pull request review thread.

    Attributes:
        author: The commenter's login, or an empty string for a deleted account.
        body: The comment's text.
    """

    author: str
    body: str


@dataclass(frozen=True, slots=True)
class RebaseOutcome:
    """Where a rebase of a branch onto its base stopped.

    Attributes:
        sha: The rebased HEAD when the rebase finished, or None while it is stopped on
            conflicts.
        started_from: The commit the branch was at before the rebase began. A force
            push of the result leases on it, so commits the rebase never saw are kept.
        conflicts: The paths left conflicted, empty when the rebase finished.
    """

    sha: str | None
    started_from: str
    conflicts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReviewThread:
    """A review thread on a pull request: inline comments on one place in the diff.

    Attributes:
        thread_id: The forge's identifier for the thread.
        path: The file the thread is on.
        line: The line it is anchored to, or None when the line is gone.
        resolved: Whether the thread has been resolved.
        outdated: Whether the diff moved on since the thread was started.
        comments: Its comments, oldest first.
    """

    thread_id: str
    path: str
    line: int | None
    resolved: bool
    outdated: bool
    comments: tuple[ThreadComment, ...]


def combine_checks(checks: Iterable[CheckRun]) -> ChecksState:
    """Combine a commit's check runs into one state.

    Any failed check fails the commit, even while others are still running.

    Args:
        checks: The commit's check runs.

    Returns:
        FAILURE if any finished check did not pass, PENDING if any check is unfinished,
        SUCCESS if every check passed, and NONE if there are no checks.
    """
    runs = list(checks)
    if not runs:
        return ChecksState.NONE
    finished = [run for run in runs if run.status is CheckStatus.COMPLETED]
    if any(run.conclusion not in PASSING_CONCLUSIONS for run in finished):
        return ChecksState.FAILURE
    if len(finished) < len(runs):
        return ChecksState.PENDING
    return ChecksState.SUCCESS


class MergeMethod(StrEnum):
    """How a forge merges a pull request."""

    MERGE = "merge"
    SQUASH = "squash"
    REBASE = "rebase"


@dataclass(frozen=True, slots=True)
class Reservation:
    """An amount held against the budget for one agent turn.

    Attributes:
        reservation_id: The reservation's identifier, so that settling is idempotent.
        agent_id: The agent the amount is held for.
        micro_usd: The amount held, in millionths of a US dollar.
    """

    reservation_id: str
    agent_id: AgentId
    micro_usd: int


@dataclass(frozen=True, slots=True)
class BudgetRefusal:
    """A reservation that did not fit, naming the daily cap it would have exceeded.

    Attributes:
        scope_id: The manifest scope whose daily budget is full, or None when it is the
            global daily ceiling.
        resets_at: When the cap's budget day ends and it frees, timezone-aware.
    """

    scope_id: str | None
    resets_at: datetime


class Secret:
    """A credential that never prints its value.

    Its repr, str and format output are redacted, and it refuses to be pickled or
    copied, so it cannot leak through logs, tracebacks or a queue. Only `reveal`
    returns the value.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        """Wrap a credential.

        Args:
            value: The plaintext credential.

        Raises:
            ValueError: If the value is empty.
        """
        if not value:
            msg = "a secret cannot be empty"
            raise ValueError(msg)
        self._value = value

    def reveal(self) -> str:
        """Return the plaintext credential.

        Call this only where the value is handed to the SDK, and never log the result.

        Returns:
            The plaintext credential.
        """
        return self._value

    def __repr__(self) -> str:
        """Return a redacted representation.

        Returns:
            A placeholder that never contains the value.
        """
        return "Secret('**********')"

    def __str__(self) -> str:
        """Return a redacted string.

        Returns:
            A placeholder that never contains the value.
        """
        return "**********"

    def __reduce__(self) -> NoReturn:
        """Refuse to be pickled or copied.

        Raises:
            TypeError: Always.
        """
        msg = "secrets cannot be pickled or copied"
        raise TypeError(msg)


class AuthMode(StrEnum):
    """How the runtime authenticates the Agent SDK.

    Local mode uses an OAuth token from `claude setup-token`; cloud mode uses Bedrock.
    """

    SUBSCRIPTION = "subscription"
    API_KEY = "api_key"
    BEDROCK = "bedrock"


AUTH_VARIABLES = frozenset(
    {
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
    }
)

_CREDENTIAL_VARIABLE = {
    AuthMode.SUBSCRIPTION: "CLAUDE_CODE_OAUTH_TOKEN",
    AuthMode.API_KEY: "ANTHROPIC_API_KEY",
}


@dataclass(frozen=True, slots=True)
class SdkEnv:
    """The environment the runtime passes to the Agent SDK on every query.

    Attributes:
        public: Variables that are safe to print.
        unset: Inherited variables to remove, because they would outrank the chosen auth.
        secret_name: The variable that carries the credential, if any.
        secret: The credential, if any.
    """

    public: Mapping[str, str]
    unset: frozenset[str]
    secret_name: str | None = None
    secret: Secret | None = None

    def materialize(self, inherited: Mapping[str, str]) -> dict[str, str]:
        """Build the plaintext environment for the SDK.

        Call this only at the SDK boundary, and never log the result.

        Args:
            inherited: The process environment to start from.

        Returns:
            The inherited variables without the conflicting auth variables, plus the public
            variables and the credential.
        """
        env = {name: value for name, value in inherited.items() if name not in self.unset}
        env.update(self.public)
        if self.secret_name is not None and self.secret is not None:
            env[self.secret_name] = self.secret.reveal()
        return env


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    """How the runtime runs every agent turn.

    Attributes:
        model: The model identifier, such as "claude-opus-5-5" or, on Bedrock,
            "us.anthropic.claude-opus-5-5".
        auth_mode: How the runtime authenticates.
        autocompact_window_tokens: The SDK's autocompact window. The SDK compacts about
            33K tokens below it, so the default of 218K compacts near 185K.
        aws_region: The Bedrock region, required for Bedrock and unused otherwise.
    """

    model: str
    auth_mode: AuthMode
    autocompact_window_tokens: int = DEFAULT_AUTOCOMPACT_WINDOW_TOKENS
    aws_region: str | None = None

    def __post_init__(self) -> None:
        """Validate the configuration.

        Raises:
            ValueError: If the window is below the SDK minimum, or the region is missing for
                Bedrock or set for another mode.
        """
        if self.autocompact_window_tokens < MIN_AUTOCOMPACT_WINDOW_TOKENS:
            msg = f"autocompact window must be at least {MIN_AUTOCOMPACT_WINDOW_TOKENS} tokens"
            raise ValueError(msg)
        if (self.auth_mode is AuthMode.BEDROCK) != (self.aws_region is not None):
            msg = "aws_region is required for Bedrock and must be unset otherwise"
            raise ValueError(msg)

    def sdk_env(self, credential: Secret | None) -> SdkEnv:
        """Build the SDK environment for this configuration.

        Every auth variable that the chosen mode does not set is unset, because the SDK
        silently prefers Bedrock, then `ANTHROPIC_AUTH_TOKEN`, then `ANTHROPIC_API_KEY`
        over an OAuth token.

        Args:
            credential: The OAuth token or API key, or None for Bedrock, which uses the
                AWS credential chain.

        Returns:
            The environment to pass on every query, including resumes and forks.

        Raises:
            ValueError: If a credential is missing for a token mode or given for Bedrock.
        """
        public = {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(self.autocompact_window_tokens)}
        if self.auth_mode is AuthMode.BEDROCK:
            if credential is not None:
                msg = "Bedrock takes its credentials from the AWS chain, not a secret"
                raise ValueError(msg)
            public |= {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": str(self.aws_region)}
            return SdkEnv(public=public, unset=AUTH_VARIABLES - public.keys())
        if credential is None:
            msg = f"{self.auth_mode} requires a credential"
            raise ValueError(msg)
        name = _CREDENTIAL_VARIABLE[self.auth_mode]
        return SdkEnv(
            public=public, unset=AUTH_VARIABLES - {name}, secret_name=name, secret=credential
        )


class RateLimitStatus(StrEnum):
    """Where the account stands against its usage limit."""

    ALLOWED = "allowed"
    ALLOWED_WARNING = "allowed_warning"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class RateLimit:
    """The latest usage-limit state the SDK reported.

    Attributes:
        status: Where the account stands against the limit.
        window: Which limit applies, such as "five_hour" or "seven_day", if known.
        resets_at: When the limit window resets, if known.
        utilization: The fraction of the limit consumed, if known.
    """

    status: RateLimitStatus
    window: str | None = None
    resets_at: datetime | None = None
    utilization: float | None = None

    @property
    def accepts_new_work(self) -> bool:
        """Whether a worker should start new turns.

        A rejected limit stops new turns. A warning stops them only once the reported
        utilization reaches `WARNING_PAUSE_UTILIZATION`, because the SDK also warns far
        below the limit. A warning on a window in `WARN_ONLY_WINDOWS`, such as paid
        overage, never stops them: only its rejection does. Workers always finish the
        turns they hold.
        """
        match self.status:
            case RateLimitStatus.ALLOWED:
                return True
            case RateLimitStatus.REJECTED:
                return False
            case RateLimitStatus.ALLOWED_WARNING:
                if self.window in WARN_ONLY_WINDOWS:
                    return True
                return self.utilization is None or self.utilization < WARNING_PAUSE_UTILIZATION

    def park_until(
        self,
        now: datetime,
        jitter: timedelta,
        fallback: timedelta = DEFAULT_RATE_LIMIT_BACKOFF,
    ) -> datetime | None:
        """Decide how long a rejected worker must park.

        Args:
            now: The current time.
            jitter: Extra delay, so that parked workers do not all resume at once.
            fallback: How long to park when the SDK gave no reset time.

        Returns:
            None if the limit is not rejected. Otherwise the reset time plus jitter, or now
            plus the fallback and jitter if the reset time is unknown or already past.
        """
        if self.status is not RateLimitStatus.REJECTED:
            return None
        if self.resets_at is None or self.resets_at <= now:
            return now + fallback + jitter
        return self.resets_at + jitter

    @classmethod
    def from_epoch(
        cls,
        status: RateLimitStatus,
        resets_at_epoch: int | None,
        window: str | None = None,
        utilization: float | None = None,
    ) -> Self:
        """Build a rate limit from the Unix timestamp the SDK reports.

        Args:
            status: Where the account stands against the limit.
            resets_at_epoch: When the window resets, in Unix seconds, if known.
            window: Which limit applies, if known.
            utilization: The fraction of the limit consumed, if known.

        Returns:
            The rate limit, with the reset time as an aware UTC datetime.
        """
        resets_at = (
            None if resets_at_epoch is None else datetime.fromtimestamp(resets_at_epoch, UTC)
        )
        return cls(status=status, window=window, resets_at=resets_at, utilization=utilization)


class TurnOutcome(StrEnum):
    """How an agent turn ended.

    Attributes:
        COMPLETED: The turn ran to its end.
        RATE_LIMITED: The account's usage limit stopped it.
        AUTH_FAILED: The runtime could not authenticate.
        FAILED: The turn or the runtime failed.
        CAPPED: The turn stopped at its `TurnLimits`.
    """

    COMPLETED = "completed"
    RATE_LIMITED = "rate_limited"
    AUTH_FAILED = "auth_failed"
    FAILED = "failed"
    CAPPED = "capped"


@dataclass(frozen=True, slots=True)
class TurnLimits:
    """Hard ceilings on one SME turn, which the runtime stops it at.

    The runtime also stops a turn at its own `max_turns` circuit breaker; both report as
    a CAPPED outcome.

    Attributes:
        max_budget_usd: The most the turn may spend, in US dollars.
    """

    max_budget_usd: float = DEFAULT_MAX_BUDGET_USD

    def __post_init__(self) -> None:
        """Validate the limits.

        Raises:
            ValueError: If the budget is not positive.
        """
        if self.max_budget_usd <= 0:
            msg = "max_budget_usd must be positive"
            raise ValueError(msg)


def strictest_limits(limits: Iterable[TurnLimits]) -> TurnLimits:
    """Combine the limits of every scope an agent serves into the strictest.

    Args:
        limits: The limits to combine.

    Returns:
        The lowest budget, or the default limits if there are none.
    """
    chosen = list(limits)
    if not chosen:
        return TurnLimits()
    return TurnLimits(max_budget_usd=min(limit.max_budget_usd for limit in chosen))


@dataclass(frozen=True, slots=True)
class RuntimeStatus:
    """What the runtime reports about itself before it takes work.

    Attributes:
        auth_mode: How the runtime authenticates.
        autocompact_threshold_tokens: The compaction threshold the SDK actually applies,
            read from its context-usage response.
        rate_limit: The latest usage-limit state, if the SDK has reported one.
    """

    auth_mode: AuthMode
    autocompact_threshold_tokens: int
    rate_limit: RateLimit | None = None


class SessionKey(TypedDict):
    """Identifies a session transcript, mirroring the Agent SDK's `SessionKey`.

    Attributes:
        project_key: The scope sessions are grouped under, derived from the working
            directory.
        session_id: The session's identifier.
        subpath: The subagent transcript, such as "subagents/agent-1". Omitted for the main
            transcript, and never empty.
    """

    project_key: str
    session_id: str
    subpath: NotRequired[str]


class SessionListSubkeysKey(TypedDict):
    """Identifies a main session whose subkeys to list, mirroring the Agent SDK.

    Attributes:
        project_key: The scope the session is grouped under.
        session_id: The session's identifier.
    """

    project_key: str
    session_id: str


class SessionStoreEntry(TypedDict, total=False):
    """One transcript line, mirroring the Agent SDK's `SessionStoreEntry`.

    Stores treat entries as opaque JSON and must return them deep-equal to what was
    appended, including fields not declared here.

    Attributes:
        type: The entry's kind.
        uuid: The entry's idempotency key, if it has one.
        timestamp: When the entry was written, as ISO 8601, if known.
    """

    type: Required[str]
    uuid: str
    timestamp: str


class SessionStoreListEntry(TypedDict):
    """One session in a store listing, mirroring the Agent SDK.

    Attributes:
        session_id: The session's identifier.
        mtime: When the session was last written, in Unix epoch milliseconds.
    """

    session_id: str
    mtime: int


@dataclass(frozen=True, slots=True)
class SessionRef:
    """A pointer to an agent's resumable session.

    Attributes:
        agent_id: The agent that owns the session.
        project_key: The store scope the session lives under.
        session_id: The session's identifier.
    """

    agent_id: AgentId
    project_key: str
    session_id: str


@dataclass(frozen=True, slots=True)
class TurnResult:
    """The outcome of one agent turn.

    Attributes:
        agent_id: The agent that ran the turn.
        outcome: How the turn ended.
        session: The session to resume next time, or None if the turn never started one.
        cost_micro_usd: What the turn cost, in millionths of a US dollar.
        rate_limit: The latest usage-limit state seen during the turn, if any.
        notes: Free-form notes from the turn.
        summary: The model's final message, when the turn completed with one.
        absorbed: Events that arrived while the turn ran and were delivered into it, on
            top of its wake's own.
    """

    agent_id: AgentId
    outcome: TurnOutcome
    session: SessionRef | None
    cost_micro_usd: int
    rate_limit: RateLimit | None = None
    notes: tuple[str, ...] = field(default=())
    summary: str | None = None
    absorbed: tuple[Event, ...] = field(default=())


def capped(result: TurnResult) -> TurnResult:
    """Classify a failed turn that stopped at its limits as capped.

    The runtime reports a turn that hit `TurnLimits` as failed, with the SDK's result
    subtype in its notes as `result: <subtype>`.

    Args:
        result: The turn's result.

    Returns:
        The result with outcome CAPPED if it failed on a budget or turn limit, otherwise
        the result unchanged.
    """
    if result.outcome is not TurnOutcome.FAILED:
        return result
    notes = set(result.notes)
    if any(f"result: {subtype}" in notes for subtype in CAPPED_RESULT_SUBTYPES):
        return replace(result, outcome=TurnOutcome.CAPPED)
    return result


class AuditOutcome(StrEnum):
    """What became of an action an agent attempted through a tool.

    Attributes:
        DONE: The action ran and succeeded.
        DENIED: The agent's autonomy, or a gate such as required checks, refused it.
        FAILED: The action ran and raised.
        SHADOWED: The agent runs in shadow, so the write was recorded and not performed.
    """

    DONE = "done"
    DENIED = "denied"
    FAILED = "failed"
    SHADOWED = "shadowed"


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """One action an agent attempted through a tool, for the audit trail.

    Attributes:
        agent_id: The agent that attempted it.
        tool: The tool's name.
        outcome: Whether it ran, was refused or failed.
        at: When it was attempted, timezone-aware.
        target: What it acted on, such as `OMNI-12` or `owner/repo #4`, or an empty string.
        detail: Why it was refused or how it failed, redacted, or an empty string.
        writes: Whether the action changes the tracker, the forge or a repository, rather
            than only reading or checking.
        shadow: Whether the agent ran in shadow, so that nothing about the action may
            reach the tracker.
        issue: The tracker issue the action named, if any.
        cause: The IDs of the events whose wake led to the action, or empty if unknown.
    """

    agent_id: AgentId
    tool: str
    outcome: AuditOutcome
    at: datetime
    target: str = ""
    detail: str = ""
    writes: bool = False
    shadow: bool = False
    issue: IssueKey | None = None
    cause: tuple[str, ...] = ()
