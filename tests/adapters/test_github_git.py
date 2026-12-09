"""Tests for `GitWorkspace` against a local bare repository standing in for GitHub."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest

from omnissiah.adapters.github import (
    GitCommandError,
    GitIdentity,
    GitWorkspace,
    NothingToCommitError,
)
from omnissiah.core.manifest import VerificationCheck
from omnissiah.core.models import AgentId, Secret
from omnissiah.core.subagents import SubagentPool, SubagentSpec, SubagentStatus
from omnissiah.core.worktrees import (
    Worktree,
    WorktreeBackend,
    WorktreeManager,
    WorktreeOutcome,
)
from tests.fakes import ScriptedSubagentSession, ScriptedVerifier

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.anyio, pytest.mark.component]

GIT = shutil.which("git") or "git"
MINTED = "ghs_gitinstallation"
APP = GitIdentity.for_app("omnissiah", 7)


@dataclass(frozen=True, slots=True)
class WritingLauncher:
    """A launcher whose subagents write one file in their worktree, without committing.

    Attributes:
        workspace: The workspace that commits.
    """

    workspace: GitWorkspace

    async def launch(self, spec: SubagentSpec, worktree: Worktree) -> ScriptedSubagentSession:
        """Write a file named for the subagent, then start its scripted session.

        Args:
            spec: The subagent's task.
            worktree: Its worktree.

        Returns:
            Its session.
        """
        (worktree.path / f"{spec.name}.txt").write_text(spec.prompt)
        session = ScriptedSubagentSession(spec.name, (), hold=False)
        await session.send(spec.prompt)
        return session


@dataclass(slots=True)
class CountingToken:
    """A token source that counts how often it is asked.

    Attributes:
        calls: How many times a token was requested.
    """

    calls: int = field(default=0)

    async def __call__(self) -> Secret:
        """Return the test token.

        Returns:
            The token.
        """
        self.calls += 1
        return Secret(MINTED)


def _git(cwd: Path, *args: str) -> str:
    """Run git synchronously as a test-only setup identity.

    Args:
        cwd: The directory to run in.
        *args: The git arguments.

    Returns:
        Standard output, trimmed.
    """
    identity = ("-c", "user.name=seed", "-c", "user.email=seed@example.invalid")
    result = subprocess.run(  # noqa: S603
        [GIT, *identity, "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _origin(tmp_path: Path, *, with_staging: bool) -> Path:
    """Create a bare origin with a `main` branch and, optionally, a `staging` branch.

    Args:
        tmp_path: The test's temporary directory.
        with_staging: Whether to add `staging`, one commit ahead of `main`.

    Returns:
        The bare repository's path.
    """
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    origin.mkdir()
    seed.mkdir()
    _git(origin, "init", "--quiet", "--bare", "--initial-branch=main")
    _git(seed, "init", "--quiet", "--initial-branch=main")
    (seed / "README").write_text("main\n")
    _git(seed, "add", "README")
    _git(seed, "commit", "--quiet", "-m", "main")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "--quiet", "origin", "main")
    if with_staging:
        _git(seed, "switch", "--quiet", "-c", "staging")
        (seed / "README").write_text("staging\n")
        _git(seed, "commit", "--quiet", "-am", "staging")
        _git(seed, "push", "--quiet", "origin", "staging")
    return origin


@dataclass(frozen=True, slots=True)
class Setup:
    """A workspace over a local origin.

    Attributes:
        origin: The bare origin repository.
        workspace: The workspace under test.
        token: The workspace's token source.
        tmp_path: The test's temporary directory.
    """

    origin: Path
    workspace: GitWorkspace
    token: CountingToken
    tmp_path: Path


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    """Make a workspace whose origin has `main` and `staging`.

    Args:
        tmp_path: The test's temporary directory.

    Returns:
        The setup.
    """
    origin = _origin(tmp_path, with_staging=True)
    token = CountingToken()
    workspace = GitWorkspace(
        tmp_path / "clones" / "omnissiah", remote_url=str(origin), token=token, identity=APP
    )
    return Setup(origin, workspace, token, tmp_path)


def test_app_identity_uses_the_bot_noreply_address() -> None:
    """The App identity is GitHub's bot login and noreply address."""
    assert GitIdentity("omnissiah[bot]", "7+omnissiah[bot]@users.noreply.github.com") == APP


