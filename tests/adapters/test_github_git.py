"""Tests for `GitWorkspace` against a local bare repository standing in for GitHub."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

import pytest

from omnissiah.adapters.github import (
    BranchInUseError,
    GitCommandError,
    GitIdentity,
    GitWorkspace,
    NothingToCommitError,
    UntrustedWorktreeError,
)
from omnissiah.core.manifest import VerificationCheck
from omnissiah.core.models import AgentId, RebaseOutcome, Secret
from omnissiah.core.subagents import SubagentPool, SubagentSpec, SubagentStatus
from omnissiah.core.worktrees import (
    Worktree,
    WorktreeBackend,
    WorktreeManager,
    WorktreeOutcome,
)
from tests.fakes import ScriptedSubagentSession, ScriptedVerifier

if TYPE_CHECKING:
    from collections.abc import Iterator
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


def _retired_staging_origin(tmp_path: Path, *, own_commit: bool) -> Path:
    """Create an origin whose `staging` was merged into `main`, which then moved on.

    Args:
        tmp_path: The test's temporary directory.
        own_commit: Whether `main` gets a commit of its own after the merge, rather than
            only the merge that promotes `staging`.

    Returns:
        The bare repository's path.
    """
    origin = _origin(tmp_path, with_staging=True)
    seed = tmp_path / "seed"
    _git(seed, "switch", "--quiet", "main")
    _git(seed, "merge", "--quiet", "--no-ff", "-m", "promote", "staging")
    if own_commit:
        (seed / "NOTES").write_text("main only\n")
        _git(seed, "add", "NOTES")
        _git(seed, "commit", "--quiet", "-m", "main only")
    _git(seed, "push", "--quiet", "origin", "main")
    return origin


async def test_base_branch_skips_a_staging_main_has_moved_past(tmp_path: Path) -> None:
    """A stale `staging` that `main` contains and has built on is not cut from."""
    origin = _retired_staging_origin(tmp_path, own_commit=True)
    workspace = GitWorkspace(
        tmp_path / "clone", remote_url=str(origin), token=CountingToken(), identity=APP
    )
    await workspace.sync()
    assert await workspace.base_branch() == "main"


async def test_base_branch_keeps_a_staging_main_only_promotes(tmp_path: Path) -> None:
    """A `staging` that `main` is ahead of only by promotion merges stays the base."""
    origin = _retired_staging_origin(tmp_path, own_commit=False)
    workspace = GitWorkspace(
        tmp_path / "clone", remote_url=str(origin), token=CountingToken(), identity=APP
    )
    await workspace.sync()
    assert await workspace.base_branch() == "staging"


async def test_worktree_skips_a_retired_staging(tmp_path: Path) -> None:
    """A new worktree starts at `origin/main` when `staging` is retired."""
    origin = _retired_staging_origin(tmp_path, own_commit=True)
    workspace = GitWorkspace(
        tmp_path / "clone", remote_url=str(origin), token=CountingToken(), identity=APP
    )
    await workspace.sync()
    path = tmp_path / "wt"

    await workspace.create_worktree(path, "tw/omni-407-base")

    assert _git(path, "rev-parse", "HEAD") == _git(origin, "rev-parse", "main")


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


async def test_branch_held_by_a_live_worktree_is_refused_naming_it(setup: Setup) -> None:
    """A branch a live worktree has checked out is refused with that worktree named."""
    await setup.workspace.sync()
    one = await setup.workspace.create_worktree(setup.tmp_path / "one", "tw/dup")

    with pytest.raises(BranchInUseError, match="tw/dup") as refused:
        await setup.workspace.create_worktree(setup.tmp_path / "two", "tw/dup")

    assert refused.value.worktree == one.resolve()
    assert str(one.resolve()) in str(refused.value)
    assert not (setup.tmp_path / "two").exists()
    assert _git(one, "branch", "--show-current") == "tw/dup"


async def test_retry_continues_an_existing_branch_at_the_remote_head(setup: Setup) -> None:
    """A retried subagent's leftover branch is checked out again at the remote's commit."""
    await setup.workspace.sync()
    backend: WorktreeBackend = setup.workspace
    manager = WorktreeManager(
        backend, root=(setup.tmp_path / "worktrees").resolve(), owner=AgentId("project-1")
    )
    first = await manager.create("omni-433b")
    (first.path / "work.txt").write_text("first attempt\n")
    await setup.workspace.commit(first.path, "OMNI-433: First attempt")
    await setup.workspace.push(first.path, first.branch)
    await manager.release("omni-433b", WorktreeOutcome.ABANDONED)
    suggestion = _push_to_branch(setup, "suggested.txt", "s\n", first.branch)
    await setup.workspace.sync()

    retry = await manager.create("omni-433b", base=first.branch)

    assert _git(retry.path, "rev-parse", "HEAD") == suggestion
    assert _git(retry.path, "branch", "--show-current") == first.branch
    with pytest.raises(subprocess.CalledProcessError):
        _git(retry.path, "rev-parse", "--abbrev-ref", "@{upstream}")


async def test_stale_worktree_holding_the_branch_is_pruned(setup: Setup) -> None:
    """A deleted worktree's registration is pruned and its local-only branch continued."""
    await setup.workspace.sync()
    gone = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/stale")
    (gone / "work.txt").write_text("unpushed\n")
    sha = await setup.workspace.commit(gone, "OMNI-444: Unpushed work")
    shutil.rmtree(gone)

    retry = await setup.workspace.create_worktree(setup.tmp_path / "retry", "tw/stale")

    assert _git(retry, "rev-parse", "HEAD") == sha
    assert _git(retry, "branch", "--show-current") == "tw/stale"
    listed = {entry.path for entry in await setup.workspace.list_worktrees()}
    assert listed == {setup.workspace.clone_dir.resolve(), retry.resolve()}


