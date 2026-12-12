"""The Claude CLI's built-in tools an agent may use, and where it may use them.

An SME acts on the tracker and forge only through Omnissiah's MCP tools, which check
autonomy and audit every call. The CLI also ships built-in tools that bypass that layer,
so every agent gets an explicit list of them and a permission check over each call:

- An SME may read files with Read, Glob and Grep, in its working directory and its
  repositories' worktrees. It never gets Edit or Write: it plans and reviews, and every
  code change goes through a subagent. With propose autonomy or more, and not in shadow,
  a granted git may still write inside its repositories' worktrees, so it can commit.
- A subagent may read and change files with Read, Glob, Grep, Edit and Write, only inside
  its own worktree. Its SME commits and verifies the work.
- No agent gets the web tools, notebook edits or the CLI's own subagents. No agent gets
  Bash unless its scopes' tool profile grants it programs, and then each Bash call must be
  one plain command whose program is one of them: no shell operators, substitutions,
  redirections or paths to a program, so a granted `gh` cannot chain into anything else.
  A granted `git` or `gh` is further held to an argument allowlist, so neither can run
  another program through its own options, configuration, aliases or extensions, and to
  the same roots as the file tools: it writes only inside the worktrees, and reads or
  uploads only inside the directories Read may reach.
- An SME may call the tools of an MCP server its tool profile grants, and no other.
- No file tool may reach a `.git` directory or file, or name one in a pattern, so an
  agent can neither read a repository's credentials and config nor rewrite its hooks.
  Every Grep also carries an exclusion of `.git`, so a recursive search that names no
  path stays out of it whatever the CLI's search tool skips by default.
- No path or Glob pattern may start with `~`, after the surrounding white space the CLI
  trims, since the CLI reads `~` and `~/` from the home directory. The guard refuses them
  rather than expanding them. No Glob pattern may hold a `..` component, since a glob
  engine can climb out of a root after a wildcard that the guard cannot resolve.

Every refused call is audited as denied.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from itertools import pairwise
from pathlib import Path, PurePath
from typing import TYPE_CHECKING

from omnissiah.core.manifest import Autonomy
from omnissiah.core.models import AuditEvent, AuditOutcome
from omnissiah.core.tool_profiles import runs_programs
from omnissiah.observability.redaction import redact_text
from omnissiah.tools.program_arguments import PathRoots, argument_refusal

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from omnissiah.core.interfaces import AuditSink
    from omnissiah.core.models import AgentId
    from omnissiah.core.tool_profiles import ToolGrant
    from omnissiah.observability.redaction import Redactor
    from omnissiah.tools.context import ToolContext

READ_TOOLS = ("Read", "Glob", "Grep")
EDIT_TOOLS = ("Edit", "Write")
DENIED_TOOLS = ("Agent", "Bash", "NotebookEdit", "Task", "WebFetch", "WebSearch")
PATH_ARGUMENTS = ("file_path", "path")
SHELL_TOOL = "Bash"
SHELL_CONTROL = frozenset(";&|<>`$(){}\\\n\r!")
MCP_TOOL_PREFIX = "mcp__"
TOKEN_PRINTING_WORDS = frozenset(
    {
        "--show-token",
        "export-credentials",
        "get-authorization-token",
        "get-session-token",
        "print-access-token",
        "print-identity-token",
    }
)
TOKEN_PRINTING_PAIR = ("auth", "token")
EDIT_AUTONOMY = Autonomy.PROPOSE
GLOB_CHARACTERS = frozenset("*?[{")
GIT_DIRECTORY = ".git"
PATTERN_ARGUMENTS = {"Glob": "pattern", "Grep": "glob"}
GIT_EXCLUSION = "!.[gG][iI][tT]"
HOME_PREFIX = "~"
PARENT_DIRECTORY = ".."
PATTERN_SEPARATORS = ("/", "\\")
CLI_TRIMMED = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008"
    "\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)


@dataclass(frozen=True, slots=True)
class BuiltinPolicy:
    """Which built-in tools an agent may use, and the directories it may use them in.

    Attributes:
        tools: The built-in tools the agent is given. Every other one is withheld.
        read_roots: The directories Read, Glob and Grep may reach. The first is the
            agent's working directory, which a relative path or a missing path means.
        write_roots: The directories Edit, Write and a granted git or gh may write in.
        mcp_prefix: The prefix of the MCP tools the agent's own server serves, which gate
            themselves, or an empty string for none.
        commands: The programs a Bash call may run, when the agent is given Bash.
        granted_prefixes: The prefixes of the tools of the extra MCP servers the agent's
            tool profile grants.
        widenable: Whether a tool profile may widen the policy: only for an SME at or
            above the edit autonomy floor and not in shadow.
    """

    tools: tuple[str, ...]
    read_roots: tuple[Path, ...]
    write_roots: tuple[Path, ...] = ()
    mcp_prefix: str = ""
    commands: frozenset[str] = frozenset()
    granted_prefixes: tuple[str, ...] = ()
    widenable: bool = False

    @property
    def disallowed(self) -> tuple[str, ...]:
        """The built-in tools removed from the agent's context entirely."""
        denied = tuple(name for name in DENIED_TOOLS if name not in self.tools)
        withheld = tuple(name for name in EDIT_TOOLS if name not in self.tools)
        return denied + withheld

    def refusal(self, tool: str, arguments: Mapping[str, object]) -> str | None:
        """Decide whether the agent may make one tool call.

        Args:
            tool: The tool's name as the CLI reports it.
            arguments: The call's input.

        Returns:
            Why the call is refused, or None if it may run.
        """
        if (self.mcp_prefix and tool.startswith(self.mcp_prefix)) or tool.startswith(
            self.granted_prefixes
        ):
            return None
        if tool not in self.tools:
            return f"{tool} is not available to this agent"
        reason = (
            command_refusal(
                arguments.get("command"),
                self.commands,
                PathRoots(self.read_roots[0], self.read_roots, self.write_roots),
            )
            if tool == SHELL_TOOL
            else _spelling_refusal(tool, arguments)
        )
        if tool == SHELL_TOOL or reason is not None:
            return reason
        roots = self.write_roots if tool in EDIT_TOOLS else self.read_roots
        for target in self.targets(tool, arguments):
            containing = [root for root in roots if _within(target, root)]
            if not containing:
                return f"{tool} may not reach {target}"
            if any(_inside_git(target, root) for root in containing):
                return f"{tool} may not reach {target}: it is inside a .git path"
        return None

    def scoped_input(self, tool: str, arguments: Mapping[str, object]) -> dict[str, object] | None:
        """Rewrite an allowed call so a recursive search cannot descend into `.git`.

        The CLI splits Grep's `glob` on whitespace and commas into ripgrep `--glob`
        arguments, where a later glob takes precedence, so appending a negated `.git`
        glob keeps the agent's own filter and excludes every `.git` directory or file
        at any depth, in any case.

        Args:
            tool: The tool's name as the CLI reports it.
            arguments: The call's input.

        Returns:
            The input to run instead, or None to run the call as asked.
        """
        if tool != "Grep":
            return None
        glob = arguments.get("glob")
        filters = glob if isinstance(glob, str) else ""
        return {**arguments, "glob": f"{filters} {GIT_EXCLUSION}".strip()}

    def targets(self, tool: str, arguments: Mapping[str, object]) -> tuple[Path, ...]:
        """Find every path a file tool's call reaches.

        Args:
            tool: The tool's name.
            arguments: The call's input.

        Returns:
            The paths, trimmed of the white space the CLI trims, then resolved against the
            working directory and through any symlinks. A call without a path reaches the
            working directory, and a Glob pattern also reaches the directory its fixed
            leading part names.
        """
        workdir = self.read_roots[0]
        found = [
            (workdir / trimmed).resolve()
            for key in PATH_ARGUMENTS
            if isinstance(value := arguments.get(key), str) and (trimmed := _trimmed(value))
        ] or [workdir.resolve()]
        pattern = arguments.get("pattern")
        if tool == "Glob" and isinstance(pattern, str):
            found.append((found[0] / _fixed_prefix(_trimmed(pattern))).resolve())
        return tuple(found)


