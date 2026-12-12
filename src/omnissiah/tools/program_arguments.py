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

Given the agent's roots, each call is also held to them as the file tools are. git's
directory, after any `-C`, must be inside the read roots for a subcommand that only reads
and inside the write roots for any other. Every operand and option value either program
could read as a path, including gh's `@file` fields and `--input`, must resolve inside the
read roots, and the destination of `git clone`, `git init`, `git worktree`, `gh repo clone`,
`gh gist clone`, `gh release download` and `gh run download`, or the working directory of a
gh command that checks out or clones into it, inside the write roots. Neither may name a
`.git` path or a path the shell would expand from `~`, and a glob is checked by its matches.

`confined_git_environment` is laid over a turn's environment whenever Bash is granted: it
drops the system and global git configuration and overrides the repository's, so a hook,
pager, editor, monitor, ssh command or credential helper set there never runs.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence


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


def argument_refusal(words: Sequence[str], roots: PathRoots | None = None) -> str | None:
    """Decide whether a granted program's arguments could run a program or escape the roots.

    Args:
        words: The command's words, its program first.
        roots: Where the agent may read and write, or None to check only for programs.

    Returns:
        Why the arguments are refused, or None if they may run. Programs without an
        argument policy are not checked here.
    """
    if not words:
        return None
    reason = None
    if words[0] == "git":
        reason = _git_refusal(words[1:])
    elif words[0] == "gh":
        reason = _gh_refusal(words[1:])
    if reason is not None or roots is None:
        return reason
    return path_refusal(words, roots)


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


@dataclass(frozen=True, slots=True)
class PathRoots:
    """The directories a granted program's arguments may reach, as the file tools see them.

    Attributes:
        workdir: The directory the program runs in.
        read: The directories it may read from or upload.
        write: The directories it may write into.
    """

    workdir: Path
    read: tuple[Path, ...]
    write: tuple[Path, ...] = ()


GIT_READ_ONLY: Final = frozenset(
    {
        "blame",
        "cat-file",
        "config",
        "describe",
        "diff",
        "diff-tree",
        "for-each-ref",
        "grep",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "merge-base",
        "rev-list",
        "rev-parse",
        "shortlog",
        "show",
        "show-ref",
        "status",
        "version",
    }
)
GIT_DESTINATIONS: Final = frozenset({"clone", "init", "worktree"})
GIT_TEXT_LONG: Final = ("--message",)
TEXT_SHORT: Final = "m"
GH_TEXT_LONG: Final = frozenset({"--body", "--message", "--notes", "--title"})
GH_TEXT_SHORT: Final = "bmnt"
GH_CLONES: Final = frozenset({("repo", "clone"), ("gist", "clone")})
GH_CLONE_VALUED: Final = frozenset({"-u", "--upstream-remote-name"})
GH_DOWNLOADS: Final = frozenset({("release", "download"), ("run", "download")})
GH_DIRECTORY: Final = ("-D", "--dir")
GH_OUTPUT: Final = ("-O", "--output")
GH_WRITES_WORKDIR: Final = frozenset(
    {("attestation", "download"), ("pr", "checkout"), ("repo", "set-default"), ("repo", "sync")}
)
GH_CLONE_FLAGS: Final[Mapping[tuple[str, str], tuple[str, ...]]] = {
    ("issue", "develop"): ("-c", "--checkout"),
    ("repo", "create"): ("-c", "--clone"),
    ("repo", "fork"): ("--clone",),
}
STDIO: Final = "-"
FILE_FIELD: Final = "=@"
FILE_PREFIX: Final = "@"
HOME: Final = "~"
GLOB_MAGIC: Final = frozenset("*?[")
DOT_GIT: Final = ".git"
SHORT_OPTION: Final = 2


def path_refusal(words: Sequence[str], roots: PathRoots) -> str | None:
    """Decide whether a granted git or gh call reads or writes outside the agent's roots.

    Args:
        words: The command's words, its program first, already past `argument_refusal`.
        roots: Where the agent may read and write.

    Returns:
        Why the call is refused, or None if every path it names stays inside the roots.
    """
    if not words:
        return None
    if words[0] == "git":
        return _git_path_refusal(words[1:], roots)
    if words[0] == "gh":
        return _gh_path_refusal(words[1:], roots)
    return None


