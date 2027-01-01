"""The lifecycle of the git worktrees an SME's subagents work in.

Every subagent gets its own worktree and branch, cut from a base branch. A
`WorktreeManager` owns one SME's worktrees: it creates them under
`<root>/<agent id>/<name>` on the branch `<prefix><agent id>/<name>`, tracks the live
ones, and cleans each up once its work is merged or abandoned. A crash leaves worktrees
nobody tracks, so `sweep_orphans` removes them when the SME starts again.

The manager does no git I/O itself. A `WorktreeBackend`, implemented outside core,
does it.
"""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence
    from pathlib import Path

    from omnissiah.core.models import AgentId

DEFAULT_BRANCH_PREFIX = "omnissiah/"

_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def validate_name(name: str) -> str:
    """Check that a name can name a worktree and its branch.

    Args:
        name: The name.

    Returns:
        The name, unchanged.

    Raises:
        ValueError: If it is not lowercase letters, digits and hyphens, at most 63
            characters, starting with a letter or digit.
    """
    if not _NAME.fullmatch(name):
        msg = f"invalid worktree name {name!r}"
        raise ValueError(msg)
    return name


class WorktreeOutcome(StrEnum):
    """How a worktree's work ended.

    Attributes:
        MERGED: The work landed, so the worktree and its local branch both go.
        ABANDONED: The work stopped, so the worktree goes and the branch stays, keeping
            what was committed recoverable.
    """

    MERGED = "merged"
    ABANDONED = "abandoned"


class WorktreeExistsError(ValueError):
    """A worktree was asked for under a name the manager already tracks."""


class UnknownWorktreeError(KeyError):
    """A worktree was named that the manager does not track."""


@dataclass(frozen=True, slots=True)
class WorktreeEntry:
    """A worktree as git lists it.

    Attributes:
        path: The worktree's directory.
        branch: The branch checked out in it, or None when its HEAD is detached.
    """

    path: Path
    branch: str | None


@dataclass(frozen=True, slots=True)
class Worktree:
    """A worktree the manager created and tracks.

    Attributes:
        owner: The SME whose subagent works in it.
        name: Its name, unique among the owner's live worktrees.
        path: Its directory.
        branch: Its branch.
        base: The branch it was cut from, or None for the repository's default base.
    """

    owner: AgentId
    name: str
    path: Path
    branch: str
    base: str | None


class WorktreeBackend(Protocol):
    """Git operations on the worktrees of one shared clone."""

    async def create_worktree(self, path: Path, branch: str, *, base: str | None = None) -> Path:
        """Check out a branch in its own worktree, cut from a base branch if it is new.

        A branch that already exists, such as one a finished subagent kept, is
        continued with its commits rather than cut afresh.

        Args:
            path: Where to create the worktree.
            branch: The branch's name.
            base: The branch to cut a new branch from, or None for the repository's
                default base.

        Returns:
            The worktree's path.
        """
        ...

    async def remove_worktree(self, path: Path) -> None:
        """Delete a worktree and anything uncommitted in it.

        Args:
            path: The worktree.
        """
        ...

    async def list_worktrees(self) -> Sequence[WorktreeEntry]:
        """List the clone's worktrees, the main checkout included.

        Returns:
            The worktrees.
        """
        ...

    async def delete_branch(self, branch: str) -> None:
        """Delete a local branch, merged or not.

        Args:
            branch: The branch.
        """
        ...

    async def prune_worktrees(self) -> None:
        """Forget worktrees whose directories no longer exist."""
        ...