def command_refusal(
    command: object, allowed: frozenset[str], roots: PathRoots | None = None
) -> str | None:
    """Decide whether a Bash command runs only a granted program.

    Args:
        command: The call's `command` argument.
        allowed: The programs the agent's tool profile grants, by bare name.
        roots: Where the agent may read and write, or None to skip the path checks.

    Returns:
        Why the command is refused, or None if it is one plain call of a granted program
        that neither runs another program, directly or through its own arguments, nor
        prints a credential, nor names a path outside the roots.
    """
    if not isinstance(command, str) or not command.strip():
        return "Bash needs a command"
    if SHELL_CONTROL.intersection(command):
        return (
            "Bash may run only one plain command: shell operators, substitutions and "
            "redirections are refused"
        )
    try:
        words = shlex.split(command)
    except ValueError:
        return "Bash could not parse the command"
    program = words[0] if words else ""
    if program not in allowed or runs_programs(program):
        granted = ", ".join(sorted(name for name in allowed if not runs_programs(name)))
        granted = granted or "none"
        return f"Bash may not run {program!r}: this agent's tool profile grants {granted}"
    if _prints_token(words):
        return f"Bash may not run {program!r} to print a credential"
    return argument_refusal(words, roots)


def _prints_token(words: list[str]) -> bool:
    """Tell whether a command asks its program to print a credential.

    Args:
        words: The command's words.

    Returns:
        True for `auth token`, `--show-token` and the cloud CLIs' token-printing
        subcommands.
    """
    pairs = pairwise(words)
    return (
        any(word.split("=", 1)[0] in TOKEN_PRINTING_WORDS for word in words)
        or TOKEN_PRINTING_PAIR in pairs
    )