def _git_path_refusal(arguments: Sequence[str], roots: PathRoots) -> str | None:
    """Hold git's directory, its file operands and its destinations to the roots.

    Args:
        arguments: The words after `git`.
        roots: Where the agent may read and write.

    Returns:
        Why the call is refused, or None if it stays inside the roots.
    """
    cwd = roots.workdir
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        if arguments[index] == GIT_DIRECTORY_FLAG and index + 1 < len(arguments):
            directory = arguments[index + 1]
            if _homeward(directory):
                return _home_refusal("git", directory)
            cwd = _resolve(cwd, directory)
            index += 2
            continue
        index += 1
    if index >= len(arguments):
        return None
    subcommand, rest = arguments[index], arguments[index + 1 :]
    writes = subcommand not in GIT_READ_ONLY
    reason = _place_refusal("git", subcommand, cwd, roots, writes=writes)
    if reason is not None:
        return reason
    if subcommand in GIT_DESTINATIONS:
        reason = _writes_refusal("git", cwd, _positionals(rest, _git_text_option), roots)
        if reason is not None:
            return reason
    return _reads_refusal("git", cwd, _candidates(rest, _git_text_option), roots)


def _gh_path_refusal(arguments: Sequence[str], roots: PathRoots) -> str | None:
    """Hold gh's uploaded files, clone targets and downloads to the roots.

    Args:
        arguments: The words after `gh`.
        roots: Where the agent may read and write.

    Returns:
        Why the call is refused, or None if it stays inside the roots.
    """
    cwd = roots.workdir
    pair = (arguments[0] if arguments else "", arguments[1] if len(arguments) > 1 else "")
    rest = arguments[2:]
    targets = _gh_write_targets(pair, rest)
    reason = None
    if targets == []:
        reason = _place_refusal("gh", " ".join(pair), cwd, roots, writes=True)
    elif targets is not None:
        reason = _writes_refusal("gh", cwd, targets, roots)
    if reason is not None:
        return reason
    return _reads_refusal("gh", cwd, _candidates(arguments, _gh_text_option), roots)


def _gh_write_targets(pair: tuple[str, str], rest: Sequence[str]) -> list[str] | None:
    """Find where a gh call writes files.

    Args:
        pair: The command and subcommand.
        rest: The words after them.

    Returns:
        The paths it writes, an empty list when it writes into its working directory, or
        None when it writes no local file.
    """
    if pair in GH_CLONES:
        operands = _positionals(rest, _gh_text_option, GH_CLONE_VALUED)
        return operands[1:]
    if pair in GH_DOWNLOADS:
        directories = _option_values(rest, *GH_DIRECTORY)
        outputs = _option_values(rest, *GH_OUTPUT) if pair[0] == "release" else []
        files = [value for value in outputs if value != STDIO]
        if outputs and not files and not directories:
            return None
        return directories + files
    if pair in GH_WRITES_WORKDIR:
        return []
    flags = GH_CLONE_FLAGS.get(pair, ())
    if any(_sets_flag(word, flags) for word in rest):
        return []
    return None


def _sets_flag(word: str, flags: Sequence[str]) -> bool:
    """Tell whether a word turns on one of some boolean flags.

    Args:
        word: The word.
        flags: The flags, long or short.

    Returns:
        True for the bare flag or its `=true` form, or a short flag bundled with others.
    """
    name, _, value = word.partition("=")
    if name in flags:
        return value.lower() != "false"
    shorts = "".join(flag[1] for flag in flags if len(flag) == SHORT_OPTION)
    return bool(shorts) and _bundles(word, shorts)


def _option_values(arguments: Sequence[str], short: str, long: str) -> list[str]:
    """Collect the values given to one gh option.

    Args:
        arguments: The words to search.
        short: The option's short form, such as `-D`.
        long: Its long form, such as `--dir`.

    Returns:
        Every value, whether detached, attached with `=` or attached to the short form.
    """
    values: list[str] = []
    for index, word in enumerate(arguments):
        if word == END_OF_OPTIONS:
            break
        if word in {short, long}:
            values.extend(arguments[index + 1 : index + 2])
        elif word.startswith(f"{long}="):
            values.append(word.split("=", 1)[1])
        elif word.startswith(short) and not word.startswith("--"):
            values.append(word[len(short) :].removeprefix("="))
    return values