class WorktreeManager:
    """Create, track and clean up one SME's worktrees."""

    def __init__(
        self,
        backend: WorktreeBackend,
        *,
        root: Path,
        owner: AgentId,
        branch_prefix: str = DEFAULT_BRANCH_PREFIX,
    ) -> None:
        """Configure the manager.

        Args:
            backend: Does the git work.
            root: The directory every SME's worktrees live under. Give an absolute,
                resolved path, since git lists worktrees that way.
            owner: The SME whose worktrees these are.
            branch_prefix: Prepended to `<owner>/<name>` to form each branch name.
        """
        self._backend = backend
        self._home = root / owner
        self._owner = owner
        self._prefix = branch_prefix
        self._live: dict[str, Worktree] = {}
        self._lock = asyncio.Lock()

    @property
    def active(self) -> Sequence[Worktree]:
        """The worktrees currently tracked, in creation order."""
        return tuple(self._live.values())

    def get(self, name: str) -> Worktree:
        """Look up a tracked worktree.

        Args:
            name: The worktree's name.

        Returns:
            The worktree.

        Raises:
            UnknownWorktreeError: If no tracked worktree has that name.
        """
        try:
            return self._live[name]
        except KeyError:
            raise UnknownWorktreeError(name) from None

    async def create(self, name: str, *, base: str | None = None, reuse: bool = False) -> Worktree:
        """Create and track a worktree on its branch.

        Args:
            name: Its name: lowercase letters, digits and hyphens, at most 63
                characters, starting with a letter or digit.
            base: The branch to cut a new branch from, or None for the repository's
                default base.
            reuse: Whether to take over a tracked worktree of that name, as it is,
                instead of refusing it.

        Returns:
            The worktree.

        Raises:
            ValueError: If the name is malformed.
            WorktreeExistsError: If a tracked worktree already has that name and `reuse`
                is false.
        """
        validate_name(name)
        async with self._lock:
            if name in self._live:
                if reuse:
                    return self._live[name]
                msg = f"worktree {name!r} already exists"
                raise WorktreeExistsError(msg)
            worktree = Worktree(
                owner=self._owner,
                name=name,
                path=self._home / name,
                branch=f"{self._prefix}{self._owner}/{name}",
                base=base,
            )
            await self._backend.create_worktree(worktree.path, worktree.branch, base=base)
            self._live[name] = worktree
            return worktree

    async def release(self, name: str, outcome: WorktreeOutcome) -> Worktree:
        """Remove a worktree and stop tracking it.

        Args:
            name: The worktree's name.
            outcome: How its work ended, which decides whether its branch goes too.

        Returns:
            The worktree that was released.

        Raises:
            UnknownWorktreeError: If no tracked worktree has that name.
        """
        async with self._lock:
            worktree = self.get(name)
            await self._backend.remove_worktree(worktree.path)
            del self._live[name]
            if outcome is WorktreeOutcome.MERGED:
                await self._backend.delete_branch(worktree.branch)
            return worktree

    @asynccontextmanager
    async def lease(
        self, name: str, *, base: str | None = None, reuse: bool = False
    ) -> AsyncGenerator[Worktree]:
        """Create a worktree that is abandoned if the block using it raises.

        A block that finishes normally leaves the worktree tracked, since its work
        usually waits on review before `release` marks it merged.

        Args:
            name: The worktree's name, as for `create`.
            base: The branch to cut from, as for `create`.
            reuse: Whether to take over a tracked worktree of that name, as for `create`.

        Yields:
            The worktree.
        """
        worktree = await self.create(name, base=base, reuse=reuse)
        try:
            yield worktree
        except BaseException:
            if name in self._live:
                await self.release(name, WorktreeOutcome.ABANDONED)
            raise

    async def sweep_orphans(self) -> Sequence[Path]:
        """Remove this SME's worktrees that the manager does not track.

        Run it on startup: a crash leaves the previous run's worktrees on disk and
        registered with git. Worktrees outside this SME's directory are left alone, and
        orphans' branches are kept, as for an abandoned worktree.

        Returns:
            The orphaned worktrees removed.
        """
        async with self._lock:
            await self._backend.prune_worktrees()
            tracked = {worktree.path for worktree in self._live.values()}
            orphans = [
                entry.path
                for entry in await self._backend.list_worktrees()
                if entry.path.is_relative_to(self._home) and entry.path not in tracked
            ]
            for path in orphans:
                await self._backend.remove_worktree(path)
            return tuple(orphans)