def grant_policy(policy: BuiltinPolicy, grant: ToolGrant) -> BuiltinPolicy:
    """Widen a policy by what an SME's tool profile grants.

    Args:
        policy: The policy from the SME's autonomy and repositories.
        grant: Its scopes' merged tool profile.

    Returns:
        The policy with Bash confined to the granted programs, if any, and the granted MCP
        servers' tools allowed. A minimal grant, or a policy below the autonomy floor,
        returns the policy unchanged, so Bash and the granted servers stay refused.
    """
    if grant.minimal or not policy.widenable:
        return policy
    shell = (SHELL_TOOL,) if grant.binaries else ()
    return replace(
        policy,
        tools=policy.tools + shell,
        commands=grant.binaries,
        granted_prefixes=tuple(f"{MCP_TOOL_PREFIX}{server.name}__" for server in grant.mcp_servers),
    )


def _trimmed(value: str) -> str:
    """Trim a path the way the CLI does before it reads it.

    Args:
        value: The path as the agent gave it.

    Returns:
        The path without the leading and trailing white space JavaScript's `trim` removes.
    """
    return value.strip(CLI_TRIMMED)


def _spellings(tool: str, arguments: Mapping[str, object]) -> tuple[str, ...]:
    """Collect the paths and Glob pattern of a call, trimmed as the CLI trims them.

    Args:
        tool: The tool's name.
        arguments: The call's input.

    Returns:
        Every path argument, and a Glob call's pattern, after trimming.
    """
    keys = (*PATH_ARGUMENTS, "pattern") if tool == "Glob" else PATH_ARGUMENTS
    return tuple(_trimmed(value) for key in keys if isinstance(value := arguments.get(key), str))


def _spelling_refusal(tool: str, arguments: Mapping[str, object]) -> str | None:
    """Refuse a call for how it spells its paths, before any of them is resolved.

    Args:
        tool: The tool's name.
        arguments: The call's input.

    Returns:
        Why the call is refused, or None if its spelling is acceptable.
    """
    home = next(
        (value for value in _spellings(tool, arguments) if value.startswith(HOME_PREFIX)), None
    )
    if home is not None:
        return f"{tool} may not reach {home}: a path starting with ~ is refused"
    pattern = arguments.get(PATTERN_ARGUMENTS.get(tool, ""))
    if not isinstance(pattern, str):
        return None
    if tool == "Glob" and _climbs(pattern):
        return f"{tool} may not climb out of a directory with {pattern}"
    if _names_git(pattern):
        return f"{tool} may not match .git paths with {pattern}"
    return None


def _climbs(pattern: str) -> bool:
    """Tell whether a glob pattern holds a `..` component anywhere.

    Args:
        pattern: The pattern.

    Returns:
        True if splitting it on either path separator yields a `..` component.
    """
    parts = [pattern]
    for separator in PATTERN_SEPARATORS:
        parts = [piece for part in parts for piece in part.split(separator)]
    return PARENT_DIRECTORY in parts


def _fixed_prefix(pattern: str) -> PurePath:
    """Take the leading components of a glob pattern that hold no wildcard.

    Args:
        pattern: The pattern.

    Returns:
        Those components, absolute if the pattern is, or `.` if there are none.
    """
    fixed: list[str] = []
    for part in PurePath(pattern).parts:
        if GLOB_CHARACTERS.intersection(part):
            break
        fixed.append(part)
    return PurePath(*fixed) if fixed else PurePath()


def _within(path: Path, root: Path) -> bool:
    """Tell whether a resolved path lies inside a directory.

    Args:
        path: The resolved path.
        root: The directory.

    Returns:
        True if `path` is `root` or below it.
    """
    return path.is_relative_to(root.resolve())


def _is_git(name: str) -> bool:
    """Tell whether a path component names a git directory or file.

    Args:
        name: The component.

    Returns:
        True if it is `.git`, in any case, since macOS and Windows filesystems ignore case.
    """
    return name.casefold() == GIT_DIRECTORY


