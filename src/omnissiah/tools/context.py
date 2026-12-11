"""What an SME's tools act through: its tracker, its repositories and its autonomy.

The tool layer holds every credential. The model sees only what the tools render from
domain models, never a token, a remote URL with credentials or a client object.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

from omnissiah.core.interfaces import Forge
from omnissiah.core.manifest import Autonomy, TrackerScopeKind
from omnissiah.core.models import MergeMethod, Scope
from omnissiah.core.registry import AUTONOMY_ORDER, sme_tracker
from omnissiah.core.traffic import combined_policy
from omnissiah.observability.redaction import Redactor
from omnissiah.tools.ownership import caller_scopes

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import timedelta
    from pathlib import Path

    from omnissiah.core.interfaces import Notifier, Tracker, Verifier
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import Actor, AgentId, IssueKey, PullRequest, Review
    from omnissiah.core.subagents import SubagentPool
    from omnissiah.core.summons import SummonsLedger

type ReviewVerdict = Literal["COMMENT", "APPROVE", "REQUEST_CHANGES"]

SHADOW_REACH = Autonomy.PROPOSE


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


class BranchWorkspace(Protocol):
    """Local git work for one repository, holding the push credential itself."""

    async def create_worktree(self, path: Path, branch: str, *, base: str | None = None) -> Path:
        """Check out a new branch in its own worktree, cut from the base branch.

        Args:
            path: Where to create the worktree.
            branch: The new branch's name.
            base: The branch to cut from, or None for the repository's base.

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
        merge_method: How the repository merges a pull request that is not a release.
        release_heads: The branches a release pull request comes from, such as
            `staging` into `main`. A release always merges with a merge commit, so the
            branches it joins keep a shared history.
    """

    forge: ReviewingForge
    identity: Actor
    workspace: BranchWorkspace
    worktrees: Path
    required_checks: frozenset[str] = frozenset()
    subagents: SubagentPool | None = None
    merge_method: MergeMethod = MergeMethod.SQUASH
    release_heads: frozenset[str] = frozenset({"staging"})

    def merge_method_for(self, pull_request: PullRequest) -> MergeMethod:
        """Choose how to merge a pull request by the repository's convention.

        Args:
            pull_request: The pull request.

        Returns:
            A merge commit for a release pull request, otherwise `merge_method`.
        """
        if pull_request.head_ref in self.release_heads:
            return MergeMethod.MERGE
        return self.merge_method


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
            project scopes in the manifest; an initiative SME then reaches no issue.
        redactor: The secret values the process holds. They are masked, with the secret
            shapes, from every write's arguments and every refusal or failure message.
        code_tools: Whether the SME gets the tools that write code or change a pull
            request's state: branches, pushes, subagents, opening, readying, review
            requests and merges. With None, a project SME gets them and an initiative SME,
            which coordinates rather than writes code, does not.
        summoned: The issues the SME was summoned to by delegation, assignment or
            @mention. Its tracker tools may touch them as well as its tracker scope.
        tickets: The issues the turn's wake concerns. A call that names a repository
            the GitHub App cannot reach, and no issue of its own, is reported on the first.
        app_slug: The GitHub App's slug, named in what a missing-access report asks
            for, or None when it is not known.
        ledger: Where an issue the SME creates is recorded as summoned to it, so it may
            keep working the issue in later turns. With None, only for this turn.
        notifier: How the SME escalates to the owner. With None, through the tracker,
            filing human actions in the manifest's human-action queue and taking answers
            only from its answerers.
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
    tickets: tuple[IssueKey, ...] = ()
    app_slug: str | None = None
    ledger: SummonsLedger | None = None
    notifier: Notifier | None = None

    @property
    def coordinates(self) -> bool:
        """Whether the SME stands for a tracker initiative and coordinates its projects."""
        tracker = sme_tracker(self.agent_id)
        return tracker is not None and tracker.kind is TrackerScopeKind.INITIATIVE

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
