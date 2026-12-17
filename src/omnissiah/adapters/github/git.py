"""Local git work as the GitHub App: clone, fetch, worktrees, commits and pushes.

An agent works in a worktree of a shared clone, on a new branch cut from the
repository's base: `staging` when the remote has it, otherwise the remote's default
branch, or on an existing branch of its own checked out again to repair it. Commits carry
the App's bot identity, and pushes go only to the agent's own branch, never to a
protected one. A rebased branch replaces the remote's only with a lease on the commit the
agent last saw there.

The installation token reaches git only through `GIT_CONFIG_*` environment variables
that set an HTTP Authorization header for that one command. It is never written to a
remote URL, a config file or a command line, so it cannot leak through `.git/config`,
`ps` argument lists or git's own error messages. The header is scoped to the remote's
host, so no other URL ever receives it.

Agents can write anything inside their worktree, including its `.git` link file and
nested repositories, so nothing there is trusted. Every command on a worktree names its
git directory and work tree explicitly, resolved from the shared clone's own worktree
records, and refuses to run when the worktree's `.git` no longer points back at them.
Every command disables the config-driven ways git runs programs (fsmonitor, hooks,
submodule recursion) and every transport but the remote's own, and a push goes to the
remote URL the workspace was built with, never to a remote named in config.

Git reads neither the operator's global nor the system config, so a host's
`url.*.insteadOf` rewrite, signing setting or credential helper cannot change what a
command does: everything Omnissiah needs is set on the command itself.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Self
from urllib.parse import urlsplit

from omnissiah.adapters.github.permissions import narrowed
from omnissiah.core.models import RebaseOutcome
from omnissiah.core.worktrees import WorktreeEntry

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from omnissiah.adapters.github.auth import GitHubAppAuth, PermissionLevel, RepoRef
    from omnissiah.core.models import Secret

type TokenSource = Callable[[], Awaitable[Secret]]

PREFERRED_BASES = ("staging",)
PROTECTED_BRANCHES = frozenset({"main", "master", "staging"})
GIT_PERMISSIONS: Mapping[str, PermissionLevel] = narrowed(contents="write")

_SCRUBBED_VARIABLES = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
    }
)
_SCRUBBED_PREFIX = "GIT_CONFIG"
_ISOLATED_CONFIG = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

_GITDIR_PREFIX = "gitdir: "


class GitCommandError(Exception):
    """A git command exited non-zero.

    Attributes:
        returncode: Git's exit status.
        stderr: What git wrote to standard error.
    """

    def __init__(self, args: Sequence[str], returncode: int, stderr: str) -> None:
        """Describe the failure.

        Args:
            args: The git arguments, which never contain a credential.
            returncode: Git's exit status.
            stderr: What git wrote to standard error.
        """
        super().__init__(f"git {' '.join(args)} exited {returncode}: {stderr.strip()}")
        self.returncode = returncode
        self.stderr = stderr


class NothingToCommitError(ValueError):
    """A commit was asked for in a worktree with no changes."""


class UntrustedWorktreeError(PermissionError):
    """A worktree is not one of the clone's, or its `.git` was redirected."""


class BranchInUseError(ValueError):
    """A branch is checked out in a live worktree, so another cannot check it out.

    Attributes:
        branch: The branch.
        worktree: The worktree that has it checked out.
    """

    def __init__(self, branch: str, worktree: Path) -> None:
        """Name the branch and the worktree holding it.

        Args:
            branch: The branch.
            worktree: The worktree that has it checked out.
        """
        super().__init__(
            f"branch {branch!r} is already checked out in the worktree at {worktree}; "
            "finish or remove that worktree first"
        )
        self.branch = branch
        self.worktree = worktree


@dataclass(frozen=True, slots=True)
class GitIdentity:
    """The author and committer of the commits an agent makes.

    Attributes:
        name: The git author name.
        email: The git author email.
    """

    name: str
    email: str

    @classmethod
    def for_app(cls, slug: str, bot_user_id: int) -> Self:
        """Build the identity GitHub attributes to an App's bot user.

        Args:
            slug: The App's slug, such as `omnissiah`.
            bot_user_id: The user ID of the App's `<slug>[bot]` account.

        Returns:
            The identity, with GitHub's noreply address for the bot.
        """
        login = f"{slug}[bot]"
        return cls(login, f"{bot_user_id}+{login}@users.noreply.github.com")


