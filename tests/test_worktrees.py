"""Tests for `WorktreeManager` over the in-memory worktree backend."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnissiah.core import AgentId
from omnissiah.core.worktrees import (
    UnknownWorktreeError,
    WorktreeBackend,
    WorktreeExistsError,
    WorktreeManager,
    WorktreeOutcome,
)
from tests.fakes import InMemoryWorktreeBackend

pytestmark = [pytest.mark.anyio, pytest.mark.component]

ROOT = Path("/work/worktrees")
SME = AgentId("project-1")


class BoomError(Exception):
    """Raised by a test to stand in for a crashing subagent."""


def _manager(backend: InMemoryWorktreeBackend, owner: AgentId = SME) -> WorktreeManager:
    """Build a manager over the fake backend.

    Args:
        backend: The fake backend.
        owner: The SME the manager works for.

    Returns:
        The manager.
    """
    return WorktreeManager(backend, root=ROOT, owner=owner)


def test_fake_satisfies_the_protocol() -> None:
    """Pyright checks the fake against `WorktreeBackend` through this annotation."""
    backend: WorktreeBackend = InMemoryWorktreeBackend(Path("/work/clone"))
    assert backend is not None


async def test_create_lays_out_the_path_and_branch_per_sme() -> None:
    """A worktree lives under the SME's directory, on a branch named for both."""
    backend = InMemoryWorktreeBackend(Path("/work/clone"))
    manager = _manager(backend)

    worktree = await manager.create("omni-19", base="staging")

    assert worktree.path == ROOT / "project-1" / "omni-19"
    assert worktree.branch == "omnissiah/project-1/omni-19"
    assert backend.worktrees == {worktree.path: worktree.branch}
    assert backend.branches == {worktree.branch: "staging"}
    assert manager.active == (worktree,)
    assert manager.get("omni-19") == worktree


async def test_create_refuses_a_duplicate_name() -> None:
    """Two live worktrees of one SME cannot share a name."""
    manager = _manager(InMemoryWorktreeBackend(Path("/work/clone")))
    await manager.create("omni-19")
    with pytest.raises(WorktreeExistsError):
        await manager.create("omni-19")


@pytest.mark.parametrize("name", ["", "Upper", "-lead", "has/slash", "dot.dot", "a" * 64])
async def test_create_refuses_a_malformed_name(name: str) -> None:
    """Names are lowercase slugs that are safe in a path and a branch."""
    backend = InMemoryWorktreeBackend(Path("/work/clone"))
    with pytest.raises(ValueError, match="invalid worktree name"):
        await _manager(backend).create(name)
    assert backend.worktrees == {}


async def test_release_merged_removes_the_worktree_and_branch() -> None:
    """Merged work leaves nothing behind locally."""
    backend = InMemoryWorktreeBackend(Path("/work/clone"))
    manager = _manager(backend)
    await manager.create("omni-19")

    released = await manager.release("omni-19", WorktreeOutcome.MERGED)

    assert released.name == "omni-19"
    assert backend.worktrees == {}
    assert backend.branches == {}
    assert manager.active == ()


async def test_release_abandoned_keeps_the_branch() -> None:
    """Abandoned work keeps its branch, so its commits stay recoverable."""
    backend = InMemoryWorktreeBackend(Path("/work/clone"))
    manager = _manager(backend)
    worktree = await manager.create("omni-19")

    await manager.release("omni-19", WorktreeOutcome.ABANDONED)

    assert backend.worktrees == {}
    assert list(backend.branches) == [worktree.branch]


async def test_release_of_an_unknown_name_raises() -> None:
    """Releasing a worktree the manager never made is an error."""
    manager = _manager(InMemoryWorktreeBackend(Path("/work/clone")))
    with pytest.raises(UnknownWorktreeError):
        await manager.release("nope", WorktreeOutcome.MERGED)