async def test_sync_clones_then_fetches(setup: Setup) -> None:
    """The first sync clones, a later one fetches what landed since."""
    await setup.workspace.sync()
    clone = setup.workspace.clone_dir
    seed = setup.tmp_path / "seed"
    (seed / "README").write_text("newer\n")
    _git(seed, "commit", "--quiet", "-am", "newer")
    _git(seed, "push", "--quiet", "origin", "staging")

    await setup.workspace.sync()

    assert _git(clone, "rev-parse", "origin/staging") == _git(seed, "rev-parse", "HEAD")
    assert setup.token.calls == 2


async def test_clone_never_stores_the_token(setup: Setup) -> None:
    """The token is in neither the clone's config nor its remote URL."""
    await setup.workspace.sync()
    config = (setup.workspace.clone_dir / ".git" / "config").read_text()
    assert MINTED not in config
    assert base64.b64encode(f"x-access-token:{MINTED}".encode()).decode() not in config


async def test_base_branch_prefers_staging(setup: Setup) -> None:
    """Work is cut from `staging` when the remote has it."""
    await setup.workspace.sync()
    assert await setup.workspace.base_branch() == "staging"


async def test_base_branch_falls_back_to_the_default_branch(tmp_path: Path) -> None:
    """Without `staging`, work is cut from the remote's default branch."""
    origin = _origin(tmp_path, with_staging=False)
    workspace = GitWorkspace(
        tmp_path / "clone", remote_url=str(origin), token=CountingToken(), identity=APP
    )
    await workspace.sync()
    assert await workspace.base_branch() == "main"


async def test_worktree_branches_from_base_without_tracking_it(setup: Setup) -> None:
    """A new worktree starts at `origin/staging` on a branch that tracks nothing."""
    await setup.workspace.sync()
    path = setup.tmp_path / "wt"

    created = await setup.workspace.create_worktree(path, "tw/omni-36-forge")

    assert created == path
    assert _git(path, "rev-parse", "HEAD") == _git(setup.origin, "rev-parse", "staging")
    assert _git(path, "branch", "--show-current") == "tw/omni-36-forge"
    with pytest.raises(subprocess.CalledProcessError):
        _git(path, "rev-parse", "--abbrev-ref", "@{upstream}")


async def test_commit_and_push_as_the_app(setup: Setup) -> None:
    """A commit is authored by the App and the push lands on the agent's branch only."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/feature")
    (path / "new.txt").write_text("hello\n")

    sha = await setup.workspace.commit(path, "OMNI-36: Add a file")
    await setup.workspace.push(path, "tw/feature")

    assert _git(path, "log", "-1", "--format=%an <%ae>|%cn") == (
        f"{APP.name} <{APP.email}>|{APP.name}"
    )
    assert _git(setup.origin, "rev-parse", "refs/heads/tw/feature") == sha
    assert _git(setup.origin, "rev-parse", "staging") != sha


async def test_head_and_changed_paths_compare_against_the_base(setup: Setup) -> None:
    """The head is the last commit, and changed paths include both sides of a rename."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/paths")
    assert await setup.workspace.changed_paths(path) == ()
    (path / "src").mkdir()
    (path / "src" / "new.py").write_text("x = 1\n")
    _git(path, "mv", "README", "README.md")
    sha = await setup.workspace.commit(path, "OMNI-109: Change paths")

    assert await setup.workspace.head(path) == sha
    assert sorted(await setup.workspace.changed_paths(path)) == [
        "README",
        "README.md",
        "src/new.py",
    ]
    assert "src/new.py" in await setup.workspace.changed_paths(path, "main")


