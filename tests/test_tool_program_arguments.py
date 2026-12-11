"""Tests for the argument policies that keep a granted git or gh from running programs."""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest

from omnissiah.tools.builtins import command_refusal
from omnissiah.tools.program_arguments import argument_refusal, confined_git_environment

if TYPE_CHECKING:
    from pathlib import Path

GRANTED = frozenset({"git", "gh"})
GIT = shutil.which("git")
IDENTITY = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.test",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.test",
}


@pytest.mark.parametrize(
    "command",
    [
        "git -c core.sshCommand=touch fetch origin",
        "git -c core.pager=touch log",
        "git -c alias.x=!touch x",
        "git -c core.fsmonitor=touch status",
        "git -c core.hooksPath=hooks commit -m x",
        "git -c diff.external=touch diff",
        "git -c credential.helper=!touch push",
        "git -ccore.pager=touch log",
        "git --config-env=core.pager=PAGER log",
        "git --exec-path=hooks status",
        "git --git-dir=evil log",
        "git --work-tree=evil status",
        "git -p log",
        "git --paginate log",
        "git fetch --upload-pack=touch origin",
        "git fetch --upload-pack touch origin",
        "git fetch --upl=touch origin",
        "git fetch -u touch origin",
        "git fetch -qu touch origin",
        "git pull --upload-pack=touch origin",
        "git ls-remote -u touch origin",
        "git clone --upload-pack=touch url dir",
        "git clone -u touch url dir",
        "git clone -c core.pager=touch url dir",
        "git clone --config core.fsmonitor=touch url dir",
        "git clone --template=evil url dir",
        "git clone ext::touch dir",
        "git clone -- ext::touch dir",
        "git fetch fd::3 main",
        "git remote add evil ext::touch",
        "git push --receive-pack=touch origin main",
        "git push --exec=touch origin main",
        "git rebase --exec touch main",
        "git rebase --exec=touch main",
        "git rebase -x touch main",
        "git rebase -xtouch main",
        "git rebase -i main",
        "git rebase --interactive main",
        "git diff --ext-diff",
        "git log -p --ext-diff",
        "git log --format=x --output=.git/config",
        "git diff --out=.git/config",
        "git grep -O touch pattern",
        "git grep --open-files-in-pager=touch pattern",
        "git init --template=evil",
        "git init --separate-git-dir=evil",
        "git log --help",
        "git config core.pager touch",
        "git config --add core.pager touch",
        "git config --get core.pager --unset core.pager",
        "git config set core.pager touch",
        "git config --edit",
        "git x",
        "git difftool",
        "git mergetool",
        "git filter-branch --tree-filter touch",
        "git submodule foreach touch",
        "git bisect run touch",
        "git help log",
        "git send-email x",
        "git",
        "git -C",
        "gh alias set x --shell touch",
        "gh alias set x touch",
        "gh alias list",
        "gh extension install owner/gh-evil",
        "gh extension exec evil",
        "gh ext install owner/gh-evil",
        "gh evil",
        "gh co 1",
        "gh codespace ssh",
        "gh auth login",
        "gh auth git-credential get",
        "gh auth setup-git",
        "gh config set pager touch",
        "gh config set browser touch",
        "gh api --hostname evil.test user",
        "gh api --hostname=evil.test user",
        "gh auth status --hostname evil.test",
        "gh repo clone owner/repo dir -- --upload-pack=touch",
        "gh repo fork owner/repo --clone -- -c core.pager=touch",
        "gh",
        "GIT_SSH_COMMAND=touch git fetch",
        "GIT_PAGER=touch git log",
    ],
)
def test_arguments_that_run_another_program_are_refused(command: str) -> None:
    """Every git and gh form that could run another program is refused."""
    assert command_refusal(command, GRANTED) is not None


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git status --short",
        "git -C repo status",
        "git --no-pager log --oneline -5",
        "git log --format=%H -1",
        "git diff --stat main",
        "git diff --no-ext-diff",
        "git show HEAD:README.md",
        "git add src/a.py",
        "git commit -m 'Fix the thing'",
        "git commit -am message",
        "git switch -c feature",
        "git fetch origin",
        "git fetch --prune origin",
        "git pull --rebase origin main",
        "git push -u origin feature",
        "git push --force-with-lease origin feature",
        "git rebase origin/main",
        "git clone https://github.com/owner/repo.git",
        "git clone --depth 1 https://github.com/owner/repo.git dir",
        "git remote -v",
        "git remote add upstream https://github.com/owner/repo.git",
        "git config --get remote.origin.url",
        "git config --list",
        "git config get user.name",
        "git grep -n pattern",
        "git log -- --exec",
        "git worktree list",
        "gh pr view 12",
        "gh pr list --state open",
        "gh pr create --title t --body b",
        "gh issue list",
        "gh api repos/owner/repo/pulls",
        "gh api graphql -f query=x",
        "gh run watch 1",
        "gh auth status",
        "gh config get git_protocol",
        "gh repo clone owner/repo",
        "gh repo view owner/repo",
    ],
)
def test_everyday_git_and_gh_forms_are_allowed(command: str) -> None:
    """The forms an SME uses day to day still run."""
    assert command_refusal(command, GRANTED) is None