def _git_text_option(word: str) -> bool:
    """Tell whether a git option word takes free text as its next word.

    Args:
        word: The option word.

    Returns:
        True for `--message`, any abbreviation git expands to it, and `-m` alone or last
        in a bundle.
    """
    if word.startswith("--"):
        return "=" not in word and _matches_long(word, GIT_TEXT_LONG)
    return word.startswith("-") and len(word) > 1 and word[-1] in TEXT_SHORT


def _gh_text_option(word: str) -> bool:
    """Tell whether a gh option word takes free text as its next word.

    Args:
        word: The option word.

    Returns:
        True for a title, body, notes or message option, long or short.
    """
    if word.startswith("--"):
        return word in GH_TEXT_LONG
    return len(word) == SHORT_OPTION and word[0] == "-" and word[1] in GH_TEXT_SHORT


def _is_text_value(word: str, is_text: Callable[[str], bool]) -> bool:
    """Tell whether an option word attaches free text, such as `--body=...` or `-mtext`.

    Args:
        word: The option word.
        is_text: Whether a bare option word takes free text next.

    Returns:
        True when the word's own value is free text rather than a path.
    """
    if word.startswith("--"):
        return "=" in word and is_text(word.split("=", 1)[0])
    return len(word) > SHORT_OPTION and is_text(word[:SHORT_OPTION])


def _candidates(arguments: Sequence[str], is_text: Callable[[str], bool]) -> list[str]:
    """List every argument a program could read as a path.

    Args:
        arguments: The words to search.
        is_text: Whether an option word takes free text next, which is skipped.

    Returns:
        Each operand, each option's attached value, and each `@file` a field names.
    """
    found: list[str] = []
    options = True
    skip = False
    for word in arguments:
        if skip:
            skip = False
            continue
        if options and word == END_OF_OPTIONS:
            options = False
            continue
        if options and word.startswith("-") and word != STDIO:
            skip = is_text(word)
            if not _is_text_value(word, is_text):
                found.extend(_attached(word))
            continue
        found.append(word)
    return [path for word in found for path in _file_references(word)]


def _attached(word: str) -> list[str]:
    """Take the value attached to an option word.

    Args:
        word: The option word.

    Returns:
        The value after `=` for a long option, or after the letter for a short one.
    """
    if word.startswith("--"):
        return [word.split("=", 1)[1]] if "=" in word else []
    value = word[SHORT_OPTION:].removeprefix("=")
    return [value] if value else []


def _file_references(word: str) -> list[str]:
    """Expand a word into itself and any file it names with gh's `@` syntax.

    Args:
        word: The word.

    Returns:
        The word, and the path after `@` or `=@` when it has one.
    """
    found = [word]
    if word.startswith(FILE_PREFIX):
        found.append(word[1:])
    if FILE_FIELD in word:
        found.append(word.split(FILE_FIELD, 1)[1])
    return [path for path in found if path and path != STDIO]


def _positionals(
    arguments: Sequence[str], is_text: Callable[[str], bool], valued: frozenset[str] = frozenset()
) -> list[str]:
    """List a subcommand's operands.

    Args:
        arguments: The words after the subcommand.
        is_text: Whether an option word takes free text next, which is skipped.
        valued: Other options whose next word is a value, not an operand.

    Returns:
        Every word that is neither an option nor an option's detached value.
    """
    found: list[str] = []
    options = True
    skip = False
    for word in arguments:
        if skip:
            skip = False
            continue
        if options and word == END_OF_OPTIONS:
            options = False
        elif options and word.startswith("-") and word != STDIO:
            skip = is_text(word) or word in valued
        else:
            found.append(word)
    return found


def _place_refusal(
    program: str, subcommand: str, cwd: Path, roots: PathRoots, *, writes: bool
) -> str | None:
    """Decide whether a program may run a subcommand in a directory.

    Args:
        program: The program.
        subcommand: Its subcommand, for the refusal.
        cwd: The directory it runs in.
        roots: Where the agent may read and write.
        writes: Whether the subcommand writes into that directory.

    Returns:
        Why it is refused, or None if the directory is inside the right roots and, for a
        write, outside any `.git` path.
    """
    allowed = roots.write if writes else roots.read
    if _contained(cwd, allowed) and not (writes and _names_dot_git(cwd, allowed)):
        return None
    action = "writes" if writes else "reads"
    where = "worktrees" if writes else "directories"
    return (
        f"Bash may not run '{program} {subcommand}' in {cwd}: it {action} there, outside "
        f"this agent's {where}"
    )