async def test_commit_with_no_changes_raises(setup: Setup) -> None:
    """Committing a clean worktree raises `NothingToCommitError`."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/empty")
    with pytest.raises(NothingToCommitError):
        await setup.workspace.commit(path, "nothing")


async def test_snapshot_commits_changes_and_keeps_a_clean_head(setup: Setup) -> None:
    """A snapshot commits pending edits, and on a clean worktree just reads HEAD."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/snap")
    base = await setup.workspace.head(path)
    (path / "work.txt").write_text("done\n")

    sha = await setup.workspace.snapshot(path, "omni-1: subagent work")
    again = await setup.workspace.snapshot(path, "unused")

    assert sha != base
    assert again == sha
    assert _git(path, "log", "-1", "--format=%s") == "omni-1: subagent work"
    assert _git(path, "status", "--porcelain") == ""


@pytest.mark.parametrize("branch", ["staging", "main", "bad..name", "-x"])
async def test_protected_or_invalid_branches_are_refused(setup: Setup, branch: str) -> None:
    """Agents can neither cut nor push protected or malformed branch names."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/ok")
    with pytest.raises(ValueError, match="branch"):
        await setup.workspace.create_worktree(setup.tmp_path / "other", branch)
    with pytest.raises(ValueError, match="branch"):
        await setup.workspace.push(path, branch)


async def test_existing_branch_raises_git_error(setup: Setup) -> None:
    """Cutting a branch that already exists raises `GitCommandError`."""
    await setup.workspace.sync()
    await setup.workspace.create_worktree(setup.tmp_path / "one", "tw/dup")
    with pytest.raises(GitCommandError):
        await setup.workspace.create_worktree(setup.tmp_path / "two", "tw/dup")


async def test_remove_worktree(setup: Setup) -> None:
    """Removing a worktree deletes its directory."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/gone")
    (path / "scratch").write_text("x")
    await setup.workspace.remove_worktree(path)
    assert not path.exists()


async def test_token_reaches_only_network_commands_as_a_header(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fetch, clone and push carry the token as a basic auth header; local commands do not."""
    shim_dir = setup.tmp_path / "shim"
    shim_dir.mkdir()
    log = setup.tmp_path / "git.log"
    shim = shim_dir / "git"
    shim.write_text(
        "#!/bin/sh\n"
        'printf \'%s|%s\\n\' "$1" "$("$REAL_GIT" config --get http.extraHeader)" >> "$GIT_LOG"\n'
        'exec "$REAL_GIT" "$@"\n'
    )
    shim.chmod(0o755)
    monkeypatch.setenv("REAL_GIT", GIT)
    monkeypatch.setenv("GIT_LOG", str(log))
    monkeypatch.setenv("PATH", f"{shim_dir}:{os.environ['PATH']}")
    workspace = GitWorkspace(
        setup.tmp_path / "shimmed",
        remote_url=str(setup.origin),
        token=CountingToken(),
        identity=APP,
    )

    await workspace.sync()
    path = await workspace.create_worktree(setup.tmp_path / "wt", "tw/shim")
    (path / "f").write_text("x")
    await workspace.commit(path, "c")
    await workspace.push(path, "tw/shim")

    header = (
        "Authorization: Basic " + base64.b64encode(f"x-access-token:{MINTED}".encode()).decode()
    )
    entries = [line.split("|", 1) for line in log.read_text().splitlines()]
    with_header = {command for command, value in entries if value == header}
    without_header = {command for command, value in entries if not value}
    assert with_header == {"clone", "push"}
    assert {"worktree", "status", "add", "-c", "rev-parse"} <= without_header


async def test_list_worktrees_names_each_branch(setup: Setup) -> None:
    """The listing has the main checkout and each worktree with its branch."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/listed")
    await setup.workspace.create_worktree(setup.tmp_path / "detached", "tw/detach-me")
    _git(setup.tmp_path / "detached", "switch", "--quiet", "--detach")

    listed = {entry.path: entry.branch for entry in await setup.workspace.list_worktrees()}

    assert listed == {
        setup.workspace.clone_dir.resolve(): "main",
        path.resolve(): "tw/listed",
        (setup.tmp_path / "detached").resolve(): None,
    }


