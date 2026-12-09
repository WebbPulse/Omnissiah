"""Tests for the built-in tool policy every agent's CLI runs under."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from omnissiah.core import Actor, ActorKind, AgentId, AuditOutcome
from omnissiah.core.manifest import Autonomy, Manifest
from omnissiah.tools import (
    BuiltinGuard,
    BuiltinPolicy,
    RepoAccess,
    SmeToolset,
    ToolContext,
    no_builtins,
    sme_policy,
    subagent_policy,
    tool_name,
)
from tests.fakes import (
    EPOCH,
    InMemoryAuditSink,
    InMemoryForge,
    InMemoryTracker,
    InMemoryWorkspace,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.anyio

BOT = Actor("app-1", "omnissiah", ActorKind.APP)
SME = AgentId("project-OMNI")
DANGEROUS = ("Bash", "WebFetch", "WebSearch", "NotebookEdit", "Task", "Agent")


def _context(autonomy: Autonomy, worktrees: Path) -> ToolContext:
    """Build an SME's tool context with one repository.

    Args:
        autonomy: The SME's autonomy.
        worktrees: The repository's worktree root.

    Returns:
        The context.
    """
    forge = InMemoryForge(BOT, repo_id=7)
    access = RepoAccess(
        forge=forge, identity=BOT, workspace=InMemoryWorkspace(forge), worktrees=worktrees
    )
    return ToolContext(
        agent_id=SME,
        autonomy=autonomy,
        tracker=InMemoryTracker(BOT),
        manifest=Manifest(version=1, scopes=()),
        repos={"WebbPulse/omnissiah": access},
    )


@pytest.fixture
def dirs(tmp_path: Path) -> tuple[Path, Path]:
    """Create an SME working directory and a worktree root.

    Args:
        tmp_path: Pytest's temporary directory.

    Returns:
        The working directory and the worktree root.
    """
    workdir = tmp_path / "work"
    worktrees = tmp_path / "worktrees"
    workdir.mkdir()
    worktrees.mkdir()
    return workdir, worktrees


@pytest.mark.parametrize("autonomy", [Autonomy.SHADOW, Autonomy.OBSERVE])
def test_sme_below_propose_gets_only_read_tools(
    autonomy: Autonomy, dirs: tuple[Path, Path]
) -> None:
    """Shadow and observe SMEs read files but cannot edit, run commands or fetch."""
    workdir, worktrees = dirs
    policy = sme_policy(_context(autonomy, worktrees), workdir, tool_name(""))
    assert policy.tools == ("Read", "Glob", "Grep")
    assert policy.write_roots == ()
    assert set(policy.disallowed) == {*DANGEROUS, "Edit", "Write"}
    assert policy.refusal("Write", {"file_path": str(worktrees / "a" / "x.py")}) is not None


@pytest.mark.parametrize("autonomy", [Autonomy.PROPOSE, Autonomy.ACT])
def test_sme_that_pushes_edits_only_inside_its_worktrees(
    autonomy: Autonomy, dirs: tuple[Path, Path]
) -> None:
    """A propose or act SME may edit in its worktrees and nowhere else."""
    workdir, worktrees = dirs
    policy = sme_policy(_context(autonomy, worktrees), workdir, tool_name(""))
    assert policy.tools == ("Read", "Glob", "Grep", "Edit", "Write")
    assert set(policy.disallowed) == set(DANGEROUS)
    assert policy.refusal("Edit", {"file_path": str(worktrees / "b" / "x.py")}) is None
    assert policy.refusal("Write", {"file_path": str(workdir / "notes.md")}) is not None
    assert policy.refusal("Write", {"file_path": "/etc/hosts"}) is not None


@pytest.mark.parametrize("tool", DANGEROUS)
def test_withheld_tools_are_refused(tool: str, dirs: tuple[Path, Path]) -> None:
    """Bash, the web tools, notebooks and the CLI's subagents are refused at every level."""
    workdir, worktrees = dirs
    policy = sme_policy(_context(Autonomy.ACT, worktrees), workdir, tool_name(""))
    assert policy.refusal(tool, {"command": "cat ~/.aws/credentials"}) == (
        f"{tool} is not available to this agent"
    )