def _reads_refusal(program: str, cwd: Path, words: Sequence[str], roots: PathRoots) -> str | None:
    """Decide whether every path a call could read stays inside the read roots.

    Args:
        program: The program.
        cwd: The directory relative paths start from.
        words: The words it could read as paths.
        roots: Where the agent may read.

    Returns:
        Why the call is refused, or None if every path stays inside.
    """
    for word in words:
        if _homeward(word):
            return _home_refusal(program, word)
        for path in _expansions(cwd, word):
            if not _contained(path, roots.read):
                return (
                    f"Bash may not run {program!r} with {word!r}: it reaches {path}, "
                    "outside this agent's directories"
                )
            if _names_dot_git(path, roots.read):
                return f"Bash may not run {program!r} with {word!r}: it is inside a .git path"
    return None


def _writes_refusal(program: str, cwd: Path, words: Sequence[str], roots: PathRoots) -> str | None:
    """Decide whether every path a call writes stays inside the write roots.

    Args:
        program: The program.
        cwd: The directory relative paths start from.
        words: The paths it writes.
        roots: Where the agent may write.

    Returns:
        Why the call is refused, or None if every path stays inside.
    """
    for word in words:
        if _homeward(word):
            return _home_refusal(program, word)
        for path in _expansions(cwd, word):
            if not _contained(path, roots.write):
                return (
                    f"Bash may not run {program!r} with {word!r}: it writes to {path}, "
                    "outside this agent's worktrees"
                )
            if _names_dot_git(path, roots.write):
                return f"Bash may not run {program!r} with {word!r}: it is inside a .git path"
    return None


def _homeward(word: str) -> bool:
    """Tell whether the shell could expand a word's `~` to a home directory.

    Args:
        word: The word.

    Returns:
        True when it starts with `~`, or holds one after `=` or `:`.
    """
    return word.startswith(HOME) or f"={HOME}" in word or f":{HOME}" in word


def _home_refusal(program: str, word: str) -> str:
    """Word the refusal of a path the shell would expand from the home directory.

    Args:
        program: The program.
        word: The word.

    Returns:
        The refusal.
    """
    return f"Bash may not run {program!r} with {word!r}: a path with ~ is refused"


def _resolve(cwd: Path, word: str) -> Path:
    """Resolve a word as a path against a directory, through any symlinks.

    Args:
        cwd: The directory.
        word: The word.

    Returns:
        The resolved path.
    """
    return (cwd / word).resolve()


def _expansions(cwd: Path, word: str) -> Iterator[Path]:
    """Resolve a word, then every path the shell's globbing could turn it into.

    Args:
        cwd: The directory relative paths start from.
        word: The word.

    Yields:
        The resolved word, then each resolved match when it holds a glob character. A
        word that cannot be resolved yields the filesystem root, which no root holds.
    """
    try:
        yield _resolve(cwd, word)
        if not GLOB_MAGIC.intersection(word):
            return
        pattern = PurePath(word.replace("**", "*"))
        base = Path(pattern.anchor) if pattern.is_absolute() else cwd
        relative = pattern.relative_to(pattern.anchor) if pattern.is_absolute() else pattern
        for match in base.glob(str(relative)):
            yield match.resolve()
    except (OSError, ValueError, NotImplementedError):
        yield Path(os.sep)


def _contained(path: Path, roots: Sequence[Path]) -> bool:
    """Tell whether a resolved path lies inside any of some directories.

    Args:
        path: The resolved path.
        roots: The directories.

    Returns:
        True if it is one of them or below one.
    """
    return any(path.is_relative_to(root.resolve()) for root in roots)


def _names_dot_git(path: Path, roots: Sequence[Path]) -> bool:
    """Tell whether a resolved path passes through a `.git` component below its root.

    Args:
        path: The resolved path.
        roots: The directories that may hold it.

    Returns:
        True if, below every root holding it, some component is `.git` in any case.
    """
    holding = [root.resolve() for root in roots if path.is_relative_to(root.resolve())]
    return any(
        any(part.casefold() == DOT_GIT for part in path.relative_to(root).parts)
        for root in holding
    )