async def test_create_with_reuse_takes_over_a_tracked_worktree() -> None:
    """Reuse hands back the tracked worktree as it is, without touching git."""
    backend = InMemoryWorktreeBackend(Path("/work/clone"))
    manager = _manager(backend)
    kept = await manager.create("omni-19", base="staging")

    taken = await manager.create("omni-19", base="main", reuse=True)

    assert taken is kept
    assert backend.worktrees == {kept.path: kept.branch}
    assert backend.branches == {kept.branch: "staging"}


async def test_an_abandoned_name_continues_its_branch() -> None:
    """A worktree created again after abandonment checks out the branch it kept."""
    backend = InMemoryWorktreeBackend(Path("/work/clone"))
    manager = _manager(backend)
    first = await manager.create("omni-19", base="staging")
    await manager.release("omni-19", WorktreeOutcome.ABANDONED)

    again = await manager.create("omni-19", base="main")

    assert again.branch == first.branch
    assert backend.worktrees == {again.path: again.branch}
    assert backend.branches == {first.branch: "staging"}


async def test_a_released_name_can_be_reused_after_merge() -> None:
    """Once merged, the same name can be cut again."""
    manager = _manager(InMemoryWorktreeBackend(Path("/work/clone")))
    await manager.create("omni-19")
    await manager.release("omni-19", WorktreeOutcome.MERGED)
    assert (await manager.create("omni-19")).name == "omni-19"


async def _crash_in_lease(manager: WorktreeManager, *, release_first: bool) -> None:
    """Lease a worktree and raise inside the block, as a crashing subagent would.

    Args:
        manager: The manager to lease from.
        release_first: Whether the block releases its worktree as merged before raising.

    Raises:
        BoomError: Always.
    """
    async with manager.lease("omni-19"):
        if release_first:
            await manager.release("omni-19", WorktreeOutcome.MERGED)
        raise BoomError


async def test_lease_abandons_the_worktree_when_the_block_raises() -> None:
    """A crashing subagent's worktree is removed and its branch kept."""
    backend = InMemoryWorktreeBackend(Path("/work/clone"))
    manager = _manager(backend)

    with pytest.raises(BoomError):
        await _crash_in_lease(manager, release_first=False)

    assert backend.worktrees == {}
    assert list(backend.branches) == ["omnissiah/project-1/omni-19"]
    assert manager.active == ()


async def test_lease_keeps_the_worktree_when_the_block_finishes() -> None:
    """Finished work stays tracked until it is merged or abandoned."""
    manager = _manager(InMemoryWorktreeBackend(Path("/work/clone")))
    async with manager.lease("omni-19") as worktree:
        pass
    assert manager.active == (worktree,)


async def test_lease_tolerates_a_block_that_released_its_own_worktree() -> None:
    """A block that released before raising is not released twice."""
    backend = InMemoryWorktreeBackend(Path("/work/clone"))
    manager = _manager(backend)
    with pytest.raises(BoomError):
        await _crash_in_lease(manager, release_first=True)
    assert manager.active == ()
    assert backend.branches == {}


async def test_sweep_removes_only_this_smes_untracked_worktrees() -> None:
    """After a restart, the SME's leftovers go; live, foreign and main checkouts stay."""
    backend = InMemoryWorktreeBackend(Path("/work/clone"))
    crashed = _manager(backend)
    leftover = await crashed.create("leftover")
    other = await _manager(backend, AgentId("project-2")).create("theirs")
    outside = Path("/elsewhere/manual")
    await backend.create_worktree(outside, "manual")

    restarted = _manager(backend)
    live = await restarted.create("live")
    swept = await restarted.sweep_orphans()

    assert swept == (leftover.path,)
    assert set(backend.worktrees) == {other.path, outside, live.path}
    assert leftover.branch in backend.branches


async def test_sweep_prunes_worktrees_whose_directories_are_gone() -> None:
    """Git's records of deleted worktree directories are pruned before listing."""
    backend = InMemoryWorktreeBackend(Path("/work/clone"))
    gone = await _manager(backend).create("gone")
    backend.stale.add(gone.path)

    assert await _manager(backend).sweep_orphans() == ()
    assert backend.worktrees == {}
