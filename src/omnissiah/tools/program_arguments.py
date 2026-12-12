"""Argument policies for granted programs whose own arguments can run other programs.

A tool profile may grant `git` or `gh` to Bash, and the Bash guard already refuses shells,
interpreters and launchers. Both programs can still run anything through their own
arguments: a `-c core.pager=` or `alias.x=!` setting, an `--upload-pack` or `--exec`
option, an `ext::` remote, a `gh` alias or extension. So each is held to an allowlist.

- `git` takes only the global options that cannot load configuration or a program, and
  only the subcommands listed in `GIT_SUBCOMMANDS`, so neither an alias nor a `git-<name>`
  program on the path runs. Options that name a program to run, write a file or load a
  template are refused under any unambiguous abbreviation git would accept, as are
  `<transport>::` remotes. `git config` may only read.
- `gh` takes only the commands listed in `GH_COMMANDS`, so neither an alias nor an
  extension runs. `auth` may only report status, `config` may only read, `--hostname`
  is refused so a call reaches only the configured forge, and `repo clone` and
  `repo fork` may not pass arguments through to git.

`confined_git_environment` is laid over a turn's environment whenever Bash is granted: it
drops the system and global git configuration and overrides the repository's, so a hook,
pager, editor, monitor, ssh command or credential helper set there never runs.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


@dataclass(frozen=True, slots=True)
class OptionRule:
    """The options a subcommand refuses on top of those every subcommand refuses.

    Attributes:
        long: Long options refused, including any abbreviation of them.
        short: Short option letters refused, alone or bundled with others.
    """

    long: tuple[str, ...] = ()
    short: str = ""


GIT_GLOBAL_FLAGS: Final = frozenset(
    {
        "--glob-pathspecs",
        "--icase-pathspecs",
        "--literal-pathspecs",
        "--no-advice",
        "--no-optional-locks",
        "--no-pager",
        "--no-replace-objects",
        "--noglob-pathspecs",
        "-P",
    }
)
GIT_DIRECTORY_FLAG: Final = "-C"
GIT_REFUSED_LONG: Final = (
    "--config",
    "--exec",
    "--ext-diff",
    "--help",
    "--open-files-in-pager",
    "--output",
    "--receive-pack",
    "--separate-git-dir",
    "--template",
    "--upload-pack",
)
UPLOAD_PACK: Final = OptionRule(short="u")
NO_EXTRA: Final = OptionRule()
GIT_SUBCOMMANDS: Final[Mapping[str, OptionRule]] = {
    "add": NO_EXTRA,
    "am": NO_EXTRA,
    "apply": NO_EXTRA,
    "blame": NO_EXTRA,
    "branch": NO_EXTRA,
    "cat-file": NO_EXTRA,
    "checkout": NO_EXTRA,
    "cherry-pick": NO_EXTRA,
    "clean": NO_EXTRA,
    "clone": OptionRule(short="cu"),
    "commit": NO_EXTRA,
    "config": NO_EXTRA,
    "describe": NO_EXTRA,
    "diff": NO_EXTRA,
    "diff-tree": NO_EXTRA,
    "fetch": UPLOAD_PACK,
    "for-each-ref": NO_EXTRA,
    "grep": OptionRule(short="O"),
    "init": NO_EXTRA,
    "log": NO_EXTRA,
    "ls-files": NO_EXTRA,
    "ls-remote": UPLOAD_PACK,
    "ls-tree": NO_EXTRA,
    "merge": NO_EXTRA,
    "merge-base": NO_EXTRA,
    "mv": NO_EXTRA,
    "pull": UPLOAD_PACK,
    "push": NO_EXTRA,
    "rebase": OptionRule(long=("--interactive",), short="ix"),
    "reflog": NO_EXTRA,
    "remote": NO_EXTRA,
    "reset": NO_EXTRA,
    "restore": NO_EXTRA,
    "rev-list": NO_EXTRA,
    "rev-parse": NO_EXTRA,
    "revert": NO_EXTRA,
    "rm": NO_EXTRA,
    "shortlog": NO_EXTRA,
    "show": NO_EXTRA,
    "show-ref": NO_EXTRA,
    "stash": NO_EXTRA,
    "status": NO_EXTRA,
    "switch": NO_EXTRA,
    "tag": NO_EXTRA,
    "version": NO_EXTRA,
    "worktree": NO_EXTRA,
}
GIT_CONFIG_READS: Final = frozenset(
    {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"}
)
GIT_CONFIG_READ_ACTIONS: Final = frozenset({"get", "list"})
GIT_CONFIG_WRITES: Final = (
    "--add",
    "--edit",
    "--remove-section",
    "--rename-section",
    "--replace-all",
    "--unset",
    "--unset-all",
)
REMOTE_HELPER: Final = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*::")
END_OF_OPTIONS: Final = "--"

GH_COMMANDS: Final = frozenset(
    {
        "api",
        "attestation",
        "auth",
        "cache",
        "config",
        "gist",
        "gpg-key",
        "issue",
        "label",
        "org",
        "pr",
        "project",
        "release",
        "repo",
        "ruleset",
        "run",
        "search",
        "secret",
        "ssh-key",
        "status",
        "variable",
        "version",
        "workflow",
    }
)
GH_SUBCOMMANDS: Final[Mapping[str, frozenset[str]]] = {
    "auth": frozenset({"status"}),
    "config": frozenset({"get", "list"}),
}
GH_HOSTNAME: Final = "--hostname"
GH_GIT_PASSTHROUGH: Final = frozenset({"clone", "fork"})

GIT_CONFIG_OVERRIDES: Final = (
    ("core.hooksPath", os.devnull),
    ("core.fsmonitor", "false"),
    ("core.pager", "cat"),
    ("core.editor", "false"),
    ("sequence.editor", "false"),
    ("core.sshCommand", "ssh"),
    ("credential.helper", ""),
    ("protocol.ext.allow", "never"),
    ("protocol.fd.allow", "never"),
    ("safe.bareRepository", "explicit"),
)


def argument_refusal(words: Sequence[str]) -> str | None:
    """Decide whether a granted program's arguments could make it run another program.

    Args:
        words: The command's words, its program first.

    Returns:
        Why the arguments are refused, or None if they may run. Programs without an
        argument policy are not checked here.
    """
    if not words:
        return None
    if words[0] == "git":
        return _git_refusal(words[1:])
    if words[0] == "gh":
        return _gh_refusal(words[1:])
    return None


def confined_git_environment() -> dict[str, str]:
    """Build the variables that keep git from loading a program from its configuration.

    Returns:
        Variables that skip the system and global configuration, turn off credential
        prompts, and override the repository's hooks, pager, editors, fsmonitor, ssh
        command and credential helpers, refuse the `ext` and `fd` transports, and refuse
        implicit bare repositories.
    """
    env = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": str(len(GIT_CONFIG_OVERRIDES)),
    }
    for index, (key, value) in enumerate(GIT_CONFIG_OVERRIDES):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def _refused(program: str, word: str) -> str:
    """Word a refusal of one argument.

    Args:
        program: The program.
        word: The refused argument.

    Returns:
        The refusal.
    """
    return f"Bash may not run {program!r} with {word!r}: it could run another program"


def _git_refusal(arguments: Sequence[str]) -> str | None:
    """Decide whether git's arguments stay within its allowlist.

    Args:
        arguments: The words after `git`.

    Returns:
        Why they are refused, or None if they may run.
    """
    helper = next((word for word in arguments if REMOTE_HELPER.match(word)), None)
    if helper is not None:
        return _refused("git", helper)
    index, reason = _git_global_options(arguments)
    if reason is not None:
        return reason
    return _git_subcommand_refusal(arguments[index], arguments[index + 1 :])


def _git_global_options(arguments: Sequence[str]) -> tuple[int, str | None]:
    """Check the global options before git's subcommand.

    Args:
        arguments: The words after `git`.

    Returns:
        The subcommand's index, and why the global options are refused or None.
    """
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        word = arguments[index]
        if word == GIT_DIRECTORY_FLAG:
            index += 2
            continue
        if word not in GIT_GLOBAL_FLAGS:
            return index, _refused("git", word)
        index += 1
    if index >= len(arguments):
        return index, "Bash may run 'git' only with a subcommand"
    return index, None


def _git_subcommand_refusal(subcommand: str, arguments: Sequence[str]) -> str | None:
    """Decide whether a git subcommand and its arguments stay within the allowlist.

    Args:
        subcommand: The subcommand.
        arguments: The words after it.

    Returns:
        Why they are refused, or None if they may run.
    """
    rule = GIT_SUBCOMMANDS.get(subcommand)
    if rule is None:
        allowed = ", ".join(sorted(GIT_SUBCOMMANDS))
        return f"Bash may not run 'git {subcommand}': git may run only {allowed}"
    options = _options(arguments)
    for word in options:
        if _matches_long(word, GIT_REFUSED_LONG + rule.long) or _bundles(word, rule.short):
            return _refused("git", word)
    if subcommand == "config":
        return _git_config_refusal(arguments, options)
    return None


def _git_config_refusal(arguments: Sequence[str], options: Sequence[str]) -> str | None:
    """Decide whether a `git config` call only reads.

    Args:
        arguments: The words after `config`.
        options: Those of them that are options.

    Returns:
        Why the call is refused, or None if it only reads.
    """
    writes = [word for word in options if _matches_long(word, GIT_CONFIG_WRITES)]
    reads = GIT_CONFIG_READS.intersection(options) or (
        arguments[:1] and arguments[0] in GIT_CONFIG_READ_ACTIONS
    )
    if writes or not reads:
        return "Bash may run 'git config' only to read: it could set a program to run"
    return None


def _options(arguments: Sequence[str]) -> list[str]:
    """List the options among a subcommand's arguments.

    Args:
        arguments: The words after the subcommand.

    Returns:
        Every word that starts with a dash, up to a bare `--`.
    """
    found: list[str] = []
    for word in arguments:
        if word == END_OF_OPTIONS:
            break
        if word.startswith("-"):
            found.append(word)
    return found


def _matches_long(word: str, refused: Sequence[str]) -> bool:
    """Tell whether an option is a refused long option or an abbreviation git would expand.

    Args:
        word: The option, with any `=value`.
        refused: The refused long options.

    Returns:
        True when the option's name is a refused option or a prefix of one.
    """
    if not word.startswith("--") or word == END_OF_OPTIONS:
        return False
    name = word.split("=", 1)[0]
    return any(option.startswith(name) for option in refused)


def _bundles(word: str, letters: str) -> bool:
    """Tell whether a short option word sets any of some option letters.

    Args:
        word: The option word.
        letters: The refused letters.

    Returns:
        True when the word is a single-dash option holding one of the letters. A letter
        inside an attached value counts too, which only ever refuses more.
    """
    if word.startswith("--") or not word.startswith("-"):
        return False
    return any(letter in word[1:] for letter in letters)


def _gh_refusal(arguments: Sequence[str]) -> str | None:
    """Decide whether gh's arguments stay within its allowlist.

    Args:
        arguments: The words after `gh`.

    Returns:
        Why they are refused, or None if they may run.
    """
    command = arguments[0] if arguments else ""
    if command not in GH_COMMANDS:
        allowed = ", ".join(sorted(GH_COMMANDS))
        return f"Bash may not run 'gh {command}': gh may run only {allowed}"
    subcommand = arguments[1] if len(arguments) > 1 else ""
    limited = GH_SUBCOMMANDS.get(command)
    if limited is not None and subcommand not in limited:
        allowed = ", ".join(sorted(limited))
        return f"Bash may not run 'gh {command} {subcommand}': only {allowed}"
    for word in arguments:
        if word.split("=", 1)[0] == GH_HOSTNAME:
            return f"Bash may not run 'gh' with {GH_HOSTNAME}: it reaches only the forge"
    if command == "repo" and subcommand in GH_GIT_PASSTHROUGH and END_OF_OPTIONS in arguments:
        return _refused("gh", END_OF_OPTIONS)
    return None