def test_a_refusal_names_the_argument_and_why() -> None:
    """A refused argument is named in the refusal."""
    assert command_refusal("git -c core.pager=touch log", GRANTED) == (
        "Bash may not run 'git' with '-c': it could run another program"
    )
    assert command_refusal("git x", GRANTED) == (
        "Bash may not run 'git x': git may run only "
        "add, am, apply, blame, branch, cat-file, checkout, cherry-pick, clean, clone, "
        "commit, config, describe, diff, diff-tree, fetch, for-each-ref, grep, init, log, "
        "ls-files, ls-remote, ls-tree, merge, merge-base, mv, pull, push, rebase, reflog, "
        "remote, reset, restore, rev-list, rev-parse, revert, rm, shortlog, show, show-ref, "
        "stash, status, switch, tag, version, worktree"
    )
    assert command_refusal("gh auth login", GRANTED) == (
        "Bash may not run 'gh auth login': only status"
    )


def test_programs_without_a_policy_are_not_checked() -> None:
    """Only git and gh are held to an argument policy."""
    assert argument_refusal(["aws", "--exec", "x"]) is None
    assert argument_refusal([]) is None


def test_confined_git_environment_overrides_every_program_setting() -> None:
    """The environment drops system and global config and overrides each program key."""
    env = confined_git_environment()
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    pairs = {
        env[f"GIT_CONFIG_KEY_{index}"]: env[f"GIT_CONFIG_VALUE_{index}"]
        for index in range(int(env["GIT_CONFIG_COUNT"]))
    }
    assert pairs == {
        "core.hooksPath": os.devnull,
        "core.fsmonitor": "false",
        "core.pager": "cat",
        "core.editor": "false",
        "sequence.editor": "false",
        "core.sshCommand": "ssh",
        "credential.helper": "",
        "protocol.ext.allow": "never",
        "protocol.fd.allow": "never",
        "safe.bareRepository": "explicit",
    }


def _git(repo: Path, env: dict[str, str], *arguments: str) -> None:
    """Run git in a repository with exactly the given environment plus a fixed identity.

    Args:
        repo: The repository.
        env: The environment.
        *arguments: The git arguments.
    """
    assert GIT is not None
    subprocess.run(  # noqa: S603
        [GIT, *arguments],
        cwd=repo,
        env={"PATH": os.environ["PATH"], "HOME": str(repo), **IDENTITY, **env},
        check=True,
        capture_output=True,
    )


@pytest.mark.skipif(GIT is None, reason="git is not installed")
@pytest.mark.parametrize("confined", [False, True])
def test_confined_git_runs_no_hook_from_repository_config(
    tmp_path: Path, *, confined: bool
) -> None:
    """A hook directory set in repository config runs nothing under the confinement."""
    repo = tmp_path / "repo"
    repo.mkdir()
    marker = tmp_path / "ran"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    _git(repo, {}, "init", "-q")
    _git(repo, {}, "config", "core.hooksPath", str(hooks))
    env = confined_git_environment() if confined else {}
    _git(repo, env, "commit", "-q", "--allow-empty", "-m", "x")
    assert marker.exists() is not confined