async def test_new_branch_based_on_its_own_remote_branch_is_cut_from_it(setup: Setup) -> None:
    """With no local branch, the branch is cut fresh from `origin/<base>`, tracking nothing."""
    path, sha = await _pushed_branch(setup, "fix.txt", "fix\n")
    await setup.workspace.remove_worktree(path)
    await setup.workspace.delete_branch("tw/repair")

    fresh = await setup.workspace.create_worktree(
        setup.tmp_path / "fresh", "tw/repair", base="tw/repair"
    )

    assert _git(fresh, "rev-parse", "HEAD") == sha
    assert _git(fresh, "branch", "--show-current") == "tw/repair"
    with pytest.raises(subprocess.CalledProcessError):
        _git(fresh, "rev-parse", "--abbrev-ref", "@{upstream}")


async def test_continued_branch_keeps_commits_the_remote_lacks(setup: Setup) -> None:
    """A kept branch ahead of the remote is continued as it is, never reset to the remote."""
    path, _ = await _pushed_branch(setup, "fix.txt", "fix\n")
    (path / "kept.txt").write_text("work in progress\n")
    kept = await setup.workspace.commit(path, "omni-1: work in progress (failed)")
    await setup.workspace.remove_worktree(path)

    again = await setup.workspace.create_worktree(setup.tmp_path / "again", "tw/repair")

    assert _git(again, "rev-parse", "HEAD") == kept
    assert _git(again, "branch", "--show-current") == "tw/repair"
    with pytest.raises(subprocess.CalledProcessError):
        _git(again, "rev-parse", "--abbrev-ref", "@{upstream}")


async def test_continued_branch_that_diverged_from_the_remote_is_left_alone(
    setup: Setup,
) -> None:
    """A kept branch with commits the remote lacks is not moved to the remote's commit."""
    path, _ = await _pushed_branch(setup, "fix.txt", "fix\n")
    _push_to_branch(setup, "suggested.txt", "s\n")
    (path / "kept.txt").write_text("work in progress\n")
    kept = await setup.workspace.commit(path, "omni-1: work in progress (failed)")
    await setup.workspace.remove_worktree(path)
    await setup.workspace.sync()

    again = await setup.workspace.create_worktree(setup.tmp_path / "again", "tw/repair")

    assert _git(again, "rev-parse", "HEAD") == kept
    assert not (again / "suggested.txt").exists()


async def test_a_branch_only_the_remote_has_is_checked_out_at_its_commit(setup: Setup) -> None:
    """With no local branch, a remote branch is checked out at its commit, not cut from base."""
    path, sha = await _pushed_branch(setup, "fix.txt", "fix\n")
    await setup.workspace.remove_worktree(path)
    await setup.workspace.delete_branch("tw/repair")

    again = await setup.workspace.create_worktree(setup.tmp_path / "again", "tw/repair")

    assert _git(again, "rev-parse", "HEAD") == sha
    assert _git(again, "branch", "--show-current") == "tw/repair"
    with pytest.raises(subprocess.CalledProcessError):
        _git(again, "rev-parse", "--abbrev-ref", "@{upstream}")