def _inside_git(path: Path, root: Path) -> bool:
    """Tell whether a resolved path inside a root passes through a `.git` component.

    Args:
        path: The resolved path.
        root: A directory that holds it.

    Returns:
        True if any component below `root` is `.git`, which covers a worktree's `.git`
        file as well as everything under a `.git` directory at any depth.
    """
    return any(_is_git(part) for part in path.relative_to(root.resolve()).parts)


def _names_git(pattern: str) -> bool:
    """Tell whether a glob pattern can name a `.git` component explicitly.

    A component that starts with a dot and matches `.git`, such as `.git`, `.g*` or
    `.[g]it`, names one, and so does a brace alternation that spells it out. Leading
    wildcards like `*` and `**` are left alone: they do not match dot-names.

    Args:
        pattern: The pattern.

    Returns:
        True if some component of the pattern can match `.git`.
    """
    for part in PurePath(pattern).parts:
        folded = part.casefold()
        if folded.startswith(".") and fnmatchcase(GIT_DIRECTORY, folded):
            return True
        if "{" in folded and GIT_DIRECTORY in folded:
            return True
    return False


def sme_policy(context: ToolContext, workdir: Path, mcp_prefix: str) -> BuiltinPolicy:
    """Build an SME's built-in tool policy from its autonomy and repositories.

    Args:
        context: The SME, its autonomy and its repositories.
        workdir: The directory its turns run in.
        mcp_prefix: The prefix of its own MCP tools.

    Returns:
        Read tools over its working directory and worktrees, and never Edit or Write, so
        every code change goes through a subagent. Its worktrees are write roots for a
        granted git when it writes code, may push branches and is not in shadow. Only a
        policy at or above that autonomy, outside shadow, may be widened by a profile.
    """
    worktrees = tuple(access.worktrees for access in context.repos.values())
    edits = context.writes_code and context.allows(EDIT_AUTONOMY) and not context.shadowed
    return BuiltinPolicy(
        tools=READ_TOOLS,
        read_roots=(workdir, *worktrees),
        write_roots=worktrees if edits else (),
        mcp_prefix=mcp_prefix,
        widenable=context.allows(EDIT_AUTONOMY) and not context.shadowed,
    )


def subagent_policy(worktree: Path) -> BuiltinPolicy:
    """Build a subagent's built-in tool policy.

    Args:
        worktree: The subagent's worktree, its working directory.

    Returns:
        Read and edit tools, confined to the worktree.
    """
    return BuiltinPolicy(
        tools=READ_TOOLS + EDIT_TOOLS, read_roots=(worktree,), write_roots=(worktree,)
    )


def no_builtins(workdir: Path) -> BuiltinPolicy:
    """Build a policy that gives an agent no built-in tools at all.

    Args:
        workdir: The agent's working directory.

    Returns:
        The policy.
    """
    return BuiltinPolicy(tools=(), read_roots=(workdir,))


def _utc_now() -> datetime:
    """Read the current time.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


class BuiltinGuard:
    """Checks each built-in tool call against a policy and audits every refusal."""

    def __init__(
        self,
        policy: BuiltinPolicy,
        agent_id: AgentId,
        audit: AuditSink | None,
        clock: Callable[[], datetime] = _utc_now,
        known: Redactor | None = None,
    ) -> None:
        """Create the guard.

        Args:
            policy: What the agent may use, and where.
            agent_id: The agent, for the audit trail.
            audit: Where refusals are recorded, or None to record nothing.
            clock: The current time, for audit events.
            known: Secret values to mask in what refusals record, or None.
        """
        self.policy = policy
        self._agent_id = agent_id
        self._audit = audit
        self._clock = clock
        self._known = known

    def granted(self, grant: ToolGrant, known: Redactor) -> BuiltinGuard:
        """Build the same guard over a policy widened by a tool profile.

        Args:
            grant: The SME's merged tool profile.
            known: The turn's credential values, masked in every refusal it records.

        Returns:
            A new guard.
        """
        policy = grant_policy(self.policy, grant)
        return BuiltinGuard(policy, self._agent_id, self._audit, self._clock, known)

    async def check(self, tool: str, arguments: Mapping[str, object]) -> str | None:
        """Decide one call, auditing it if refused.

        Args:
            tool: The tool's name as the CLI reports it.
            arguments: The call's input.

        Returns:
            Why the call is refused, or None if it may run.
        """
        reason = self.policy.refusal(tool, arguments)
        if reason is not None and self._audit is not None:
            await self._audit.record(
                AuditEvent(
                    agent_id=self._agent_id,
                    tool=tool,
                    outcome=AuditOutcome.DENIED,
                    at=self._clock(),
                    detail=redact_text(reason, self._known),
                )
            )
        return reason