@pytest.mark.parametrize(
    ("tool", "arguments", "allowed"),
    [
        ("Read", {"file_path": "README.md"}, True),
        ("Read", {"file_path": "WORKTREE/repo/src/a.py"}, True),
        ("Read", {"file_path": "/etc/passwd"}, False),
        ("Read", {"file_path": "../../../etc/passwd"}, False),
        ("Grep", {"pattern": "token"}, True),
        ("Grep", {"pattern": "token", "path": "/"}, False),
        ("Glob", {"pattern": "**/*.py"}, True),
        ("Glob", {"pattern": "/etc/*"}, False),
        ("Glob", {"pattern": "../../**/*"}, False),
        ("Glob", {"pattern": "*.py", "path": "/Users"}, False),
    ],
)
def test_read_tools_stay_in_the_working_directory_and_worktrees(
    tool: str, arguments: dict[str, str], *, allowed: bool, dirs: tuple[Path, Path]
) -> None:
    """Read, Glob and Grep reach only the working directory and the worktrees."""
    workdir, worktrees = dirs
    policy = sme_policy(_context(Autonomy.OBSERVE, worktrees), workdir, tool_name(""))
    resolved = {key: value.replace("WORKTREE", str(worktrees)) for key, value in arguments.items()}
    assert (policy.refusal(tool, resolved) is None) is allowed


def test_a_symlink_out_of_a_root_is_refused(dirs: tuple[Path, Path], tmp_path: Path) -> None:
    """A path that resolves outside every root through a symlink is refused."""
    workdir, worktrees = dirs
    secret = tmp_path / "secret"
    secret.mkdir()
    (workdir / "escape").symlink_to(secret)
    policy = sme_policy(_context(Autonomy.OBSERVE, worktrees), workdir, tool_name(""))
    assert policy.refusal("Read", {"file_path": "escape/key"}) is not None


GIT_PATHS = (
    ".git",
    ".git/config",
    ".git/hooks/pre-commit",
    "sub/.git/config",
    "sub/.git",
    ".GIT/config",
    "src/../.git/HEAD",
)


@pytest.mark.parametrize("tool", ["Read", "Write", "Edit"])
@pytest.mark.parametrize("path", GIT_PATHS)
def test_subagent_file_tools_refuse_git_paths(tool: str, path: str, tmp_path: Path) -> None:
    """Read, Write and Edit refuse a `.git` file or anything under a `.git` directory."""
    worktree = tmp_path / "wt"
    (worktree / "src").mkdir(parents=True)
    policy = subagent_policy(worktree)
    reason = policy.refusal(tool, {"file_path": path})
    assert reason is not None
    assert ".git" in reason
    assert policy.refusal(tool, {"file_path": str(worktree / path)}) is not None


@pytest.mark.parametrize("path", ["WORKTREE/repo/.git/config", "WORKTREE/repo/.git"])
def test_sme_edits_refuse_git_paths_in_its_worktrees(path: str, dirs: tuple[Path, Path]) -> None:
    """An SME that may edit still may not read or write a worktree's `.git`."""
    workdir, worktrees = dirs
    policy = sme_policy(_context(Autonomy.ACT, worktrees), workdir, tool_name(""))
    target = path.replace("WORKTREE", str(worktrees))
    for tool in ("Read", "Write", "Edit"):
        assert policy.refusal(tool, {"file_path": target}) is not None
    assert policy.refusal("Edit", {"file_path": f"{worktrees}/repo/.gitignore"}) is None
    assert policy.refusal("Read", {"file_path": f"{worktrees}/repo/.github/ci.yml"}) is None


def test_a_symlink_into_git_is_refused(tmp_path: Path) -> None:
    """A path that reaches `.git` through a symlink is refused once resolved."""
    worktree = tmp_path / "wt"
    (worktree / ".git" / "hooks").mkdir(parents=True)
    (worktree / "innocent").symlink_to(worktree / ".git" / "hooks")
    policy = subagent_policy(worktree)
    assert policy.refusal("Write", {"file_path": "innocent/pre-commit"}) is not None