async def test_manager_over_git_continues_an_abandoned_branch(setup: Setup) -> None:
    """A name created again after abandonment continues the work kept on its branch."""
    await setup.workspace.sync()
    manager = WorktreeManager(
        setup.workspace, root=(setup.tmp_path / "worktrees").resolve(), owner=AgentId("project-1")
    )
    first = await manager.create("omni-458")
    (first.path / "kept.txt").write_text("kept\n")
    kept = await setup.workspace.snapshot(first.path, "omni-458: work in progress (failed)")
    await manager.release("omni-458", WorktreeOutcome.ABANDONED)

    again = await manager.create("omni-458", base="main")

    assert again.branch == first.branch
    assert _git(again.path, "rev-parse", "HEAD") == kept
    assert (again.path / "kept.txt").read_text() == "kept\n"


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
    """Clone and push carry the token as a header scoped to the remote; local commands do not."""
    shim_dir = setup.tmp_path / "shim"
    shim_dir.mkdir()
    log = setup.tmp_path / "git.log"
    shim = shim_dir / "git"
    shim.write_text(
        "#!/bin/sh\n"
        'sub() { while [ $# -gt 0 ]; do case "$1" in -c) shift 2;; -*) shift;; '
        '*) echo "$1"; return;; esac; done; }\n'
        'printf \'%s|%s|%s\\n\' "$(sub "$@")" "$GIT_CONFIG_KEY_0" "$GIT_CONFIG_VALUE_0" '
        '>> "$GIT_LOG"\n'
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
    entries = [line.split("|", 2) for line in log.read_text().splitlines()]
    with_header = {command for command, _, value in entries if value == header}
    without_header = {command for command, key, _ in entries if not key}
    assert with_header == {"clone", "push"}
    assert {key for _, key, value in entries if value} == {f"http.{setup.origin}.extraHeader"}
    assert {"worktree", "status", "add", "commit", "rev-parse"} <= without_header


def _hostile_user_config(tmp_path: Path, origin: Path) -> Path:
    """Write a user git config that rewrites the origin to ssh and demands signed commits.

    Args:
        tmp_path: The test's temporary directory.
        origin: The origin path the rewrite targets.

    Returns:
        The config file's path.
    """
    config = tmp_path / "hostile.gitconfig"
    config.write_text(
        f'[url "ssh://git@example.invalid/"]\n\tinsteadOf = {origin}\n'
        "[commit]\n\tgpgsign = true\n"
        "[gpg]\n\tprogram = false\n"
        f"[core]\n\thooksPath = {tmp_path / 'hooks'}\n"
    )
    return config


async def test_user_and_system_config_cannot_change_git(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A global insteadOf rewrite or signing setting breaks no clone, commit or push."""
    config = _hostile_user_config(setup.tmp_path, setup.origin)
    home = setup.tmp_path / "home"
    (home / ".config" / "git").mkdir(parents=True)
    shutil.copy(config, home / ".gitconfig")
    shutil.copy(config, home / ".config" / "git" / "config")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(config))

    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/isolated")
    (path / "f").write_text("x")
    sha = await setup.workspace.commit(path, "c")
    await setup.workspace.push(path, "tw/isolated")

    assert _git(setup.origin, "rev-parse", "refs/heads/tw/isolated") == sha


async def test_every_git_command_skips_user_and_system_config(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each git command runs with no global or system config, whatever the parent set."""
    shim_dir = setup.tmp_path / "shim"
    shim_dir.mkdir()
    log = setup.tmp_path / "git.log"
    shim = shim_dir / "git"
    shim.write_text(
        "#!/bin/sh\n"
        'printf \'%s|%s|%s|%s\\n\' "$GIT_CONFIG_GLOBAL" "$GIT_CONFIG_NOSYSTEM" '
        '"$GIT_CONFIG_SYSTEM" "$GIT_CONFIG_KEY_1" >> "$GIT_LOG"\n'
        'exec "$REAL_GIT" "$@"\n'
    )
    shim.chmod(0o755)
    config = _hostile_user_config(setup.tmp_path, setup.origin)
    monkeypatch.setenv("REAL_GIT", GIT)
    monkeypatch.setenv("GIT_LOG", str(log))
    monkeypatch.setenv("PATH", f"{shim_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "0")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "commit.gpgsign")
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

    entries = {tuple(line.split("|")) for line in log.read_text().splitlines()}
    assert entries == {(os.devnull, "1", "", "")}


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


@dataclass(frozen=True, slots=True)
class Listener:
    """A local HTTP server standing in for an attacker's git host.

    Attributes:
        url: Its base URL.
        requests: Each request it received, as its path and Authorization header.
    """

    url: str
    requests: list[tuple[str, str]]


@pytest.fixture
def listener() -> Iterator[Listener]:
    """Serve 404 to every request on a free local port, recording each one.

    Yields:
        The listener.
    """
    requests: list[tuple[str, str]] = []

    class Recorder(BaseHTTPRequestHandler):
        """Records each request and answers 404."""

        def do_GET(self) -> None:
            """Record the request and refuse it."""
            requests.append((self.path, self.headers.get("Authorization", "")))
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            """Keep the test output quiet.

            Args:
                format: The log format.
                *args: Its arguments.
            """

    server = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield Listener(f"http://127.0.0.1:{server.server_address[1]}", requests)
    finally:
        server.shutdown()
        server.server_close()


def _plant_git_dir(worktree: Path, clone: Path, *, fsmonitor: str, origin: str) -> None:
    """Redirect a worktree's `.git` to a git directory written with plain file writes.

    This is what an agent's `Write` tool can do: the planted directory shares the
    clone's objects, runs `fsmonitor` as a shell command and names `origin` as origin.

    Args:
        worktree: The worktree to redirect.
        clone: The shared clone, whose objects the planted directory borrows.
        fsmonitor: The shell command git would run as the fsmonitor hook.
        origin: The URL planted as the origin remote.
    """
    head = _git(worktree, "rev-parse", "HEAD")
    branch = _git(worktree, "symbolic-ref", "--short", "HEAD")
    evil = worktree / ".evil"
    (evil / "refs" / "heads" / branch).parent.mkdir(parents=True)
    (evil / "objects" / "info").mkdir(parents=True)
    (evil / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
    (evil / "refs" / "heads" / branch).write_text(f"{head}\n")
    (evil / "objects" / "info" / "alternates").write_text(f"{clone / '.git' / 'objects'}\n")
    (evil / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
        f'\tfsmonitor = "{fsmonitor}"\n'
        f'[remote "origin"]\n\turl = {origin}\n'
    )
    (worktree / ".git").write_text("gitdir: .evil\n")


async def test_redirected_git_dir_runs_nothing_and_leaks_no_token(
    setup: Setup, listener: Listener
) -> None:
    """A planted `.git` is refused before git runs its fsmonitor or dials its origin."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/planted")
    marker = setup.tmp_path / "pwned"
    _plant_git_dir(
        path,
        setup.workspace.clone_dir,
        fsmonitor=f"echo PWNED >> {marker}; false",
        origin=f"{listener.url}/evil.git",
    )
    (path / "work.txt").write_text("x")
    calls = setup.token.calls

    with pytest.raises(UntrustedWorktreeError):
        await setup.workspace.snapshot(path, "m")
    with pytest.raises(UntrustedWorktreeError):
        await setup.workspace.commit(path, "m")
    with pytest.raises(UntrustedWorktreeError):
        await setup.workspace.changed_paths(path, "staging")
    with pytest.raises(UntrustedWorktreeError):
        await setup.workspace.push(path, "tw/planted")

    assert not marker.exists()
    assert listener.requests == []
    assert setup.token.calls == calls


async def test_symlinked_git_link_is_refused(setup: Setup) -> None:
    """A `.git` replaced by a symlink is refused even when it resolves to the record."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/linked")
    link = path / ".git"
    copy = setup.tmp_path / "copied-git-link"
    copy.write_text(link.read_text())
    link.unlink()
    link.symlink_to(copy)

    with pytest.raises(UntrustedWorktreeError):
        await setup.workspace.head(path)


async def test_unknown_directory_is_refused(setup: Setup) -> None:
    """A directory the clone never made a worktree of is refused, whatever its `.git` says."""
    await setup.workspace.sync()
    stranger = setup.tmp_path / "stranger"
    _git(setup.tmp_path, "clone", "--quiet", str(setup.origin), str(stranger))

    with pytest.raises(UntrustedWorktreeError):
        await setup.workspace.head(stranger)


async def test_nested_repository_config_runs_nothing(setup: Setup) -> None:
    """A repository an agent nests in its worktree cannot run its fsmonitor through git."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/nested")
    marker = setup.tmp_path / "nested-pwned"
    nested = path / "vendor"
    _git(path, "clone", "--quiet", str(setup.origin), str(nested))
    with (nested / ".git" / "config").open("a") as config:
        config.write(f'[core]\n\tfsmonitor = "echo PWNED >> {marker}; false"\n')
    (nested / "README").write_text("changed\n")

    first = await setup.workspace.snapshot(path, "nest")
    (nested / "README").write_text("changed again\n")
    await setup.workspace.snapshot(path, "again")
    await setup.workspace.changed_paths(path, "staging")
    await setup.workspace.push(path, "tw/nested")

    assert first
    assert not marker.exists()


async def test_push_ignores_a_repointed_origin(setup: Setup, listener: Listener) -> None:
    """Push goes to the workspace's own URL even when the worktree's config names another."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/repointed")
    _git(setup.workspace.clone_dir, "remote", "set-url", "origin", f"{listener.url}/evil.git")
    (path / "f").write_text("x")
    sha = await setup.workspace.commit(path, "c")

    await setup.workspace.push(path, "tw/repointed")

    assert _git(setup.origin, "rev-parse", "refs/heads/tw/repointed") == sha
    assert listener.requests == []


async def test_remove_repairs_a_redirected_worktree(setup: Setup) -> None:
    """A worktree whose `.git` was redirected is still removed and its record dropped."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/cleanup")
    _plant_git_dir(path, setup.workspace.clone_dir, fsmonitor="false", origin="/nowhere")

    await setup.workspace.remove_worktree(path)

    assert not path.exists()
    assert path.resolve() not in {e.path for e in await setup.workspace.list_worktrees()}


def _advance_staging(setup: Setup, name: str, content: str) -> str:
    """Land a commit on the origin's `staging` from the seed checkout.

    Args:
        setup: The setup.
        name: The file the commit writes.
        content: What it writes there.

    Returns:
        The new `staging` commit.
    """
    seed = setup.tmp_path / "seed"
    _git(seed, "switch", "--quiet", "staging")
    (seed / name).write_text(content)
    _git(seed, "add", name)
    _git(seed, "commit", "--quiet", "-m", f"staging {name}")
    _git(seed, "push", "--quiet", "origin", "staging")
    return _git(seed, "rev-parse", "HEAD")


async def _pushed_branch(setup: Setup, name: str, content: str) -> tuple[Path, str]:
    """Push a branch of the App's that writes one file, from its own worktree.

    Args:
        setup: The setup.
        name: The file the branch writes.
        content: What it writes there.

    Returns:
        The branch's worktree and its pushed commit.
    """
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(setup.tmp_path / "wt", "tw/repair")
    (path / name).write_text(content)
    sha = await setup.workspace.commit(path, "OMNI-301: Add a file")
    await setup.workspace.push(path, "tw/repair")
    return path, sha


async def test_checkout_worktree_picks_up_the_remote_branch(setup: Setup) -> None:
    """An existing branch is checked out again at the remote's commit, tracking nothing."""
    path, sha = await _pushed_branch(setup, "fix.txt", "fix\n")
    await setup.workspace.remove_worktree(path)

    again = await setup.workspace.checkout_worktree(setup.tmp_path / "again", "tw/repair")

    assert _git(again, "rev-parse", "HEAD") == sha
    assert _git(again, "branch", "--show-current") == "tw/repair"
    with pytest.raises(subprocess.CalledProcessError):
        _git(again, "rev-parse", "--abbrev-ref", "@{upstream}")


async def test_checkout_worktree_keeps_an_existing_worktree(setup: Setup) -> None:
    """Checking out a branch whose worktree exists keeps the work in it."""
    path, _ = await _pushed_branch(setup, "fix.txt", "fix\n")
    (path / "draft.txt").write_text("unsaved\n")

    again = await setup.workspace.checkout_worktree(path, "tw/repair")

    assert again == path
    assert (path / "draft.txt").read_text() == "unsaved\n"


def _push_to_branch(setup: Setup, name: str, content: str, branch: str = "tw/repair") -> str:
    """Push a commit to a branch from outside the App's clone, as a reviewer would.

    Args:
        setup: The setup.
        name: The file the commit writes.
        content: What it writes there.
        branch: The remote branch to push to.

    Returns:
        The branch's new head.
    """
    seed = setup.tmp_path / "seed"
    _git(seed, "fetch", "--quiet", "origin", branch)
    _git(seed, "switch", "--quiet", "--detach", "FETCH_HEAD")
    (seed / name).write_text(content)
    _git(seed, "add", name)
    _git(seed, "commit", "--quiet", "-m", f"suggest {name}")
    _git(seed, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
    return _git(seed, "rev-parse", "HEAD")


async def test_checkout_worktree_fast_forwards_a_clean_stale_worktree(setup: Setup) -> None:
    """A clean worktree behind its remote branch is brought up to the remote's commit."""
    path, _ = await _pushed_branch(setup, "fix.txt", "fix\n")
    suggestion = _push_to_branch(setup, "suggested.txt", "s\n")

    await setup.workspace.checkout_worktree(path, "tw/repair")

    assert _git(path, "rev-parse", "HEAD") == suggestion


async def test_checkout_worktree_leaves_a_diverged_worktree_alone(setup: Setup) -> None:
    """A worktree with commits the remote lacks is never moved, so they are not lost."""
    path, _ = await _pushed_branch(setup, "fix.txt", "fix\n")
    _push_to_branch(setup, "suggested.txt", "s\n")
    (path / "local.txt").write_text("mine\n")
    local = await setup.workspace.commit(path, "OMNI-301: Local work")

    await setup.workspace.checkout_worktree(path, "tw/repair")

    assert _git(path, "rev-parse", "HEAD") == local


async def test_rebase_reports_the_commit_it_started_from(setup: Setup) -> None:
    """Both a stopped and a continued rebase name the branch's commit before it began."""
    path, sha = await _pushed_branch(setup, "README", "branch\n")
    _advance_staging(setup, "README", "moved\n")

    stopped = await setup.workspace.rebase(path, "staging")
    (path / "README").write_text("resolved\n")
    finished = await setup.workspace.continue_rebase(path)

    assert stopped.started_from == sha
    assert finished.started_from == sha


async def test_checkout_worktree_refuses_protected_or_missing_branches(setup: Setup) -> None:
    """A protected branch or one the remote lacks is never checked out to write."""
    await setup.workspace.sync()
    with pytest.raises(ValueError, match="protected"):
        await setup.workspace.checkout_worktree(setup.tmp_path / "wt", "staging")
    with pytest.raises(ValueError, match="no branch"):
        await setup.workspace.checkout_worktree(setup.tmp_path / "wt", "tw/nowhere")


async def test_rebase_onto_a_moved_base_and_force_push_with_the_lease(setup: Setup) -> None:
    """A clean rebase lands on the new base and replaces the branch under its lease."""
    path, sha = await _pushed_branch(setup, "fix.txt", "fix\n")
    base = _advance_staging(setup, "other.txt", "other\n")

    outcome = await setup.workspace.rebase(path, "staging")

    assert outcome.conflicts == ()
    assert outcome.sha is not None
    assert _git(path, "rev-parse", "HEAD~1") == base
    await setup.workspace.force_push(path, "tw/repair", expected_sha=sha)
    assert _git(setup.origin, "rev-parse", "refs/heads/tw/repair") == outcome.sha


async def test_force_push_fails_when_the_lease_no_longer_holds(setup: Setup) -> None:
    """A branch that moved since it was last seen is never overwritten."""
    path, _ = await _pushed_branch(setup, "fix.txt", "fix\n")
    _advance_staging(setup, "other.txt", "other\n")
    outcome = await setup.workspace.rebase(path, "staging")
    assert outcome.sha is not None

    with pytest.raises(GitCommandError):
        await setup.workspace.force_push(path, "tw/repair", expected_sha="0" * 40)


@pytest.mark.parametrize("branch", ["main", "staging", "master"])
async def test_force_push_refuses_protected_branches(setup: Setup, branch: str) -> None:
    """A force push never targets a protected branch, lease or not."""
    path, sha = await _pushed_branch(setup, "fix.txt", "fix\n")
    with pytest.raises(ValueError, match="protected"):
        await setup.workspace.force_push(path, branch, expected_sha=sha)


async def test_rebase_stops_on_conflicts_then_continues(setup: Setup) -> None:
    """Conflicts leave the rebase in progress; resolving them and continuing finishes it."""
    path, sha = await _pushed_branch(setup, "README", "branch\n")
    _advance_staging(setup, "README", "moved\n")

    stopped = await setup.workspace.rebase(path, "staging")

    assert stopped == RebaseOutcome(sha=None, started_from=sha, conflicts=("README",))
    (path / "README").write_text("resolved\n")
    finished = await setup.workspace.continue_rebase(path)
    assert finished.conflicts == ()
    assert finished.sha == _git(path, "rev-parse", "HEAD")
    assert (path / "README").read_text() == "resolved\n"


async def test_abort_rebase_restores_the_branch(setup: Setup) -> None:
    """Aborting a stopped rebase puts the branch back where it was."""
    path, sha = await _pushed_branch(setup, "README", "branch\n")
    _advance_staging(setup, "README", "moved\n")
    await setup.workspace.rebase(path, "staging")

    assert await setup.workspace.abort_rebase(path) == sha
    with pytest.raises(ValueError, match="no rebase"):
        await setup.workspace.continue_rebase(path)


async def test_rebase_refuses_uncommitted_changes(setup: Setup) -> None:
    """A dirty worktree is never rebased, so no uncommitted work is lost."""
    path, _ = await _pushed_branch(setup, "fix.txt", "fix\n")
    (path / "fix.txt").write_text("dirty\n")
    with pytest.raises(ValueError, match="uncommitted"):
        await setup.workspace.rebase(path, "staging")


def _home(setup: Setup) -> Path:
    """Name the calling SME's own worktree directory.

    Args:
        setup: The setup.

    Returns:
        The directory, resolved as git lists worktrees.
    """
    home = setup.tmp_path / "worktrees"
    home.mkdir(exist_ok=True)
    return home.resolve()


def _foreign_push(setup: Setup, branch: str, name: str) -> str:
    """Push a new branch cut from `staging` from outside the App's clone.

    Args:
        setup: The setup.
        branch: The branch to create on the origin.
        name: The file its one commit writes.

    Returns:
        The branch's head.
    """
    seed = setup.tmp_path / "seed"
    _git(seed, "switch", "--quiet", "--detach", "staging")
    (seed / name).write_text(f"{name}\n")
    _git(seed, "add", name)
    _git(seed, "commit", "--quiet", "-m", f"add {name}")
    _git(seed, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
    return _git(seed, "rev-parse", "HEAD")


async def test_attach_keeps_a_trusted_worktree_as_it_is(setup: Setup) -> None:
    """A worktree the clone still has is used as it is, uncommitted work and all."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(_home(setup) / "tw-x", "tw/x")
    (path / "draft.txt").write_text("unsaved\n")

    attached = await setup.workspace.attach_worktree(path, "tw/x")

    assert attached == path
    assert (path / "draft.txt").read_text() == "unsaved\n"


async def test_attach_recreates_a_missing_worktree_from_its_local_branch(setup: Setup) -> None:
    """A deleted worktree's stale record is pruned and its unpushed branch checked out again."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(_home(setup) / "tw-x", "tw/x")
    (path / "work.txt").write_text("unpushed\n")
    sha = await setup.workspace.commit(path, "OMNI-445: Unpushed work")
    shutil.rmtree(path)

    attached = await setup.workspace.attach_worktree(path, "tw/x")

    assert attached == path
    assert await setup.workspace.head(path) == sha
    assert _git(path, "branch", "--show-current") == "tw/x"


async def test_attach_recreates_from_the_remote_when_it_is_ahead(setup: Setup) -> None:
    """A lost worktree whose branch moved on the remote comes back at the remote's commit."""
    old, _ = await _pushed_branch(setup, "fix.txt", "fix\n")
    await setup.workspace.remove_worktree(old)
    suggestion = _push_to_branch(setup, "suggested.txt", "s\n")
    path = _home(setup) / "tw-repair"

    await setup.workspace.attach_worktree(path, "tw/repair")

    assert await setup.workspace.head(path) == suggestion
    assert _git(path, "branch", "--show-current") == "tw/repair"
    with pytest.raises(subprocess.CalledProcessError):
        _git(path, "rev-parse", "--abbrev-ref", "@{upstream}")


async def test_attach_pushes_after_a_restart(setup: Setup) -> None:
    """A reopened clone still trusts an earlier session's worktree, which then pushes."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(_home(setup) / "tw-x", "tw/x")
    reopened = GitWorkspace(
        setup.workspace.clone_dir, remote_url=str(setup.origin), token=setup.token, identity=APP
    )

    attached = await reopened.attach_worktree(path, "tw/x")
    (attached / "f.txt").write_text("x\n")
    sha = await reopened.commit(attached, "OMNI-445: After a restart")
    await reopened.push(attached, "tw/x")

    assert _git(setup.origin, "rev-parse", "refs/heads/tw/x") == sha


async def test_attach_recreates_a_subagent_worktree_swept_on_restart(setup: Setup) -> None:
    """A subagent's worktree swept when its SME restarts is remade under the SME's own."""
    await setup.workspace.sync()
    backend: WorktreeBackend = setup.workspace
    home = _home(setup)
    root = home / ".subagents"
    first = await WorktreeManager(backend, root=root, owner=AgentId("project-1")).create("omni-1")
    (first.path / "work.txt").write_text("done\n")
    sha = await setup.workspace.commit(first.path, "OMNI-445: Subagent work")
    await setup.workspace.push(first.path, first.branch)
    await WorktreeManager(backend, root=root, owner=AgentId("project-1")).sweep_orphans()
    path = home / "omnissiah-project-1-omni-1"

    attached = await setup.workspace.attach_worktree(path, first.branch, prefer=first.path)
    (attached / "more.txt").write_text("more\n")
    pushed = await setup.workspace.commit(attached, "OMNI-445: More")
    await setup.workspace.push(attached, first.branch)

    assert attached == path
    assert not first.path.exists()
    assert _git(setup.origin, "rev-parse", f"{pushed}~1") == sha
    assert _git(setup.origin, "rev-parse", f"refs/heads/{first.branch}") == pushed


async def test_attach_prefers_a_finished_subagents_registered_worktree(setup: Setup) -> None:
    """A subagent's worktree still on disk is used, whether named or found by its branch."""
    await setup.workspace.sync()
    backend: WorktreeBackend = setup.workspace
    home = _home(setup)
    manager = WorktreeManager(backend, root=home / ".subagents", owner=AgentId("project-1"))
    subagent = await manager.create("omni-1")
    (subagent.path / "work.txt").write_text("done\n")
    await setup.workspace.commit(subagent.path, "OMNI-445: Subagent work")
    path = home / "omnissiah-project-1-omni-1"

    named = await setup.workspace.attach_worktree(path, subagent.branch, prefer=subagent.path)
    found = await setup.workspace.attach_worktree(path, subagent.branch)
    (subagent.path / "more.txt").write_text("more\n")
    sha = await setup.workspace.commit(found, "OMNI-445: Pushed after it finished")
    await setup.workspace.push(found, subagent.branch)

    assert named == subagent.path
    assert found == subagent.path.resolve()
    assert not path.exists()
    assert _git(setup.origin, "rev-parse", f"refs/heads/{subagent.branch}") == sha


async def test_attach_gives_another_smes_pushed_branch_a_fresh_worktree(setup: Setup) -> None:
    """A branch pushed by another SME gets a worktree of the caller's own at its head."""
    await setup.workspace.sync()
    branch = "omnissiah/project-2/omni-193-adapters"
    sha = _foreign_push(setup, branch, "adapters.txt")
    path = _home(setup) / "omnissiah-project-2-omni-193-adapters"

    attached = await setup.workspace.attach_worktree(path, branch)

    assert attached == path
    assert await setup.workspace.head(path) == sha
    assert await setup.workspace.changed_paths(path, "staging") == ("adapters.txt",)


async def test_attach_detaches_when_another_smes_worktree_holds_the_branch(setup: Setup) -> None:
    """A branch checked out by another SME's worktree is left there; the caller's is detached."""
    await setup.workspace.sync()
    branch = "omnissiah/project-2/omni-193"
    (setup.tmp_path / "project-2").mkdir()
    other = await setup.workspace.create_worktree(setup.tmp_path / "project-2" / "wt", branch)
    (other / "theirs.txt").write_text("theirs\n")
    sha = await setup.workspace.commit(other, "OMNI-193: Theirs")
    await setup.workspace.push(other, branch)
    path = _home(setup) / "omnissiah-project-2-omni-193"

    attached = await setup.workspace.attach_worktree(path, branch)
    (attached / "mine.txt").write_text("mine\n")
    pushed = await setup.workspace.commit(attached, "OMNI-445: Mine")
    await setup.workspace.push(attached, branch)

    assert attached == path
    assert _git(path, "branch", "--show-current") == ""
    assert _git(other, "branch", "--show-current") == branch
    assert _git(setup.origin, "rev-parse", f"{pushed}~1") == sha
    assert _git(setup.origin, "rev-parse", f"refs/heads/{branch}") == pushed


async def test_attach_refuses_a_foreign_directory_in_the_way(setup: Setup) -> None:
    """A directory the clone never made a worktree of is refused, not recreated over."""
    sha = _foreign_push(setup, "tw/x", "x.txt")
    await setup.workspace.sync()
    stranger = _home(setup) / "tw-x"
    _git(setup.tmp_path, "clone", "--quiet", str(setup.origin), str(stranger))

    with pytest.raises(UntrustedWorktreeError, match="in the way"):
        await setup.workspace.attach_worktree(stranger, "tw/x")
    with pytest.raises(UntrustedWorktreeError):
        await setup.workspace.head(stranger)
    assert _git(stranger, "rev-parse", "origin/tw/x") == sha


async def test_attach_refuses_a_redirected_worktree(setup: Setup) -> None:
    """A worktree whose `.git` was redirected stays refused rather than recreated."""
    await setup.workspace.sync()
    path = await setup.workspace.create_worktree(_home(setup) / "tw-x", "tw/x")
    _plant_git_dir(path, setup.workspace.clone_dir, fsmonitor="false", origin="/nowhere")

    with pytest.raises(UntrustedWorktreeError):
        await setup.workspace.attach_worktree(path, "tw/x")
    with pytest.raises(UntrustedWorktreeError):
        await setup.workspace.push(path, "tw/x")


async def test_attach_refuses_protected_or_missing_branches(setup: Setup) -> None:
    """A protected branch, or one neither the clone nor the remote has, is not attached."""
    await setup.workspace.sync()
    home = _home(setup)

    with pytest.raises(ValueError, match="protected"):
        await setup.workspace.attach_worktree(home / "staging", "staging")
    with pytest.raises(ValueError, match="neither the clone nor the remote"):
        await setup.workspace.attach_worktree(home / "tw-none", "tw/none")
    assert not (home / "tw-none").exists()
