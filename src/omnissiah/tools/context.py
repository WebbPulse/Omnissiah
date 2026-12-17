"""What an SME's tools act through: its tracker, its repositories and its autonomy.

The tool layer holds every credential. The model sees only what the tools render from
domain models, never a token, a remote URL with credentials or a client object.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

from omnissiah.core.interfaces import Forge
from omnissiah.core.manifest import Autonomy, TrackerScopeKind
from omnissiah.core.merging import MergeConventions
from omnissiah.core.models import Scope
from omnissiah.core.planning import PlanningPolicy
from omnissiah.core.registry import AUTONOMY_ORDER, sme_tracker
from omnissiah.core.traffic import combined_policy
from omnissiah.observability.redaction import Redactor
from omnissiah.tools.ownership import caller_scopes

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from datetime import timedelta
    from pathlib import Path

    from omnissiah.core.constraints import ConstraintStore
    from omnissiah.core.delegation import Delegation
    from omnissiah.core.interfaces import Notifier, Tracker, Verifier
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.merging import MergeLedger, RuleSuite
    from omnissiah.core.models import (
        Actor,
        AgentId,
        CheckReport,
        Event,
        Issue,
        IssueKey,
        PullRequest,
        RebaseOutcome,
        Review,
        ReviewThread,
    )
    from omnissiah.core.subagents import SubagentPool
    from omnissiah.core.summons import SummonsLedger
    from omnissiah.core.watches import WatchStore

type ReviewVerdict = Literal["COMMENT", "APPROVE", "REQUEST_CHANGES"]
type WakeSink = Callable[[Sequence[Event]], Awaitable[None]]

SHADOW_REACH = Autonomy.PROPOSE
COORDINATING_KINDS = frozenset({TrackerScopeKind.INITIATIVE, TrackerScopeKind.WORKSPACE})


class ReviewingForge(Forge, Protocol):
    """A `Forge` that can also submit reviews, as the GitHub forge can."""

    async def submit_review(
        self, number: int, body: str, *, event: ReviewVerdict = "COMMENT"
    ) -> Review:
        """Submit a review on a pull request.

        Args:
            number: The pull request number.
            body: The review's summary, as Markdown.
            event: Whether to comment, approve or request changes.

        Returns:
            The submitted review.

        Raises:
            KeyError: If the forge has no such pull request.
        """
        ...

    async def mark_ready_for_review(self, number: int) -> PullRequest:
        """Take a draft pull request out of draft so it can be reviewed and merged.

        Args:
            number: The pull request number.

        Returns:
            The pull request afterwards. One that was already ready is returned as it is.

        Raises:
            KeyError: If the forge has no such pull request.
            PermissionError: If the pull request comes from a fork.
            ValueError: If the pull request is not open.
        """
        ...

    async def update_pull_request(
        self, number: int, *, title: str | None = None, body: str | None = None
    ) -> PullRequest:
        """Change a pull request's title or description.

        Args:
            number: The pull request number.
            title: The new title, or None to keep it.
            body: The new description, as Markdown, or None to keep it.

        Returns:
            The updated pull request.

        Raises:
            KeyError: If the forge has no such pull request.
        """
        ...

    async def list_files(self, number: int) -> Sequence[str]:
        """List the files a pull request changes.

        Args:
            number: The pull request number.

        Returns:
            Repository-relative paths, each once. A rename lists both its old and new path.

        Raises:
            KeyError: If the forge has no such pull request.
        """
        ...

    async def check_report(self, check_id: str) -> CheckReport:
        """Read what a check run reported: its output, annotations and, if readable, log.

        Args:
            check_id: The run's identifier, from `CheckRun.check_id`.

        Returns:
            The report. Its log is None when the forge cannot read it.

        Raises:
            KeyError: If the forge has no such check run.
        """
        ...

    async def list_review_threads(self, number: int) -> Sequence[ReviewThread]:
        """List a pull request's review threads.

        Args:
            number: The pull request number.

        Returns:
            The threads, oldest first.

        Raises:
            KeyError: If the forge has no such pull request.
        """
        ...

    async def reply_to_review_thread(self, thread_id: str, body: str) -> None:
        """Reply in a review thread.

        Args:
            thread_id: The thread, from `ReviewThread.thread_id`.
            body: The reply.

        Raises:
            KeyError: If the forge has no such thread.
        """
        ...

    async def resolve_review_thread(self, thread_id: str) -> None:
        """Mark a review thread resolved.

        Args:
            thread_id: The thread, from `ReviewThread.thread_id`.

        Raises:
            KeyError: If the forge has no such thread.
        """
        ...

    async def list_pull_requests(
        self, *, base_ref: str | None = None, head_ref: str | None = None
    ) -> Sequence[PullRequest]:
        """List the repository's open pull requests, optionally by base or head branch.

        Args:
            base_ref: Only pull requests that merge into this branch, if given.
            head_ref: Only pull requests from this branch of the repository, if given.

        Returns:
            The open pull requests, without their merge state.
        """
        ...

    async def unresolved_review_threads(self, number: int) -> int:
        """Count a pull request's review threads nobody has resolved.

        Args:
            number: The pull request number.

        Returns:
            How many review threads are still open.

        Raises:
            KeyError: If the forge has no such pull request.
        """
        ...

    async def retarget(self, number: int, base_ref: str) -> PullRequest:
        """Change the branch an open pull request merges into.

        Args:
            number: The pull request number.
            base_ref: The new base branch.

        Returns:
            The pull request afterwards.

        Raises:
            KeyError: If the forge has no such pull request.
        """
        ...

    async def delete_branch(self, branch: str) -> None:
        """Delete a branch of the repository. A branch already gone is not an error.

        Args:
            branch: The branch's name.
        """
        ...

    async def rule_suites(self, branch: str) -> Sequence[RuleSuite]:
        """Read how the repository's rulesets judged recent pushes to a branch.

        Args:
            branch: The branch's name.

        Returns:
            The recent evaluations, newest first.

        Raises:
            PermissionError: If the forge will not show the evaluations to Omnissiah.
        """
        ...


class BranchWorkspace(Protocol):
    """Local git work for one repository, holding the push credential itself."""

    async def create_worktree(self, path: Path, branch: str, *, base: str | None = None) -> Path:
        """Check out a branch in its own worktree, cut from the base branch if it is new.

        Args:
            path: Where to create the worktree.
            branch: The branch's name.
            base: The branch to cut a new branch from, or None for the repository's base.

        Returns:
            The worktree's path.

        Raises:
            ValueError: If the branch name is invalid or protected.
        """
        ...

    async def commit(self, worktree: Path, message: str) -> str:
        """Stage every change in a worktree and commit it.

        Args:
            worktree: The worktree.
            message: The commit message.

        Returns:
            The new commit's SHA.

        Raises:
            ValueError: If the worktree has no changes.
        """
        ...

    async def push(self, worktree: Path, branch: str) -> None:
        """Push a worktree's HEAD to its branch on the remote.

        Args:
            worktree: The worktree.
            branch: The remote branch to update.

        Raises:
            ValueError: If the branch name is invalid or protected.
        """
        ...

    async def head(self, worktree: Path) -> str:
        """Read the commit checked out in a worktree.

        Args:
            worktree: The worktree.

        Returns:
            The SHA of the worktree's HEAD.
        """
        ...

    async def changed_paths(self, worktree: Path, base: str | None = None) -> Sequence[str]:
        """List the files a worktree's HEAD changes since it forked from a base branch.

        Args:
            worktree: The worktree.
            base: The branch the changes merge into, or None for the repository's base.

        Returns:
            Repository-relative paths, each once. A rename lists both its old and new path.
        """
        ...

    async def checkout_worktree(self, path: Path, branch: str) -> Path:
        """Check out an existing remote branch in its own worktree, at the remote's commit.

        A worktree that already exists at the path keeps any work in it, and is brought
        up to the remote's commit only when that loses nothing.

        Args:
            path: Where to create the worktree.
            branch: The branch, which must already exist on the remote.

        Returns:
            The worktree's path.

        Raises:
            ValueError: If the branch name is invalid or protected.
        """
        ...

    async def attach_worktree(self, path: Path, branch: str, *, prefer: Path | None = None) -> Path:
        """Find a branch's worktree, recreating it from the branch when it is gone.

        A worktree under `path`'s parent directory that already has the branch, such
        as a finished subagent's, is reused. Anything else in the way at `path` that is
        not a trusted worktree is refused.

        Args:
            path: Where the branch's worktree lives, or is made.
            branch: The branch, which the clone or the remote must have.
            prefer: A worktree to use first, such as a subagent's, if it still exists.

        Returns:
            The worktree's path.

        Raises:
            ValueError: If the branch name is invalid or protected, or the branch exists
                nowhere.
        """
        ...

    async def rebase(self, worktree: Path, onto: str) -> RebaseOutcome:
        """Fetch the remote and rebase a worktree's branch onto a remote branch.

        A rebase that stops on conflicts is left in progress, so they can be resolved in
        the worktree and the rebase continued or aborted.

        Args:
            worktree: The worktree.
            onto: The remote branch to rebase onto.

        Returns:
            The rebased HEAD, or the conflicted paths.
        """
        ...

    async def continue_rebase(self, worktree: Path) -> RebaseOutcome:
        """Stage every change in a worktree and continue its stopped rebase.

        Args:
            worktree: The worktree.

        Returns:
            The rebased HEAD, or the paths the next commit leaves conflicted.

        Raises:
            ValueError: If no rebase is in progress.
        """
        ...

    async def abort_rebase(self, worktree: Path) -> str:
        """Abandon a worktree's stopped rebase, back to the commit it started from.

        Args:
            worktree: The worktree.

        Returns:
            The SHA of the worktree's HEAD afterward.

        Raises:
            ValueError: If no rebase is in progress.
        """
        ...

    async def force_push(self, worktree: Path, branch: str, *, expected_sha: str) -> None:
        """Replace a branch on the remote with a worktree's HEAD, with a lease.

        The push fails unless the remote branch is still at `expected_sha`, so it never
        overwrites commits it has not seen.

        Args:
            worktree: The worktree.
            branch: The remote branch to replace.
            expected_sha: The commit the remote branch must still be at.

        Raises:
            ValueError: If the branch name is invalid or protected.
        """
        ...


@dataclass(frozen=True, slots=True)
class RepoAccess:
    """One repository an SME may work in.

    Attributes:
        forge: The repository's forge, acting as Omnissiah.
        identity: Who the forge acts as, so that merges are limited to the SME's own pull
            requests.
        workspace: Local git work for the repository.
        worktrees: The directory new branches are checked out under, one per branch.
        required_checks: Check names that must each have passed before a merge, on top of
            every reported check passing.
        subagents: The SME's subagents in this repository, or None if it has none.
        merge: How the repository merges: the method, release branches and branch
            cleanup the manifest sets for it.
    """

    forge: ReviewingForge
    identity: Actor
    workspace: BranchWorkspace
    worktrees: Path
    required_checks: frozenset[str] = frozenset()
    subagents: SubagentPool | None = None
    merge: MergeConventions = field(default_factory=MergeConventions)


@dataclass(frozen=True, slots=True)
class ToolContext:
    """Everything one SME's tools act through during a turn.

    Attributes:
        agent_id: The SME.
        autonomy: How far the SME may act alone.
        tracker: The tracker the SME reports into.
        manifest: The scope manifest, to route sign-off and advice requests.
        repos: The repositories the SME may work in, by `owner/name`. Empty for an SME
            that writes no code.
        verifier: Runs the checks a change requires before a pull request is opened,
            updated or merged. With None, any change that requires a check is refused.
        tracker_scope: The issues the SME may read and write, such as the scope its
            events are routed by. With None, it is the projects of the SME's own
            project scopes in the manifest; an initiative SME then reaches no issue. A
            team hub also reaches its whole team and the workspace hub the whole
            workspace, as `reaches_issue` and `reaches_project` add.
        redactor: The secret values the process holds. They are masked, with the secret
            shapes, from every write's arguments and every refusal or failure message.
        code_tools: Whether the SME gets the tools that write code or change a pull
            request's state: branches, pushes, subagents, opening, readying, review
            requests and merges. With None, a project SME gets them and an initiative or
            workspace hub SME, which coordinates rather than writes code, does not.
        summoned: The issues the SME was summoned to by delegation, assignment or
            @mention, or asked to sign off or advise on this turn. Its tracker tools may
            touch them as well as its tracker scope.
        readable: The issues the SME may read and comment on this turn but not otherwise
            change, such as the one named by a delegation it is answering. Its scope,
            summons or another grant may still let it change them.
        area_projects: The tracker projects the workspace hub SME may route an issue
            into: those of the project scopes working each area's teams. With None, every
            project a manifest scope reports to. Unused by any other SME.
        tickets: The issues the turn's wake concerns. A call that names a repository
            the GitHub App cannot reach, and no issue of its own, is reported on the first.
        app_slug: The GitHub App's slug, named in what a missing-access report asks
            for, or None when it is not known.
        ledger: Where an issue the SME creates is recorded as summoned to it, so it may
            keep working the issue in later turns. With None, only for this turn.
        notifier: How the SME escalates to the owner. With None, through the tracker,
            filing human actions in the manifest's human-action queue and taking answers
            only from its answerers.
        exhausted_repairs: The pull requests, by repository (case-folded) and number,
            whose capped repairs passed the repair attempt cap, with the attempts so far.
            Pushing to one or rebasing it is refused, so the SME escalates instead.
        escalated_repairs: The pull requests among `exhausted_repairs` that an earlier
            turn already passed the cap on, and so already escalated. Their refusals say
            not to escalate again.
        merges: Where deferred merges wait for their blockers and where repositories whose
            merging stopped are recorded. With None, a deferral is only reported and
            nothing stops merging.
        wakes: Durably hands the SMEs woken by a merge their events, before the waits
            that asked for them are dropped. With None, they go out with the turn's
            requests, which a crash before the turn ends loses.
        constraints: The cross-area constraints a merge is judged against, which the
            workspace hub SME records and lifts. With None, no constraint holds and the hub
            gets no constraint tools.
        watches: Where the SME keeps its interest watches. With None, it gets no watch
            tools and is consulted on nothing.
        delegation: What `delegate` hands requests to other SMEs through and waits for
            their answers by. With None, the SME gets no `delegate` tool.
        planning: Where the planning tools may search, move, file, create and edit. With
            None, the teams the manifest's opted-in team scopes name, with no project
            marked `omni:off`. When it reaches no team, the SME gets no planning tools.
    """

    agent_id: AgentId
    autonomy: Autonomy
    tracker: Tracker
    manifest: Manifest
    repos: Mapping[str, RepoAccess] = field(default_factory=dict[str, RepoAccess])
    verifier: Verifier | None = None
    tracker_scope: Scope | None = None
    redactor: Redactor = field(default_factory=Redactor)
    code_tools: bool | None = None
    summoned: frozenset[IssueKey] = frozenset()
    readable: frozenset[IssueKey] = frozenset()
    area_projects: frozenset[str] | None = None
    tickets: tuple[IssueKey, ...] = ()
    app_slug: str | None = None
    ledger: SummonsLedger | None = None
    notifier: Notifier | None = None
    exhausted_repairs: Mapping[tuple[str, int], int] = field(
        default_factory=dict[tuple[str, int], int]
    )
    escalated_repairs: frozenset[tuple[str, int]] = frozenset()
    merges: MergeLedger | None = None
    wakes: WakeSink | None = None
    constraints: ConstraintStore | None = None
    watches: WatchStore | None = None
    delegation: Delegation | None = None
    planning: PlanningPolicy | None = None

    @property
    def planning_policy(self) -> PlanningPolicy:
        """The planning policy the planning tools are gated by."""
        if self.planning is not None:
            return self.planning
        return PlanningPolicy.for_manifest(self.manifest)

    @property
    def coordinates(self) -> bool:
        """Whether the SME coordinates other SMEs: an initiative's or the workspace hub."""
        tracker = sme_tracker(self.agent_id)
        return tracker is not None and tracker.kind in COORDINATING_KINDS

    @property
    def hub(self) -> bool:
        """Whether the SME is the workspace hub, which routes work between areas."""
        tracker = sme_tracker(self.agent_id)
        return tracker is not None and tracker.kind is TrackerScopeKind.WORKSPACE

    @property
    def route_projects(self) -> frozenset[str]:
        """The projects `route_issue` may move an issue into.

        The hub's area projects; an initiative SME's child projects; none for others.
        """
        if self.hub:
            if self.area_projects is not None:
                return self.area_projects
            return frozenset(
                scope.tracker.id
                for scope in self.manifest.scopes
                if scope.tracker.kind is TrackerScopeKind.PROJECT
            )
        scope = self.issue_scope
        return scope.project_ids if self.coordinates and scope is not None else frozenset()

    @property
    def writes_code(self) -> bool:
        """Whether the SME gets the code-writing and pull-request-changing tools."""
        return not self.coordinates if self.code_tools is None else self.code_tools

    @property
    def issue_scope(self) -> Scope | None:
        """The issues the SME's tracker tools may touch, or None for none at all."""
        if self.tracker_scope is not None:
            return self.tracker_scope
        projects = frozenset(
            scope.tracker.id
            for scope in caller_scopes(self.manifest, self.agent_id)
            if scope.tracker.kind is TrackerScopeKind.PROJECT
        )
        return Scope(project_ids=projects) if projects else None

    @property
    def document_scope(self) -> frozenset[str]:
        """The projects and initiatives whose documents the SME may read."""
        own = {scope.tracker.id for scope in caller_scopes(self.manifest, self.agent_id)}
        issues = self.issue_scope
        return frozenset(own | (issues.project_ids if issues is not None else set()))

    @property
    def own_team(self) -> str | None:
        """The tracker team a team hub SME's scope covers, or None for any other SME."""
        tracker = sme_tracker(self.agent_id)
        if tracker is None or tracker.kind is not TrackerScopeKind.TEAM:
            return None
        return tracker.id

    def reaches_issue(self, issue: Issue) -> bool:
        """Tell whether an issue lies in the SME's tracker scope, as its scope kind sets it.

        The workspace hub reaches every issue, a team hub every issue of its team as well
        as its routed scope, and any other SME only `issue_scope`. The kind comes from the
        SME's agent ID, so no config the SME edits can widen it.

        Args:
            issue: The issue.

        Returns:
            True if the SME's tracker tools may touch the issue.
        """
        if self.hub:
            return True
        team = self.own_team
        if team is not None and issue.team_key.casefold() == team.casefold():
            return True
        scope = self.issue_scope
        return scope is not None and scope.contains(issue)

    async def reaches_project(self, project_id: str) -> bool:
        """Tell whether a project lies in the SME's tracker scope, as its scope kind sets it.

        The workspace hub reaches every project, a team hub every project its team is on
        as well as its routed projects, and any other SME only `issue_scope`'s projects.

        Args:
            project_id: The project's ID.

        Returns:
            True if the SME may file issues in the project and read its documents.
        """
        if self.hub:
            return True
        scope = self.issue_scope
        if scope is not None and project_id in scope.project_ids:
            return True
        team = self.own_team
        if team is None:
            return False
        key = team.casefold()
        return any(
            project.project_id == project_id
            and any(other.casefold() == key for other in project.team_keys)
            for project in await self.tracker.list_projects()
        )

    async def reaches_documents(self, project_id: str) -> bool:
        """Tell whether the SME may read a project's or initiative's documents.

        Args:
            project_id: The project or initiative ID.

        Returns:
            True if it is in `document_scope` or `reaches_project` reaches it.
        """
        return project_id in self.document_scope or await self.reaches_project(project_id)

    @property
    def rewake_floor(self) -> timedelta:
        """The soonest a re-wake the SME asks for may run, as the traffic shaper holds it.

        The strictest `min_rewake_delay` of the SME's own scopes, or the default policy's
        when it serves none, matching how the shaper combines them.
        """
        scopes = caller_scopes(self.manifest, self.agent_id)
        return combined_policy(scope.traffic for scope in scopes).min_rewake_delay

    @property
    def shadowed(self) -> bool:
        """Whether the SME's writes are recorded instead of performed."""
        return self.autonomy is Autonomy.SHADOW

    def allows(self, required: Autonomy) -> bool:
        """Tell whether the SME's autonomy reaches a level.

        A shadow SME reaches as far as `SHADOW_REACH`, since its writes are only recorded.

        Args:
            required: The least autonomy an action needs.

        Returns:
            True if the SME's autonomy is at least `required`.
        """
        reach = SHADOW_REACH if self.shadowed else self.autonomy
        return AUTONOMY_ORDER.index(reach) >= AUTONOMY_ORDER.index(required)

    def repo(self, name: str) -> RepoAccess:
        """Look up a repository the SME may work in.

        Args:
            name: The repository as `owner/name`, matched case-insensitively.

        Returns:
            The repository's access.

        Raises:
            KeyError: If the SME has no access to the repository.
        """
        target = name.casefold()
        for key, access in self.repos.items():
            if key.casefold() == target:
                return access
        raise KeyError(name)