@pytest.mark.parametrize(
    ("tool", "arguments", "allowed"),
    [
        ("Glob", {"pattern": "**/*.py"}, True),
        ("Glob", {"pattern": "*"}, True),
        ("Glob", {"pattern": ".gitignore"}, True),
        ("Glob", {"pattern": ".git/**"}, False),
        ("Glob", {"pattern": "**/.git/config"}, False),
        ("Glob", {"pattern": "**/.g*/config"}, False),
        ("Glob", {"pattern": "{.git,src}/*"}, False),
        ("Glob", {"pattern": "*", "path": ".git"}, False),
        ("Grep", {"pattern": "token", "path": ".git"}, False),
        ("Grep", {"pattern": "token", "path": "sub/.git/config"}, False),
        ("Grep", {"pattern": "token", "glob": ".git/*"}, False),
        ("Grep", {"pattern": "token", "glob": "*.py"}, True),
    ],
)
def test_search_tools_refuse_git_paths(
    tool: str, arguments: dict[str, str], *, allowed: bool, tmp_path: Path
) -> None:
    """Glob and Grep may not search a `.git` path or name one in their pattern."""
    policy = subagent_policy(tmp_path)
    assert (policy.refusal(tool, arguments) is None) is allowed


async def test_guard_audits_a_git_refusal(tmp_path: Path) -> None:
    """A refused `.git` write is audited as denied."""
    audit = InMemoryAuditSink()
    guard = BuiltinGuard(subagent_policy(tmp_path), SME, audit, lambda: EPOCH)
    reason = await guard.check("Write", {"file_path": ".git/hooks/post-checkout"})
    assert reason is not None
    [event] = audit.events
    assert (event.tool, event.outcome) == ("Write", AuditOutcome.DENIED)


def test_own_mcp_tools_pass_and_others_do_not(dirs: tuple[Path, Path]) -> None:
    """The SME's own MCP tools gate themselves; another server's tools are refused."""
    workdir, worktrees = dirs
    policy = sme_policy(_context(Autonomy.OBSERVE, worktrees), workdir, tool_name(""))
    assert policy.refusal(tool_name("get_issue"), {}) is None
    assert policy.refusal("mcp__other__exfiltrate", {}) is not None


def test_subagent_reads_and_edits_only_its_worktree(tmp_path: Path) -> None:
    """A subagent's file tools reach its own worktree and nothing else."""
    mine = tmp_path / "mine"
    other = tmp_path / "other"
    mine.mkdir()
    other.mkdir()
    policy = subagent_policy(mine)
    assert policy.tools == ("Read", "Glob", "Grep", "Edit", "Write")
    assert set(policy.disallowed) == set(DANGEROUS)
    assert policy.refusal("Edit", {"file_path": "src/a.py"}) is None
    assert policy.refusal("Read", {"file_path": str(other / "a.py")}) is not None
    assert policy.refusal("Write", {"file_path": str(other / "a.py")}) is not None
    assert policy.refusal("Bash", {"command": "git push"}) is not None


def test_no_builtins_refuses_everything(tmp_path: Path) -> None:
    """With no built-ins, even a read in the working directory is refused."""
    policy = no_builtins(tmp_path)
    assert policy.tools == ()
    assert policy.refusal("Read", {"file_path": "a.txt"}) is not None


async def test_guard_audits_each_refusal_and_nothing_else(tmp_path: Path) -> None:
    """A refused call is audited as denied; an allowed one is not audited."""
    audit = InMemoryAuditSink()
    guard = BuiltinGuard(
        BuiltinPolicy(tools=("Read",), read_roots=(tmp_path,)), SME, audit, lambda: EPOCH
    )
    assert await guard.check("Read", {"file_path": "a.txt"}) is None
    reason = await guard.check("WebFetch", {"url": "https://example.com"})
    assert reason == "WebFetch is not available to this agent"
    [event] = audit.events
    assert (event.agent_id, event.tool, event.outcome, event.at) == (
        SME,
        "WebFetch",
        AuditOutcome.DENIED,
        EPOCH,
    )
    assert event.detail == reason


async def test_toolset_guard_audits_to_the_toolsets_sink(dirs: tuple[Path, Path]) -> None:
    """The toolset's guard follows its SME's autonomy and audits to its sink."""
    workdir, worktrees = dirs
    audit = InMemoryAuditSink()
    toolset = SmeToolset(_context(Autonomy.OBSERVE, worktrees), audit)
    guard = toolset.builtin_guard(workdir)
    assert guard.policy == sme_policy(
        _context(Autonomy.OBSERVE, worktrees), workdir, "mcp__omnissiah__"
    )
    assert await guard.check("Bash", {"command": "env"}) is not None
    assert [event.tool for event in audit.events] == ["Bash"]