async def test_delete_branch_drops_an_unmerged_local_branch(setup: Setup) -> None:
    """A branch with commits that never merged is still deleted."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/unmerged")
    (path / "f").write_text("x")
    await setup.workspace.commit(path, "unmerged work")
    await setup.workspace.remove_worktree(path)

    await setup.workspace.delete_branch("tw/unmerged")

    assert not _git(setup.workspace.clone_dir, "branch", "--list", "tw/unmerged")


@pytest.mark.parametrize("branch", ["staging", "main"])
async def test_delete_branch_refuses_protected_branches(setup: Setup, branch: str) -> None:
    """Agents never delete a protected branch, even locally."""
    await setup.workspace.sync()
    with pytest.raises(ValueError, match="protected"):
        await setup.workspace.delete_branch(branch)


async def test_prune_forgets_deleted_worktree_directories(setup: Setup) -> None:
    """A worktree directory deleted out from under git is pruned from the listing."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/vanished")
    shutil.rmtree(path)

    await setup.workspace.prune_worktrees()

    listed = {entry.path for entry in await setup.workspace.list_worktrees()}
    assert listed == {setup.workspace.clone_dir.resolve()}


async def test_manager_over_git_sweeps_a_crashed_runs_worktrees(setup: Setup) -> None:
    """A restarted SME's manager removes the worktrees its crashed run left behind."""
    await setup.workspace.sync()
    root = (setup.tmp_path / "worktrees").resolve()
    backend: WorktreeBackend = setup.workspace
    crashed = WorktreeManager(backend, root=root, owner=AgentId("project-1"))
    leftover = await crashed.create("leftover")
    merged = await crashed.create("merged")
    (merged.path / "f").write_text("x")
    await setup.workspace.commit(merged.path, "work")
    await crashed.release("merged", WorktreeOutcome.MERGED)

    restarted = WorktreeManager(backend, root=root, owner=AgentId("project-1"))
    live = await restarted.create("live", base="main")
    swept = await restarted.sweep_orphans()

    assert swept == (leftover.path,)
    assert not leftover.path.exists()
    assert live.path.exists()
    assert _git(live.path, "rev-parse", "HEAD") == _git(setup.origin, "rev-parse", "main")
    branches = _git(setup.workspace.clone_dir, "branch", "--format=%(refname:short)").split()
    assert leftover.branch in branches
    assert merged.branch not in branches


async def test_pool_over_git_commits_and_verifies_each_subagents_work(setup: Setup) -> None:
    """The pool commits each subagent's edits and verifies that commit."""
    await setup.workspace.sync()
    root = (setup.tmp_path / "worktrees").resolve()
    manager = WorktreeManager(setup.workspace, root=root, owner=AgentId("project-1"))
    verifier = ScriptedVerifier()
    pool = SubagentPool(
        manager,
        WritingLauncher(setup.workspace),
        verifier=verifier,
        snapshots=setup.workspace,
        limit=1,
    )
    check = VerificationCheck(name="lint", command=("ruff", "check"))
    await pool.start()

    for name in ("omni-1", "omni-2"):
        pool.spawn(SubagentSpec(name=name, prompt=name, base="staging", checks=(check,)))
    reports = [await pool.wait(name) for name in ("omni-1", "omni-2")]

    assert [report.status for report in reports] == [SubagentStatus.DONE] * 2
    for report, (_, path, sha) in zip(reports, verifier.calls, strict=True):
        assert report.worktree is not None
        assert path == report.worktree.path
        assert sha == _git(path, "rev-parse", "HEAD")
        assert _git(path, "status", "--porcelain") == ""
        assert sha != _git(setup.origin, "rev-parse", "staging")
        assert (path / f"{report.name}.txt").read_text() == report.name
    first = reports[0].worktree
    assert first is not None
    await pool.release("omni-1", WorktreeOutcome.MERGED)
    branches = _git(setup.workspace.clone_dir, "branch", "--format=%(refname:short)").split()
    assert first.branch not in branches
    assert not first.path.exists()