class GitWorkspace:
    """A local clone of one repository, and the worktrees cut from it."""

    def __init__(
        self,
        clone_dir: Path,
        *,
        remote_url: str,
        token: TokenSource,
        identity: GitIdentity,
    ) -> None:
        """Configure the workspace.

        Args:
            clone_dir: Where the shared clone lives, created on the first `sync`.
            remote_url: The repository's URL, without credentials.
            token: Returns a current token for the repository, called before each
                fetch, clone or push.
            identity: Who commits.

        Raises:
            FileNotFoundError: If git is not on the PATH.
        """
        git = shutil.which("git")
        if git is None:
            msg = "git is not installed"
            raise FileNotFoundError(msg)
        self.clone_dir = clone_dir
        self._git = git
        self._remote_url = remote_url
        self._hardening = _hardening(remote_url)
        self._token = token
        self._identity = identity

    @classmethod
    def for_github(
        cls,
        repo: RepoRef,
        clone_dir: Path,
        app: GitHubAppAuth,
        identity: GitIdentity,
    ) -> Self:
        """Build a workspace that authenticates to github.com as the App.

        Args:
            repo: The repository.
            clone_dir: Where the shared clone lives.
            app: The App whose repo-scoped installation tokens authenticate git.
            identity: Who commits, normally `GitIdentity.for_app`.

        Returns:
            The workspace.
        """

        async def token() -> Secret:
            """Mint or reuse the repository's installation token.

            Returns:
                The token.
            """
            return (await app.installation_token(repo, permissions=GIT_PERMISSIONS)).token

        return cls(
            clone_dir,
            remote_url=f"https://github.com/{repo.full_name}.git",
            token=token,
            identity=identity,
        )

    async def sync(self) -> None:
        """Clone the repository on first use, and fetch from it afterwards.

        Raises:
            GitCommandError: If git fails.
        """
        if (self.clone_dir / ".git").exists():
            await self._run(("fetch", "--prune", "origin"), cwd=self.clone_dir, network=True)
            return
        self.clone_dir.parent.mkdir(parents=True, exist_ok=True)
        await self._run(
            ("clone", "--", self._remote_url, str(self.clone_dir)),
            cwd=self.clone_dir.parent,
            network=True,
        )

    async def base_branch(self) -> str:
        """Pick the branch new work is cut from.

        A preferred base the default branch has moved past is retired: it is an ancestor
        of the default branch, which carries commits of its own beyond it, not only the
        merges that promote it. A repository that left its staging branch behind when it
        stopped using one cuts from its default branch instead.

        Returns:
            `staging` if the remote has it and it is not retired, otherwise the remote's
            default branch.

        Raises:
            GitCommandError: If git fails or the remote has no default branch.
        """
        for candidate in PREFERRED_BASES:
            if await self._has_ref(f"refs/remotes/origin/{candidate}") and not await self._retired(
                candidate
            ):
                return candidate
        return await self._default_branch()

    async def _default_branch(self) -> str:
        """Read the remote's default branch.

        Returns:
            The branch `origin/HEAD` points at, without the remote's prefix.

        Raises:
            GitCommandError: If git fails or the remote has no default branch.
        """
        head = await self._run(
            ("symbolic-ref", "--short", "refs/remotes/origin/HEAD"), cwd=self.clone_dir
        )
        return head.removeprefix("origin/")

    async def _retired(self, candidate: str) -> bool:
        """Tell whether the default branch has moved past a preferred base for good.

        Args:
            candidate: The preferred base.

        Returns:
            True when the candidate is an ancestor of the default branch and the default
            branch has a commit beyond it that is not a merge; False when it is not, or
            the clone does not know the remote's default branch.

        Raises:
            GitCommandError: If git fails other than to answer that it is no ancestor.
        """
        try:
            default = await self._default_branch()
        except GitCommandError:
            return False
        if default == candidate:
            return False
        try:
            await self._run(
                ("merge-base", "--is-ancestor", f"origin/{candidate}", f"origin/{default}"),
                cwd=self.clone_dir,
            )
        except GitCommandError as error:
            if error.returncode == 1:
                return False
            raise
        beyond = await self._run(
            (
                "rev-list",
                "--no-merges",
                "--max-count=1",
                f"origin/{candidate}..origin/{default}",
            ),
            cwd=self.clone_dir,
        )
        return bool(beyond)

    async def create_worktree(self, path: Path, branch: str, *, base: str | None = None) -> Path:
        """Check out a branch in its own worktree, cutting it from the base branch if new.

        A branch the clone already has, such as one a retried subagent's earlier run
        left behind, is checked out again rather than cut afresh, and `base` is ignored.
        When the remote has the branch, the local one is reset to the remote's commit,
        so the retry continues from what was pushed; otherwise it is checked out as it
        is. A worktree whose directory is gone is pruned so it no longer holds the
        branch. The branch tracks nothing, so a bare `git push` cannot reach the base.

        Args:
            path: Where to create the worktree.
            branch: The branch's name.
            base: The branch to cut a new branch from, or None for `base_branch()`.

        Returns:
            The worktree's path.

        Raises:
            ValueError: If the branch name is invalid or protected.
            BranchInUseError: If a live worktree has the branch checked out.
            GitCommandError: If git fails.
        """
        await self._check_branch(branch)
        if not await self._has_ref(f"refs/heads/{branch}"):
            start = base or await self.base_branch()
            await self._run(
                ("worktree", "add", "--no-track", "-b", branch, str(path), f"origin/{start}"),
                cwd=self.clone_dir,
            )
            return path
        await self._free_branch(branch)
        add: tuple[str, ...]
        if await self._has_ref(f"refs/remotes/origin/{branch}"):
            add = ("worktree", "add", "--no-track", "-B", branch, str(path), f"origin/{branch}")
        else:
            add = ("worktree", "add", str(path), branch)
        await self._run(add, cwd=self.clone_dir)
        return path

    async def _free_branch(self, branch: str) -> None:
        """Make sure no worktree holds a branch, pruning ones whose directories are gone.

        Args:
            branch: The branch.

        Raises:
            BranchInUseError: If a live worktree still has the branch checked out.
            GitCommandError: If git fails.
        """
        if await self._holder(branch) is None:
            return
        await self.prune_worktrees()
        holder = await self._holder(branch)
        if holder is not None:
            raise BranchInUseError(branch, holder)

    async def _holder(self, branch: str) -> Path | None:
        """Find the worktree that has a branch checked out.

        Args:
            branch: The branch.

        Returns:
            The worktree's path as git lists it, or None if no worktree has it.

        Raises:
            GitCommandError: If git fails.
        """
        entries = await self.list_worktrees()
        return next((entry.path for entry in entries if entry.branch == branch), None)

    async def remove_worktree(self, path: Path) -> None:
        """Delete a worktree and anything uncommitted in it.

        Args:
            path: The worktree.

        Raises:
            GitCommandError: If git fails.
        """
        with contextlib.suppress(GitCommandError):
            await self._run(("worktree", "repair", str(path)), cwd=self.clone_dir)
        await self._run(("worktree", "remove", "--force", str(path)), cwd=self.clone_dir)

    async def list_worktrees(self) -> Sequence[WorktreeEntry]:
        """List the clone's worktrees, the main checkout included.

        Returns:
            Each worktree's path, as git resolved it, and its branch.

        Raises:
            GitCommandError: If git fails.
        """
        listing = await self._run(("worktree", "list", "--porcelain", "-z"), cwd=self.clone_dir)
        entries: list[WorktreeEntry] = []
        for record in listing.split("\0\0"):
            fields: dict[str, str] = {}
            for field in record.split("\0"):
                key, _, value = field.partition(" ")
                fields[key] = value
            if "worktree" in fields:
                branch = fields.get("branch")
                entries.append(
                    WorktreeEntry(
                        path=Path(fields["worktree"]),
                        branch=branch.removeprefix("refs/heads/") if branch else None,
                    )
                )
        return entries

    async def delete_branch(self, branch: str) -> None:
        """Delete a local branch, merged or not, leaving the remote's copy alone.

        Args:
            branch: The branch.

        Raises:
            ValueError: If the branch name is invalid or protected.
            GitCommandError: If git fails, such as when a worktree has it checked out.
        """
        await self._check_branch(branch)
        await self._run(("branch", "--delete", "--force", "--", branch), cwd=self.clone_dir)

    async def prune_worktrees(self) -> None:
        """Forget worktrees whose directories no longer exist.

        Raises:
            GitCommandError: If git fails.
        """
        await self._run(("worktree", "prune"), cwd=self.clone_dir)

    async def commit(self, worktree: Path, message: str) -> str:
        """Stage every change in a worktree and commit it as the App.

        Args:
            worktree: The worktree.
            message: The commit message.

        Returns:
            The new commit's SHA.

        Raises:
            NothingToCommitError: If the worktree has no changes.
            UntrustedWorktreeError: If the worktree's `.git` was redirected.
            GitCommandError: If git fails.
        """
        if not await self._run_in(worktree, ("status", "--porcelain", "--ignore-submodules=all")):
            msg = "nothing to commit"
            raise NothingToCommitError(msg)
        await self._run_in(worktree, ("add", "--all"))
        await self._run_in(
            worktree,
            ("-c", "commit.gpgsign=false", "commit", "--quiet", "--no-verify", "-m", message),
        )
        return await self._run_in(worktree, ("rev-parse", "HEAD"))

    async def push(self, worktree: Path, branch: str) -> None:
        """Push a worktree's HEAD to its branch on the workspace's own remote URL.

        Args:
            worktree: The worktree.
            branch: The remote branch to update.

        Raises:
            ValueError: If the branch name is invalid or protected.
            UntrustedWorktreeError: If the worktree's `.git` was redirected.
            GitCommandError: If git fails, such as on a non-fast-forward.
        """
        await self._check_branch(branch)
        await self._run_in(
            worktree,
            (
                "push",
                "--porcelain",
                "--no-recurse-submodules",
                "--",
                self._remote_url,
                f"HEAD:refs/heads/{branch}",
            ),
            network=True,
        )

    async def head(self, worktree: Path) -> str:
        """Read the commit checked out in a worktree.

        Args:
            worktree: The worktree.

        Returns:
            The SHA of the worktree's HEAD.

        Raises:
            UntrustedWorktreeError: If the worktree is not the clone's, or its `.git` was
                redirected.
            GitCommandError: If git fails.
        """
        return await self._run_in(worktree, ("rev-parse", "HEAD"))

    async def snapshot(self, worktree: Path, message: str) -> str:
        """Commit a worktree's uncommitted changes, if any, and read its HEAD.

        Args:
            worktree: The worktree.
            message: The commit message, used only if there is something to commit.

        Returns:
            The SHA of the worktree's HEAD afterward.

        Raises:
            UntrustedWorktreeError: If the worktree is not the clone's, or its `.git` was
                redirected.
            GitCommandError: If git fails.
        """
        with contextlib.suppress(NothingToCommitError):
            return await self.commit(worktree, message)
        return await self.head(worktree)

    async def changed_paths(self, worktree: Path, base: str | None = None) -> Sequence[str]:
        """List the files a worktree's HEAD changes since it forked from a base branch.

        Args:
            worktree: The worktree.
            base: The branch the changes merge into, or None for `base_branch()`.

        Returns:
            Repository-relative paths, each once, compared against the merge base with
            `origin/<base>`. A rename lists both its old and new path.

        Raises:
            UntrustedWorktreeError: If the worktree's `.git` was redirected.
            GitCommandError: If git fails, such as when the base branch is unknown.
        """
        target = base or await self.base_branch()
        listed = await self._run_in(
            worktree,
            (
                "diff",
                "--name-only",
                "--no-renames",
                "--ignore-submodules=all",
                "-z",
                f"origin/{target}...HEAD",
                "--",
            ),
        )
        return tuple(dict.fromkeys(path for path in listed.split("\0") if path))

    async def checkout_worktree(self, path: Path, branch: str) -> Path:
        """Check out an existing remote branch in its own worktree, at the remote's commit.

        The clone is fetched first. The local branch is reset to the remote's commit and
        tracks nothing, so a bare `git push` cannot reach anything else. A worktree that
        already exists at the path keeps any work in it: it is fast-forwarded to the
        remote's commit only when it is clean, not rebasing, and behind the remote.

        Args:
            path: Where to create the worktree.
            branch: The branch, which must already exist on the remote.

        Returns:
            The worktree's path.

        Raises:
            ValueError: If the branch name is invalid or protected, or the remote has no
                such branch.
            GitCommandError: If git fails.
        """
        await self._check_branch(branch)
        if await asyncio.to_thread(path.exists):
            await self.sync()
            await self._fast_forward(path, branch)
            return path
        await self.sync()
        if not await self._has_ref(f"refs/remotes/origin/{branch}"):
            msg = f"the remote has no branch {branch!r}"
            raise ValueError(msg)
        await self._run(
            ("worktree", "add", "--no-track", "-B", branch, str(path), f"origin/{branch}"),
            cwd=self.clone_dir,
        )
        return path

    async def attach_worktree(self, path: Path, branch: str, *, prefer: Path | None = None) -> Path:
        """Find a branch's trusted worktree, recreating it when the clone has lost it.

        `prefer`, then `path`, is used as it is when the clone has it as a trusted
        worktree. Otherwise the clone is fetched and pruned, and a live worktree under
        `path`'s parent directory that has the branch checked out, such as a finished
        subagent's, is reused. Failing that, a fresh worktree is made at `path`: on the
        branch, from `origin/<branch>`, or from the local branch when the remote lacks
        it or is behind it; or detached at that commit when a worktree elsewhere, such
        as another SME's, has the branch checked out. A detached worktree still pushes
        to the branch, since `push` pushes HEAD.

        Args:
            path: Where the branch's worktree lives, or is made.
            branch: The branch.
            prefer: A worktree to use first, such as a subagent's, if the clone has it.

        Returns:
            The worktree's path.

        Raises:
            ValueError: If the branch name is invalid or protected, or neither the clone
                nor the remote has the branch.
            UntrustedWorktreeError: If something that is not one of the clone's trusted
                worktrees is in the way at `path`.
            GitCommandError: If git fails.
        """
        await self._check_branch(branch)
        for candidate in (prefer, path):
            if candidate is not None and self._trusted(candidate):
                return candidate
        if await asyncio.to_thread(_occupied, path):
            msg = f"{path} is in the way: it is not a trusted worktree of {self.clone_dir}"
            raise UntrustedWorktreeError(msg)
        await self.sync()
        await self.prune_worktrees()
        holder = await self._holder(branch)
        if holder is not None and _within(holder, path.parent) and self._trusted(holder):
            return holder
        start = await self._start(branch)
        add: tuple[str, ...]
        if holder is not None:
            add = ("worktree", "add", "--detach", str(path), start or f"refs/heads/{branch}")
        elif start is None:
            add = ("worktree", "add", str(path), branch)
        else:
            add = ("worktree", "add", "--no-track", "-B", branch, str(path), start)
        await self._run(add, cwd=self.clone_dir)
        return path

    async def _start(self, branch: str) -> str | None:
        """Pick the commit a recreated worktree for an existing branch starts from.

        Args:
            branch: The branch.

        Returns:
            The remote's ref for the branch, or None to use the local branch as it is:
            when the remote lacks the branch, or has nothing the local branch lacks.

        Raises:
            ValueError: If neither the clone nor the remote has the branch.
        """
        remote = f"refs/remotes/origin/{branch}"
        local = f"refs/heads/{branch}"
        has_remote = await self._has_ref(remote)
        if not await self._has_ref(local):
            if has_remote:
                return remote
            msg = f"neither the clone nor the remote has a branch {branch!r}"
            raise ValueError(msg)
        if not has_remote or await self._contains(local, remote):
            return None
        return remote

    async def _contains(self, descendant: str, ancestor: str) -> bool:
        """Tell whether one commit has another in its history.

        Args:
            descendant: The later commit.
            ancestor: The commit that may be in its history.

        Returns:
            Whether `ancestor` is `descendant` or one of its ancestors.
        """
        try:
            await self._run(
                ("merge-base", "--is-ancestor", ancestor, descendant), cwd=self.clone_dir
            )
        except GitCommandError:
            return False
        return True

    def _trusted(self, worktree: Path) -> bool:
        """Tell whether a directory is one of the clone's worktrees, with its `.git` intact.

        Args:
            worktree: The directory.

        Returns:
            Whether `_location` accepts it.
        """
        try:
            self._location(worktree)
        except UntrustedWorktreeError:
            return False
        return True

    async def rebase(self, worktree: Path, onto: str) -> RebaseOutcome:
        """Fetch the remote and rebase a worktree's branch onto a remote branch.

        A rebase that stops on conflicts is left in progress, so they can be resolved in
        the worktree and the rebase continued or aborted.

        Args:
            worktree: The worktree.
            onto: The remote branch to rebase onto.

        Returns:
            The rebased HEAD, or the conflicted paths.

        Raises:
            ValueError: If the worktree has uncommitted changes or a rebase in progress.
            UntrustedWorktreeError: If the worktree's `.git` was redirected.
            GitCommandError: If git fails other than by stopping on conflicts.
        """
        if self._rebasing(worktree):
            msg = "a rebase is already in progress; continue or abort it"
            raise ValueError(msg)
        if await self._run_in(worktree, ("status", "--porcelain", "--ignore-submodules=all")):
            msg = "the worktree has uncommitted changes; commit or discard them first"
            raise ValueError(msg)
        await self.sync()
        started_from = await self.head(worktree)
        return await self._rebase_step(worktree, ("rebase", f"origin/{onto}"), started_from)

    async def continue_rebase(self, worktree: Path) -> RebaseOutcome:
        """Stage every change in a worktree and continue its stopped rebase.

        Args:
            worktree: The worktree.

        Returns:
            The rebased HEAD, or the paths the next commit leaves conflicted.

        Raises:
            ValueError: If no rebase is in progress.
            UntrustedWorktreeError: If the worktree's `.git` was redirected.
            GitCommandError: If git fails other than by stopping on conflicts.
        """
        if not self._rebasing(worktree):
            msg = "no rebase is in progress"
            raise ValueError(msg)
        started_from = self._rebase_origin(worktree)
        await self._run_in(worktree, ("add", "--all"))
        return await self._rebase_step(
            worktree, ("-c", "core.editor=true", "rebase", "--continue"), started_from
        )

    async def abort_rebase(self, worktree: Path) -> str:
        """Abandon a worktree's stopped rebase, back to the commit it started from.

        Args:
            worktree: The worktree.

        Returns:
            The SHA of the worktree's HEAD afterward.

        Raises:
            ValueError: If no rebase is in progress.
            UntrustedWorktreeError: If the worktree's `.git` was redirected.
            GitCommandError: If git fails.
        """
        if not self._rebasing(worktree):
            msg = "no rebase is in progress"
            raise ValueError(msg)
        await self._run_in(worktree, ("rebase", "--abort"))
        return await self.head(worktree)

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
            UntrustedWorktreeError: If the worktree's `.git` was redirected.
            GitCommandError: If git fails, such as when the lease no longer holds.
        """
        await self._check_branch(branch)
        await self._run_in(
            worktree,
            (
                "push",
                "--porcelain",
                "--no-recurse-submodules",
                f"--force-with-lease=refs/heads/{branch}:{expected_sha}",
                "--",
                self._remote_url,
                f"HEAD:refs/heads/{branch}",
            ),
            network=True,
        )

    async def _rebase_step(
        self, worktree: Path, args: Sequence[str], started_from: str
    ) -> RebaseOutcome:
        """Run one rebase command and read where it stopped.

        Args:
            worktree: The worktree.
            args: The rebase command.
            started_from: The commit the branch was at before the rebase began.

        Returns:
            The rebased HEAD, or the conflicted paths when it stopped on them.

        Raises:
            GitCommandError: If git fails other than by stopping on conflicts.
        """
        signed = ("-c", "commit.gpgsign=false", *args)
        try:
            await self._run_in(worktree, signed)
        except GitCommandError:
            if not self._rebasing(worktree):
                raise
            listed = await self._run_in(
                worktree, ("diff", "--name-only", "--diff-filter=U", "-z", "--")
            )
            return RebaseOutcome(
                sha=None,
                started_from=started_from,
                conflicts=tuple(dict.fromkeys(p for p in listed.split("\0") if p)),
            )
        return RebaseOutcome(sha=await self.head(worktree), started_from=started_from)

    def _rebasing(self, worktree: Path) -> bool:
        """Tell whether a worktree has a rebase in progress.

        Args:
            worktree: The worktree.

        Returns:
            True while a rebase is stopped in it.

        Raises:
            UntrustedWorktreeError: If the worktree's `.git` was redirected.
        """
        git_dir = Path(self._location(worktree)[0].removeprefix("--git-dir="))
        return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()

    def _rebase_origin(self, worktree: Path) -> str:
        """Read the commit a worktree's stopped rebase started from.

        Args:
            worktree: The worktree.

        Returns:
            The branch's commit before the rebase began, as git recorded it.

        Raises:
            ValueError: If no rebase is in progress.
            UntrustedWorktreeError: If the worktree's `.git` was redirected.
        """
        git_dir = Path(self._location(worktree)[0].removeprefix("--git-dir="))
        for state in ("rebase-merge", "rebase-apply"):
            recorded = git_dir / state / "orig-head"
            if recorded.is_file():
                return recorded.read_text().strip()
        msg = "no rebase is in progress"
        raise ValueError(msg)

    async def _fast_forward(self, worktree: Path, branch: str) -> None:
        """Bring a clean worktree that is behind its remote branch up to the remote.

        A worktree with uncommitted changes, a rebase in progress, or commits the remote
        lacks is left alone.

        Args:
            worktree: The worktree.
            branch: Its remote branch.

        Raises:
            UntrustedWorktreeError: If the worktree's `.git` was redirected.
            GitCommandError: If git fails.
        """
        remote = f"refs/remotes/origin/{branch}"
        if (
            self._rebasing(worktree)
            or not await self._has_ref(remote)
            or await self._run_in(worktree, ("status", "--porcelain", "--ignore-submodules=all"))
        ):
            return
        try:
            await self._run_in(worktree, ("merge-base", "--is-ancestor", "HEAD", remote))
        except GitCommandError:
            return
        await self._run_in(worktree, ("merge", "--ff-only", "--quiet", remote))

    async def _check_branch(self, branch: str) -> None:
        """Refuse branch names git rejects, and branches agents must never write.

        Args:
            branch: The branch name.

        Raises:
            ValueError: If the name is invalid or protected.
        """
        if branch in PROTECTED_BRANCHES:
            msg = f"refusing to write the protected branch {branch!r}"
            raise ValueError(msg)
        try:
            await self._run(("check-ref-format", "--branch", branch), cwd=self.clone_dir)
        except GitCommandError:
            msg = f"invalid branch name {branch!r}"
            raise ValueError(msg) from None

    async def _has_ref(self, ref: str) -> bool:
        """Check whether the clone has a ref.

        Args:
            ref: The full ref name.

        Returns:
            Whether it exists.
        """
        try:
            await self._run(("rev-parse", "--verify", "--quiet", ref), cwd=self.clone_dir)
        except GitCommandError:
            return False
        return True

    def _location(self, worktree: Path) -> tuple[str, str]:
        """Name a worktree's git directory from the clone's records, not the worktree.

        Args:
            worktree: The worktree.

        Returns:
            The `--git-dir` and `--work-tree` options for it, the git directory being
            the worktree's administrative directory inside the shared clone.

        Raises:
            UntrustedWorktreeError: If the clone has no record of the worktree, or the
                worktree's `.git` is not a file pointing back at that record.
        """
        records = self.clone_dir / ".git" / "worktrees"
        target = worktree.resolve()
        git_dir = next(
            (
                admin
                for admin in (records.iterdir() if records.is_dir() else ())
                if _recorded_worktree(admin) == target
            ),
            None,
        )
        if git_dir is None:
            msg = f"{worktree} is not a worktree of {self.clone_dir}"
            raise UntrustedWorktreeError(msg)
        link = target / ".git"
        if link.is_symlink() or not link.is_file() or _linked_git_dir(link) != git_dir.resolve():
            msg = f"refusing {worktree}: its .git no longer points at {git_dir}"
            raise UntrustedWorktreeError(msg)
        return f"--git-dir={git_dir}", f"--work-tree={target}"

    async def _run_in(self, worktree: Path, args: Sequence[str], *, network: bool = False) -> str:
        """Run git on a worktree with its git directory and work tree named explicitly.

        Args:
            worktree: The worktree.
            args: The git arguments.
            network: Whether the command talks to the remote and needs the token.

        Returns:
            Standard output, without surrounding whitespace.

        Raises:
            UntrustedWorktreeError: If the worktree's `.git` was redirected.
            GitCommandError: If git exits non-zero.
        """
        location = self._location(worktree)
        return await self._run(args, cwd=worktree, network=network, location=location)

    async def _environment(self, *, network: bool) -> Mapping[str, str]:
        """Build git's environment: no user or system config, the App identity, and the token.

        Args:
            network: Whether the command talks to the remote.

        Returns:
            The environment.
        """
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in _SCRUBBED_VARIABLES and not k.startswith(_SCRUBBED_PREFIX)
        }
        env |= _ISOLATED_CONFIG | {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": self._identity.name,
            "GIT_AUTHOR_EMAIL": self._identity.email,
            "GIT_COMMITTER_NAME": self._identity.name,
            "GIT_COMMITTER_EMAIL": self._identity.email,
        }
        if network:
            token = await self._token()
            basic = base64.b64encode(f"x-access-token:{token.reveal()}".encode()).decode()
            env |= {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"http.{_header_scope(self._remote_url)}.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
            }
        return env

    async def _run(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        network: bool = False,
        location: Sequence[str] = (),
    ) -> str:
        """Run hardened git and return its trimmed standard output.

        Args:
            args: The git arguments.
            cwd: The directory to run in.
            network: Whether the command talks to the remote and needs the token.
            location: Options naming the git directory and work tree, if any.

        Returns:
            Standard output, without surrounding whitespace.

        Raises:
            GitCommandError: If git exits non-zero.
        """
        process = await asyncio.create_subprocess_exec(
            self._git,
            *self._hardening,
            *location,
            *args,
            cwd=cwd,
            env=await self._environment(network=network),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode != 0:
            raise GitCommandError(args, process.returncode or 1, stderr.decode(errors="replace"))
        return stdout.decode().strip()


def _transport(remote_url: str) -> str:
    """Name the git transport a remote URL uses.

    Args:
        remote_url: The remote's URL or local path.

    Returns:
        The URL's scheme, or `file` for a local path.
    """
    return urlsplit(remote_url).scheme if "://" in remote_url else "file"


def _header_scope(remote_url: str) -> str:
    """Pick the URL prefix git may send the token header to.

    Args:
        remote_url: The remote's URL or local path.

    Returns:
        The remote's scheme and host, such as `https://github.com/`, or the path
        itself for a local remote.
    """
    if "://" not in remote_url:
        return remote_url
    parts = urlsplit(remote_url)
    return f"{parts.scheme}://{parts.netloc}/"


def _hardening(remote_url: str) -> tuple[str, ...]:
    """Build the options that stop config from making git run programs or dial out.

    Args:
        remote_url: The remote's URL, whose transport stays the only one allowed.

    Returns:
        `-c` options for every git command.
    """
    settings = (
        "core.fsmonitor=false",
        "core.hooksPath=/dev/null",
        "submodule.recurse=false",
        "diff.ignoreSubmodules=all",
        "protocol.allow=never",
        f"protocol.{_transport(remote_url)}.allow=always",
    )
    return tuple(option for setting in settings for option in ("-c", setting))


def _occupied(path: Path) -> bool:
    """Tell whether anything, even a dangling symlink, is at a path.

    Args:
        path: The path.

    Returns:
        Whether something is there.
    """
    return path.exists() or path.is_symlink()


def _within(path: Path, directory: Path) -> bool:
    """Tell whether a path is inside a directory, comparing their resolved forms.

    Args:
        path: The path.
        directory: The directory.

    Returns:
        Whether it is.
    """
    return path.resolve().is_relative_to(directory.resolve())


def _recorded_worktree(admin: Path) -> Path | None:
    """Read which worktree a clone's worktree record belongs to.

    Args:
        admin: A directory under the clone's `.git/worktrees`.

    Returns:
        The worktree's resolved directory, or None if the record is unreadable.
    """
    try:
        recorded = Path((admin / "gitdir").read_text().strip())
    except OSError:
        return None
    if not recorded.is_absolute():
        recorded = admin / recorded
    return recorded.parent.resolve()


def _linked_git_dir(link: Path) -> Path | None:
    """Read the git directory a worktree's `.git` file points at.

    Args:
        link: The worktree's `.git` file.

    Returns:
        The resolved git directory, or None if the file is not a gitdir link.
    """
    content = link.read_text().strip()
    if not content.startswith(_GITDIR_PREFIX):
        return None
    pointed = Path(content.removeprefix(_GITDIR_PREFIX))
    if not pointed.is_absolute():
        pointed = link.parent / pointed
    return pointed.resolve()
