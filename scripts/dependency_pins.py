"""Enforce the hash-pin dependency standard on a repository.

Static checks over every tracked file, each one silent when its ecosystem is absent:

* `python-lock`: every Python project is covered by a committed `uv.lock`, and
  every registry package in it carries a hash.
* `python-install`: `uv sync` passes `--locked` or `--frozen`, `uv lock` never
  upgrades in an install path, and `pip install` installs only from hashed
  requirements.
* `node-lock`: every `package.json` with dependencies is covered by a committed
  lockfile, and every registry entry in `package-lock.json` or `pnpm-lock.yaml`
  has an integrity hash.
* `node-install`: installs are `npm ci` or `pnpm install --frozen-lockfile`;
  `npm install`, `npm update`, `pnpm add` and `pnpm update` never run in an
  install path.
* `npx`: `npx`, `npm exec` and `pnpm dlx` run a pinned version or a locally
  installed bin.
* `image-digest`: every `FROM`, Terraform `image` and `image_uri`, workflow
  container, service and image input default, and compose `image:` pins an
  `@sha256:` digest.
* `terraform-lock`: every Terraform root and tested module commits
  `.terraform.lock.hcl` with an `h1:` hash for linux_amd64, linux_arm64 and
  darwin_arm64.
* `terraform-module`: git module sources use a tag or commit SHA `ref`, and
  registry modules an exact `version`.
* `go-sum` and `go-readonly`: every `go.mod` with requirements has a `go.sum`,
  and CI sets `GOFLAGS=-mod=readonly`.
* `tooling`: no `curl | sh`, no `go install` or `go get` of a moving ref, and no
  unpinned `uvx`, `pipx` or global `npm install`.

Exceptions come from a checked-in TOML allowlist. Each `[[allow]]` entry names a rule,
a path glob, a ticket and an expiry date, and fails the check once it has expired.

Findings print as `path:line: rule: message`, and as GitHub error annotations when the
script runs inside GitHub Actions. The exit status is 1 when anything was found.
"""

from __future__ import annotations

import argparse
import datetime
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal, TypeIs, get_args

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

Rule = Literal[
    "python-lock",
    "python-install",
    "node-lock",
    "node-install",
    "npx",
    "image-digest",
    "terraform-lock",
    "terraform-module",
    "go-sum",
    "go-readonly",
    "tooling",
    "allowlist",
]
RULES: frozenset[str] = frozenset(get_args(Rule))
ALLOWABLE_RULES: frozenset[str] = RULES - {"allowlist"}

DEFAULT_ALLOWLIST = ".github/dependency-pins.toml"
SHORT_FLAG_LENGTH = 2
FROM_AS_WORDS = 3
SUMMARY_ROW_LIMIT = 200
LOCK_PLATFORMS = ("linux_amd64", "linux_arm64", "darwin_arm64")
LOCK_COMMAND = "terraform providers lock " + " ".join(
    f"-platform={platform}" for platform in LOCK_PLATFORMS
)
WORKFLOWS_DIRECTORY = PurePosixPath(".github/workflows")
ACTION_FILE_NAMES = frozenset({"action.yml", "action.yaml"})
YAML_SUFFIXES = frozenset({".yml", ".yaml"})
SHELL_SUFFIXES = frozenset({".sh", ".bash"})
NODE_LOCKFILES = (
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "yarn.lock",
)
NODE_DEPENDENCY_KEYS = (
    "dependencies",
    "devDependencies",
    "optionalDependencies",
    "peerDependencies",
)

IMAGE_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}")
FULL_SHA = re.compile(r"[0-9a-f]{40}")
VERSION_TAG = re.compile(r"v?\d+(?:\.\d+)*(?:[-+][0-9A-Za-z.-]+)?")
EXACT_VERSION = re.compile(r"=?\s*v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?")
EXACT_NPM_VERSION = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?")
TICKET = re.compile(r"[A-Z][A-Z0-9]*-\d+")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
PYTHON_EXECUTABLE = re.compile(r"python[\d.]*")
PIP_EXECUTABLE = re.compile(r"pip[\d.]*")
COMMAND_KEY = re.compile(r"(?:^|[-_])(?:command|commands|cmd)$")
IMAGE_KEY = re.compile(r"(?:^|[-_])image$")
COMPOSE_NAME = re.compile(r"(?:docker-)?compose(?:\.[\w-]+)?\.ya?ml")
HEREDOC = re.compile(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?")
UV_FROZEN_ENV = re.compile(r"UV_(?:FROZEN|LOCKED)\s*[:=]\s*[\"']?(?:1|true|yes)\b", re.IGNORECASE)
GOFLAGS_READONLY = re.compile(r"GOFLAGS\b[^\n]*-mod=readonly")
FETCHER = r"\b(?:curl|wget)\b"
INTERPRETER = r"(?:ba|z|da|k)?sh|python[\d.]*|node|perl|ruby"
PIPE_TO_SHELL = re.compile(
    FETCHER
    + r"[^|;&]*\|\s*(?:sudo\s+(?:-\S+\s+)*)?(?:/usr/bin/env\s+)?(?:"
    + INTERPRETER
    + r")\b(?!\s+-[ceE]\b)(?!\s+[^-\s|;&)])"
)
SUBSHELL_FETCH = re.compile(r"\b(?:" + INTERPRETER + r")\b[^\n]*?(?:<\(|\$\()\s*" + FETCHER)
MOVING_GO_REFS = frozenset({"latest", "master", "main", "HEAD", "upgrade", "patch"})
COMMAND_PREFIXES = frozenset(
    {
        "sudo",
        "env",
        "time",
        "exec",
        "command",
        "nohup",
        "then",
        "do",
        "else",
        "elif",
        "if",
        "while",
        "until",
        "!",
        "{",
    }
)
SEPARATORS = frozenset({"&&", "||", ";", "|", "&", "|&", ";;", "(", ")", "}"})
NPM_INSTALL = frozenset(
    {
        "install",
        "i",
        "in",
        "ins",
        "inst",
        "insta",
        "instal",
        "isnt",
        "isnta",
        "isntal",
        "isntall",
        "add",
    }
)
NPM_UPDATE = frozenset({"update", "up", "upgrade", "udpate"})
PIP_VALUE_OPTIONS = frozenset(
    {
        "-c",
        "--constraint",
        "-i",
        "--index-url",
        "--extra-index-url",
        "-f",
        "--find-links",
        "-t",
        "--target",
        "--prefix",
        "--root",
        "--python-version",
        "--platform",
        "--implementation",
        "--abi",
        "--only-binary",
        "--no-binary",
        "--progress-bar",
        "--trusted-host",
        "--cache-dir",
        "--src",
        "--upgrade-strategy",
        "--python",
        "-p",
        "--index-strategy",
        "--keyring-provider",
        "--config-file",
        "--report",
        "--log",
    }
)


@dataclass(frozen=True)
class Finding:
    """One violation of the standard, located in a file.

    Attributes:
        path: The file, relative to the repository root.
        line: The 1-based line the violation sits on.
        rule: The rule it breaks, which an allowlist entry names to excuse it.
        message: What is wrong and how to fix it.

    """

    path: str
    line: int
    rule: Rule
    message: str

    def render(self) -> str:
        """Format the finding as a plain `path:line: rule: message` line.

        Returns:
            The finding as one line of text.

        """
        return f"{self.path}:{self.line}: {self.rule}: {self.message}"

    def annotation(self) -> str:
        """Format the finding as a GitHub Actions error annotation.

        Returns:
            The workflow command that annotates the line in the pull request.

        """
        return (
            f"::error file={self.path},line={self.line},"
            f"title=dependency-pins {self.rule}::{self.message}"
        )


@dataclass(frozen=True)
class AllowEntry:
    """One exception from the allowlist.

    Attributes:
        rule: The rule the entry excuses.
        path: A glob matched against the finding's repository-relative path.
        contains: Text the finding's message must contain, or None to match any.
        ticket: The ticket that tracks removing the exception.
        expires: The last day the entry is honoured.
        line: The 1-based line of the entry in the allowlist file.

    """

    rule: str
    path: str
    contains: str | None
    ticket: str
    expires: datetime.date
    line: int

    def matches(self, finding: Finding) -> bool:
        """Tell whether the entry excuses a finding.

        Args:
            finding: A finding from the checks.

        Returns:
            True when the rule, the path glob and the optional text all match.

        """
        return (
            finding.rule == self.rule
            and fnmatch.fnmatchcase(finding.path, self.path)
            and (self.contains is None or self.contains in finding.message)
        )


@dataclass(frozen=True)
class Allowlist:
    """The parsed allowlist file.

    Attributes:
        entries: The valid entries that have not expired.
        findings: Problems with the file itself: invalid or expired entries.

    """

    entries: tuple[AllowEntry, ...]
    findings: tuple[Finding, ...]


@dataclass(frozen=True)
class Repository:
    """A git repository and the files it tracks.

    Attributes:
        root: The repository root on disk.
        files: Every tracked file, relative to the root.

    """

    root: Path
    files: tuple[PurePosixPath, ...]

    @cached_property
    def tracked(self) -> frozenset[PurePosixPath]:
        """Return the tracked files as a set.

        Returns:
            The repository-relative paths.

        """
        return frozenset(self.files)

    def read(self, path: PurePosixPath) -> str:
        """Read a tracked file as text.

        Args:
            path: The file, relative to the root.

        Returns:
            The contents, with undecodable bytes replaced.

        """
        return (self.root / path).read_text(encoding="utf-8", errors="replace")

    def named(self, *names: str) -> list[PurePosixPath]:
        """List the tracked files with one of the given base names.

        Args:
            *names: Exact file names to match.

        Returns:
            The matching paths, in tracked order.

        """
        wanted = frozenset(names)
        return [path for path in self.files if path.name in wanted]

    def covering(self, directory: PurePosixPath, names: Sequence[str]) -> bool:
        """Tell whether a directory or one of its ancestors holds one of the files.

        Args:
            directory: Where to start, relative to the root.
            names: File names that count.

        Returns:
            True when any ancestor directory, the root included, tracks one of them.

        """
        for candidate in (directory, *directory.parents):
            for name in names:
                if candidate / name in self.tracked:
                    return True
        return False

    @cached_property
    def local_node_names(self) -> frozenset[str]:
        """Collect the package and bin names installed from the repository's lockfiles.

        Returns:
            Every dependency named in a tracked `package.json`, and every bin a tracked
            `package-lock.json` records, which `npx` resolves without downloading.

        """
        names: set[str] = set()
        for path in self.named("package.json"):
            manifest = load_json(self, path)
            if not is_table(manifest):
                continue
            for key in NODE_DEPENDENCY_KEYS:
                section = manifest.get(key)
                if is_table(section):
                    names.update(str(name) for name in section)
            bins = manifest.get("bin")
            if is_table(bins):
                names.update(str(name) for name in bins)
        for path in self.named("package-lock.json", "npm-shrinkwrap.json"):
            lock = load_json(self, path)
            packages = lock.get("packages") if is_table(lock) else None
            if not is_table(packages):
                continue
            for entry in packages.values():
                bins = entry.get("bin") if is_table(entry) else None
                if is_table(bins):
                    names.update(str(name) for name in bins)
        return frozenset(names)


@dataclass(frozen=True)
class Source:
    """A file that holds shell commands, with what the command checks need from it.

    Attributes:
        path: The file, relative to the repository root.
        text: The whole file, searched for environment settings and generated files.

    """

    path: PurePosixPath

    text: str

    @cached_property
    def uv_frozen(self) -> bool:
        """Tell whether the file sets `UV_FROZEN` or `UV_LOCKED` for its commands.

        Returns:
            True when either variable is set to a true value anywhere in the file.

        """
        return UV_FROZEN_ENV.search(self.text) is not None


def is_table(value: object) -> TypeIs[dict[str, object]]:
    """Tell whether a parsed JSON or TOML value is an object or table.

    Args:
        value: The parsed value.

    Returns:
        True when it is a dict, whose keys JSON and TOML always make strings.

    """
    return isinstance(value, dict)


def is_array(value: object) -> TypeIs[list[object]]:
    """Tell whether a parsed JSON or TOML value is an array.

    Args:
        value: The parsed value.

    Returns:
        True when it is a list.

    """
    return isinstance(value, list)


def load_json(repository: Repository, path: PurePosixPath) -> object:
    """Parse a tracked JSON file, tolerating a broken one.

    Args:
        repository: The repository.
        path: The file, relative to the root.

    Returns:
        The parsed document, or None when it is not valid JSON.

    """
    try:
        return json.loads(repository.read(path))
    except ValueError:
        return None


def mapping_get(node: Node | None, key: str) -> Node | None:
    """Look up a key in a YAML mapping node.

    Args:
        node: The node to search; anything but a mapping yields nothing.
        key: The scalar key to find.

    Returns:
        The value node, or None when the node is not a mapping or lacks the key.

    """
    if not isinstance(node, MappingNode):
        return None
    for key_node, value_node in node.value:
        if isinstance(key_node, ScalarNode) and key_node.value == key:
            return value_node
    return None


def mapping_items(node: Node | None) -> Iterator[tuple[ScalarNode, Node]]:
    """Iterate a YAML mapping node's entries that have scalar keys.

    Args:
        node: The node to iterate; anything but a mapping yields nothing.

    Yields:
        Each scalar key node with its value node.

    """
    if not isinstance(node, MappingNode):
        return
    for key_node, value_node in node.value:
        if isinstance(key_node, ScalarNode):
            yield key_node, value_node


def sequence_items(node: Node | None) -> Iterator[Node]:
    """Iterate a YAML sequence node's items.

    Args:
        node: The node to iterate; anything but a sequence yields nothing.

    Yields:
        Each item node.

    """
    if isinstance(node, SequenceNode):
        yield from node.value


def scalar_start(node: ScalarNode) -> int:
    """Return the 1-based line a scalar's text starts on.

    Args:
        node: A composed scalar node.

    Returns:
        The line after the indicator for a block scalar, else the node's own line.

    """
    if node.style in ("|", ">"):
        return node.start_mark.line + 2
    return node.start_mark.line + 1


def logical_lines(script: str, start: int) -> Iterator[tuple[int, str]]:
    """Split a shell script into logical lines, skipping comments and heredoc bodies.

    Args:
        script: The script text.
        start: The 1-based line the script's first line sits on.

    Yields:
        The line each logical line starts on, with its text, continuations joined.

    """
    lines = script.split("\n")
    index = 0
    while index < len(lines):
        first = index
        text = lines[index]
        while text.endswith("\\") and index + 1 < len(lines):
            index += 1
            text = text[:-1] + " " + lines[index].strip()
        index += 1
        stripped = text.strip()
        if not stripped or stripped.startswith("#"):
            continue
        yield start + first, stripped
        heredoc = HEREDOC.search(stripped)
        if heredoc is not None:
            marker = heredoc.group(1)
            while index < len(lines) and lines[index].strip() != marker:
                index += 1
            index += 1


def simple_commands(text: str) -> list[tuple[str, ...]]:
    """Split one logical shell line into simple commands, normalised for matching.

    Args:
        text: A logical line of shell.

    Returns:
        Each simple command's words, with leading assignments, wrappers such as `sudo`
        and `python -m` removed, and the program reduced to its base name.

    """
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = text.split()
    commands: list[tuple[str, ...]] = []
    current: list[str] = []
    for token in tokens:
        if token in SEPARATORS:
            if current:
                commands.append(normalise(current))
            current = []
        else:
            current.append(token)
    if current:
        commands.append(normalise(current))
    return [command for command in commands if command]


def normalise(words: list[str]) -> tuple[str, ...]:
    """Strip what runs a command from the command itself.

    Args:
        words: One simple command's words.

    Returns:
        The words from the real program onwards, its name reduced to the base name.

    """
    index = 0
    while index < len(words):
        word = words[index]
        if (
            word in COMMAND_PREFIXES
            or ASSIGNMENT.fullmatch(word)
            or (index > 0 and words[index - 1] in ("sudo", "env") and word.startswith("-"))
        ):
            index += 1
        else:
            break
    rest = words[index:]
    if (
        len(rest) > SHORT_FLAG_LENGTH
        and PYTHON_EXECUTABLE.fullmatch(PurePosixPath(rest[0]).name)
        and rest[1] == "-m"
    ):
        rest = rest[2:]
    if not rest:
        return ()
    return (PurePosixPath(rest[0]).name, *rest[1:])


def flag_value(words: Sequence[str], *names: str) -> list[str]:
    """Collect the values passed to an option, in `--name value` or `--name=value` form.

    Args:
        words: The command's arguments.
        *names: The option's spellings.

    Returns:
        Every value given to any spelling.

    """
    values: list[str] = []
    for index, word in enumerate(words):
        for name in names:
            if word == name and index + 1 < len(words):
                values.append(words[index + 1])
            elif word.startswith(name + "="):
                values.append(word.split("=", 1)[1])
            elif (
                len(name) == SHORT_FLAG_LENGTH
                and word.startswith(name)
                and len(word) > SHORT_FLAG_LENGTH
                and word[2] != "-"
            ):
                values.append(word[2:])
    return values


def is_local_target(target: str) -> bool:
    """Tell whether a pip install target is a path in the repository.

    Args:
        target: One positional argument to `pip install`.

    Returns:
        True for paths, built archives and shell variables, which pip does not resolve
        from an index.

    """
    if "://" in target or target.startswith("git+"):
        return False
    return (
        target.startswith((".", "/", "~", "$"))
        or target.endswith((".whl", ".tar.gz", ".zip"))
        or "/" in target
    )


def requirement_has_hashes(repository: Repository, source: Source, requirement: str) -> bool:
    """Tell whether a requirements file pip is pointed at carries hashes.

    Args:
        repository: The repository.
        source: The file the install command sits in.
        requirement: The path given to `-r`.

    Returns:
        True when the file is tracked and contains `--hash=`, or is generated in the
        same file by `uv export` without `--no-hashes` or by a compile with
        `--generate-hashes`.

    """
    candidates = [
        PurePosixPath(requirement),
        source.path.parent / requirement,
    ]
    for candidate in candidates:
        normalised = PurePosixPath(os.path.normpath(candidate.as_posix()))
        if normalised in repository.tracked:
            return "--hash=" in repository.read(normalised)
    name = PurePosixPath(requirement).name
    for line in source.text.splitlines():
        if name not in line:
            continue
        if "uv export" in line and "--no-hashes" not in line:
            return True
        if ("pip compile" in line or "pip-compile" in line) and "--generate-hashes" in line:
            return True
    return False


def pip_findings(
    repository: Repository, source: Source, line: int, label: str, words: Sequence[str]
) -> Iterator[Finding]:
    """Check a `pip install` or `uv pip install` for hash-pinned inputs.

    Args:
        repository: The repository.
        source: The file the command sits in.
        line: The line it sits on.
        label: How to name the command in the message.
        words: The arguments after the install subcommand.

    Yields:
        A finding when packages are named on the command line, when a requirements file
        is not hashed, or when a local project is installed with its dependencies.

    """
    path = str(source.path)
    if "--require-hashes" in words:
        return
    requirements = flag_value(words, "-r", "--requirement")
    positional: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        if word in ("-r", "--requirement") or word in PIP_VALUE_OPTIONS:
            index += 2
            continue
        if word in ("-e", "--editable"):
            if index + 1 < len(words):
                positional.append(words[index + 1])
            index += 2
            continue
        if not word.startswith("-"):
            positional.append(word)
        index += 1
    remote = [target for target in positional if not is_local_target(target)]
    if remote:
        yield Finding(
            path,
            line,
            "python-install",
            f"`{label}` installs {', '.join(f'`{target}`' for target in remote)} "
            "without a hash; "
            "install from a hashed requirements file with `--require-hashes`",
        )
    for requirement in requirements:
        if not requirement_has_hashes(repository, source, requirement):
            yield Finding(
                path,
                line,
                "python-install",
                f"`{label} -r {requirement}`: the requirements file is not hashed or "
                "could "
                "not be found; generate it with hashes and pass `--require-hashes`",
            )
    if positional and not remote and "--no-deps" not in words:
        yield Finding(
            path,
            line,
            "python-install",
            f"`{label}` of a local project resolves its dependencies unpinned; "
            "install them "
            "from a hashed requirements file and pass `--no-deps`",
        )


def first_positional(words: Sequence[str], value_options: frozenset[str]) -> str | None:
    """Find a command's first positional argument.

    Args:
        words: The arguments.
        value_options: Options that consume the next word.

    Returns:
        The first argument that is neither an option nor an option's value.

    """
    index = 0
    while index < len(words):
        word = words[index]
        if word == "--":
            return words[index + 1] if index + 1 < len(words) else None
        if word in value_options:
            index += 2
            continue
        if not word.startswith("-"):
            return word
        index += 1
    return None


def python_tool_pinned(spec: str) -> bool:
    """Tell whether a uvx or pipx package spec names an exact version.

    Args:
        spec: A package spec such as `ruff==0.8.0` or `zizmor@1.33.1`.

    Returns:
        True for `==` pins and `@version`, false for bare names and `@latest`.

    """
    if "==" in spec:
        return True
    _, separator, version = spec.partition("@")
    return bool(separator) and EXACT_NPM_VERSION.fullmatch(version) is not None


def split_npm_spec(spec: str) -> tuple[str, str | None]:
    """Split an npm package spec into its name and version.

    Args:
        spec: A spec such as `vite`, `vite@6.0.1` or `@scope/name@1.2.3`.

    Returns:
        The package name and the version, or None when no version was given.

    """
    scoped = spec.startswith("@")
    body = spec[1:] if scoped else spec
    name, separator, version = body.partition("@")
    name = "@" + name if scoped else name
    return name, (version if separator else None)


def npx_findings(  # noqa: PLR0913
    repository: Repository,
    path: str,
    line: int,
    label: str,
    words: Sequence[str],
    *,
    allow_local: bool,
) -> Iterator[Finding]:
    """Check an `npx`, `npm exec` or `pnpm dlx` run for a pinned package.

    Args:
        repository: The repository.
        path: The file the command sits in.
        line: The line it sits on.
        label: How to name the command in the message.
        words: The arguments after the command.
        allow_local: Whether a bare name that the repository installs is acceptable.

    Yields:
        A finding for each package that is neither pinned nor installed locally.

    """
    packages = flag_value(words, "-p", "--package")
    no_install = "--no" in words or "--no-install" in words
    if not packages:
        target = first_positional(words, frozenset({"-p", "--package", "-c", "--call"}))
        if target is None:
            return
        packages = [target]
    for spec in packages:
        name, version = split_npm_spec(spec)
        if version is not None and EXACT_NPM_VERSION.fullmatch(version):
            continue
        if version is None and allow_local and (no_install or name in repository.local_node_names):
            continue
        yield Finding(
            path,
            line,
            "npx",
            f"`{label} {spec}` can download an unpinned package; pin it as "
            f"`{name}@<exact version>` or add it to devDependencies",
        )


def command_findings(  # noqa: PLR0912
    repository: Repository, source: Source, line: int, words: tuple[str, ...]
) -> Iterator[Finding]:
    """Check one simple command against the install rules.

    Args:
        repository: The repository.
        source: The file the command sits in.
        line: The line it sits on.
        words: The normalised command.

    Yields:
        Every finding the command earns.

    """
    path = str(source.path)
    program = words[0]
    arguments = words[1:]
    subcommand = arguments[0] if arguments else ""
    rest = arguments[1:]
    if program == "uv":
        if subcommand == "sync" and not (
            "--locked" in rest or "--frozen" in rest or source.uv_frozen
        ):
            yield Finding(
                path,
                line,
                "python-install",
                "`uv sync` must pass `--locked` (or `--frozen`) so the install cannot re-lock",
            )
        if subcommand == "lock" and any(
            word in ("-U", "--upgrade", "-P", "--upgrade-package")
            or word.startswith(("--upgrade-package=", "--upgrade="))
            or (word.startswith("-P") and len(word) > SHORT_FLAG_LENGTH)
            for word in rest
        ):
            yield Finding(
                path,
                line,
                "python-install",
                "`uv lock --upgrade` re-resolves in an install path; bump "
                "dependencies, "
                "in a pull request",
            )
        if subcommand == "add":
            yield Finding(
                path,
                line,
                "python-install",
                "`uv add` edits the lock in an install path; add dependencies in a pull request",
            )
        if subcommand == "pip" and rest and rest[0] in ("install", "sync"):
            yield from pip_findings(repository, source, line, f"uv pip {rest[0]}", rest[1:])
        if subcommand == "tool" and rest and rest[0] in ("run", "install"):
            yield from tool_findings(path, line, f"uv tool {rest[0]}", rest[1:])
    elif program == "uvx":
        yield from tool_findings(path, line, "uvx", arguments)
    elif program == "pipx" and subcommand in ("install", "run"):
        yield from tool_findings(path, line, f"pipx {subcommand}", rest)
    elif PIP_EXECUTABLE.fullmatch(program) and subcommand == "install":
        yield from pip_findings(repository, source, line, "pip install", rest)
    elif program == "npm":
        if subcommand in NPM_INSTALL:
            if "-g" in rest or "--global" in rest:
                yield Finding(
                    path,
                    line,
                    "tooling",
                    "a global `npm install` is not hash-pinned; add the tool to "
                    "devDependencies and run it from the lockfile",
                )
            else:
                yield Finding(
                    path,
                    line,
                    "node-install",
                    f"`npm {subcommand}` resolves ranges at install time; use `npm ci`",
                )
        elif subcommand in NPM_UPDATE:
            yield Finding(
                path,
                line,
                "node-install",
                f"`npm {subcommand}` floats past the lockfile; bump dependencies, "
                "in a pull request",
            )
        elif subcommand in ("exec", "x"):
            yield from npx_findings(repository, path, line, "npm exec", rest, allow_local=True)
    elif program == "pnpm":
        if subcommand in ("install", "i") and "--frozen-lockfile" not in rest:
            yield Finding(
                path,
                line,
                "node-install",
                "`pnpm install` must pass `--frozen-lockfile`",
            )
        elif subcommand in ("add", *NPM_UPDATE):
            yield Finding(
                path,
                line,
                "node-install",
                f"`pnpm {subcommand}` changes the lockfile in an install path; do it "
                "in a pull request",
            )
        elif subcommand == "dlx":
            yield from npx_findings(repository, path, line, "pnpm dlx", rest, allow_local=False)
    elif program == "npx":
        yield from npx_findings(repository, path, line, "npx", arguments, allow_local=True)
    elif program == "go" and subcommand in ("install", "get"):
        for word in rest:
            if word.startswith("-") or "@" not in word:
                continue
            version = word.rsplit("@", 1)[1]
            if version in MOVING_GO_REFS or not version:
                yield Finding(
                    path,
                    line,
                    "tooling",
                    f"`go {subcommand} {word}` follows a moving ref; pin an exact version",
                )


def tool_findings(path: str, line: int, label: str, words: Sequence[str]) -> Iterator[Finding]:
    """Check a uvx, `uv tool` or pipx run for an exact version.

    Args:
        path: The file the command sits in.
        line: The line it sits on.
        label: How to name the command in the message.
        words: The arguments after the command.

    Yields:
        A finding when the tool's package is not pinned to an exact version.

    """
    sources = flag_value(words, "--from", "--spec")
    spec = (
        sources[0]
        if sources
        else first_positional(
            words,
            frozenset({"--from", "--with", "--python", "-p", "--spec", "--index-url"}),
        )
    )
    if spec is None or python_tool_pinned(spec):
        return
    yield Finding(
        path,
        line,
        "tooling",
        f"`{label} {spec}` runs whatever version the index serves; pin it, as `{spec}@<version>`",
    )


def script_findings(
    repository: Repository, source: Source, script: str, start: int
) -> Iterator[Finding]:
    """Check a shell script for unpinned installs and piped installers.

    Args:
        repository: The repository.
        source: The file the script sits in.
        script: The script text.
        start: The 1-based line its first line sits on.

    Yields:
        Every finding in the script.

    """
    for line, text in logical_lines(script, start):
        if PIPE_TO_SHELL.search(text) or SUBSHELL_FETCH.search(text):
            yield Finding(
                str(source.path),
                line,
                "tooling",
                "a downloaded script is piped into an interpreter; download a pinned "
                "release and verify it with `sha256sum --check` first",
            )
        for words in simple_commands(text):
            yield from command_findings(repository, source, line, words)


def image_problem(reference: str) -> str | None:
    """Decide whether a container image reference is pinned by digest.

    Args:
        reference: The image reference.

    Returns:
        Why the reference is rejected, or None when it carries a digest.

    """
    if IMAGE_DIGEST.search(reference):
        return None
    return f"image `{reference}` must be pinned by digest (`name:tag@sha256:<64 hex>`)"


def yaml_image_findings(path: str, node: Node | None) -> Iterator[Finding]:
    """Check a YAML scalar that names an image.

    Args:
        path: The file, for the findings.
        node: The node holding the reference; anything but a scalar is ignored.

    Yields:
        A finding when a literal reference has no digest. References built from
        expressions are supplied by the caller and are checked there.

    """
    if not isinstance(node, ScalarNode) or not node.value or "${{" in node.value:
        return
    problem = image_problem(node.value)
    if problem is not None:
        yield Finding(path, node.start_mark.line + 1, "image-digest", problem)


def scalar_script(repository: Repository, source: Source, node: Node | None) -> Iterator[Finding]:
    """Check a YAML scalar that holds shell.

    Args:
        repository: The repository.
        source: The file the scalar sits in.
        node: The scalar; anything else is ignored.

    Yields:
        Every finding in the script.

    """
    if isinstance(node, ScalarNode) and node.value:
        yield from script_findings(repository, source, node.value, scalar_start(node))


def with_commands(repository: Repository, source: Source, node: Node | None) -> Iterator[Finding]:
    """Check the command-like inputs passed in a `with:` block.

    Args:
        repository: The repository.
        source: The file the block sits in.
        node: The `with:` mapping.

    Yields:
        Every finding in an input whose name ends in `command`, `commands` or `cmd`.

    """
    for key, value in mapping_items(node):
        if COMMAND_KEY.search(key.value):
            yield from scalar_script(repository, source, value)


def input_image_defaults(path: str, inputs: Node | None) -> Iterator[Finding]:
    """Check the defaults of image inputs, which every caller that omits them pulls.

    Args:
        path: The file, for the findings.
        inputs: The `inputs` mapping of a reusable workflow or action.

    Yields:
        A finding for each literal image default without a digest.

    """
    for key, value in mapping_items(inputs):
        declared = mapping_get(value, "type")
        kind = declared.value if isinstance(declared, ScalarNode) else "string"
        if IMAGE_KEY.search(key.value) and kind == "string":
            yield from yaml_image_findings(path, mapping_get(value, "default"))


def steps_findings(repository: Repository, source: Source, steps: Node | None) -> Iterator[Finding]:
    """Check a list of workflow or composite action steps.

    Args:
        repository: The repository.
        source: The file the steps sit in.
        steps: The `steps` sequence.

    Yields:
        Every finding in a step's `run:` and command-like `with:` inputs.

    """
    for step in sequence_items(steps):
        yield from scalar_script(repository, source, mapping_get(step, "run"))
        yield from with_commands(repository, source, mapping_get(step, "with"))


def workflow_findings(repository: Repository, source: Source, document: Node) -> Iterator[Finding]:
    """Check a workflow's scripts, command inputs and images.

    Args:
        repository: The repository.
        source: The workflow.
        document: Its root node.

    Yields:
        Every finding in the workflow.

    """
    path = str(source.path)
    on = mapping_get(document, "on")
    yield from input_image_defaults(path, mapping_get(mapping_get(on, "workflow_call"), "inputs"))
    for _, job in mapping_items(mapping_get(document, "jobs")):
        container = mapping_get(job, "container")
        yield from yaml_image_findings(
            path,
            container if isinstance(container, ScalarNode) else mapping_get(container, "image"),
        )
        for _, service in mapping_items(mapping_get(job, "services")):
            yield from yaml_image_findings(
                path,
                service if isinstance(service, ScalarNode) else mapping_get(service, "image"),
            )
        yield from with_commands(repository, source, mapping_get(job, "with"))
        yield from steps_findings(repository, source, mapping_get(job, "steps"))


def action_findings(repository: Repository, source: Source, document: Node) -> Iterator[Finding]:
    """Check a composite action's scripts and image defaults.

    Args:
        repository: The repository.
        source: The action metadata file.
        document: Its root node.

    Yields:
        Every finding in the action.

    """
    yield from input_image_defaults(str(source.path), mapping_get(document, "inputs"))
    yield from steps_findings(
        repository, source, mapping_get(mapping_get(document, "runs"), "steps")
    )


def compose_findings(source: Source, document: Node) -> Iterator[Finding]:
    """Check a compose file's service images.

    Args:
        source: The compose file.
        document: Its root node.

    Yields:
        A finding for each service image without a digest.

    """
    for _, service in mapping_items(mapping_get(document, "services")):
        yield from yaml_image_findings(str(source.path), mapping_get(service, "image"))


def yaml_document(source: Source) -> Node | None:
    """Compose a YAML file, tolerating one that does not parse.

    Args:
        source: The file.

    Returns:
        The root node, or None when the file is empty or invalid. The workflow-lint
        gate reports invalid YAML.

    """
    try:
        return yaml.compose(source.text, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return None


def dockerfile_instructions(text: str) -> Iterator[tuple[int, str, str]]:
    """Split a Dockerfile into instructions.

    Args:
        text: The Dockerfile.

    Yields:
        Each instruction's 1-based line, upper-cased keyword and raw arguments, with
        continuation lines and heredoc bodies kept so a `RUN` maps back to its lines.

    """
    lines = text.split("\n")
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        first = index
        body = [lines[index]]
        while body[-1].rstrip().endswith("\\") and index + 1 < len(lines):
            index += 1
            body.append(lines[index])
        heredoc = HEREDOC.search(body[-1])
        if heredoc is not None:
            marker = heredoc.group(1)
            while index + 1 < len(lines):
                index += 1
                body.append(lines[index])
                if lines[index].strip() == marker:
                    break
        index += 1
        keyword, _, arguments = "\n".join(body).strip().partition(" ")
        yield first + 1, keyword.upper(), arguments


def substitute(reference: str, arguments: dict[str, str]) -> str:
    """Expand `$NAME`, `${NAME}` and `${NAME:-default}` from Dockerfile ARG defaults.

    Args:
        reference: The text to expand.
        arguments: The ARG defaults declared so far.

    Returns:
        The text with every known variable expanded; unknown ones are left in place.

    """

    def replace(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(3)
        fallback = match.group(2)
        if name in arguments:
            return arguments[name]
        if fallback is not None:
            return fallback
        return match.group(0)

    return re.sub(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*)",
        replace,
        reference,
    )


def base_image_problem(
    written: str, arguments: dict[str, str], stages: Sequence[str]
) -> str | None:
    """Decide whether a `FROM` reference is pinned.

    Args:
        written: The reference as written in the Dockerfile.
        arguments: The ARG defaults declared so far.
        stages: The lower-cased names of the earlier build stages.

    Returns:
        Why the reference is rejected, or None for `scratch`, an earlier stage, or an
        image pinned by digest once ARG defaults are expanded.

    """
    reference = substitute(written, arguments)
    lowered = reference.lower()
    if lowered == "scratch" or lowered in stages:
        return None
    if "$" in reference:
        pattern = re.sub(r"\\\$\\\{[^}]*\\\}|\\\$[A-Za-z_][A-Za-z0-9_]*", ".*", re.escape(lowered))
        if any(re.fullmatch(pattern, stage) for stage in stages):
            return None
        return (
            f"base image `{written}` is not resolvable from ARG defaults; give the "
            "ARG a "
            "digest-pinned default"
        )
    return image_problem(reference)


def dockerfile_findings(repository: Repository, source: Source) -> Iterator[Finding]:
    """Check a Dockerfile's base images and `RUN` instructions.

    Args:
        repository: The repository.
        source: The Dockerfile.

    Yields:
        A finding for each base image without a digest that is not an earlier stage,
        and every finding in its `RUN` scripts.

    """
    path = str(source.path)
    arguments: dict[str, str] = {}
    stages: list[str] = []
    for line, keyword, raw in dockerfile_instructions(source.text):
        text = re.sub(r"\\\s*\n", " ", raw)
        if keyword == "ARG":
            for declaration in shlex.split(text, comments=False, posix=True) if text else []:
                name, separator, value = declaration.partition("=")
                if separator:
                    arguments[name] = value
        elif keyword == "FROM":
            words = [word for word in text.split() if not word.startswith("--")]
            if not words:
                continue
            problem = base_image_problem(words[0], arguments, stages)
            if problem is not None:
                yield Finding(path, line, "image-digest", problem)
            if len(words) >= FROM_AS_WORDS and words[1].upper() == "AS":
                stages.append(words[2].lower())
        elif keyword == "RUN":
            script = raw
            stripped = raw.strip()
            if stripped.startswith("["):
                try:
                    parsed = json.loads(re.sub(r"\\\s*\n", " ", stripped))
                except ValueError:
                    parsed = None
                if is_array(parsed):
                    script = " ".join(shlex.quote(str(word)) for word in parsed)
            script = re.sub(r"^(?:--\S+\s+)+", "", script)
            yield from script_findings(repository, source, script, line)


def hcl_strip_comment(line: str) -> str:
    """Remove a trailing `#` or `//` comment from a line of HCL.

    Args:
        line: One line of HCL.

    Returns:
        The line without the comment, quoted text left intact.

    """
    quoted = False
    index = 0
    while index < len(line):
        character = line[index]
        if character == "\\" and quoted:
            index += 2
            continue
        if character == '"':
            quoted = not quoted
        elif not quoted and (character == "#" or line.startswith("//", index)):
            return line[:index]
        index += 1
    return line


def brace_delta(line: str) -> int:
    """Count how far a line of HCL moves the block depth.

    Args:
        line: One line of HCL with comments removed.

    Returns:
        Opening braces minus closing braces outside quoted text.

    """
    quoted = False
    delta = 0
    index = 0
    while index < len(line):
        character = line[index]
        if character == "\\" and quoted:
            index += 2
            continue
        if character == '"':
            quoted = not quoted
        elif not quoted and character == "{":
            delta += 1
        elif not quoted and character == "}":
            delta -= 1
        index += 1
    return delta


@dataclass
class ModuleCall:
    """A `module` block's pinning attributes.

    Attributes:
        name: The module's label.
        line: The 1-based line the block opens on.
        source: The `source` value, or None.
        version: The `version` value, or None.

    """

    name: str
    line: int
    source: str | None = None
    version: str | None = None


@dataclass
class TerraformFile:
    """What the checks need from one Terraform file.

    Attributes:
        modules: Every module block.
        configures_root: Whether the file declares a provider, backend or cloud block.
        images: Every literal `image` or `image_uri` value with its line.

    """

    modules: list[ModuleCall]
    configures_root: bool
    images: list[tuple[int, str]]


IMAGE_ATTRIBUTE = re.compile(r'^\s*"?(?:image|image_uri)"?\s*[=:]\s*"(.*)"\s*,?\s*$')
ATTRIBUTE = re.compile(r'^\s*(source|version)\s*=\s*"([^"]*)"')
MODULE_BLOCK = re.compile(r'^\s*module\s+"([^"]+)"\s*\{')
PROVIDER_BLOCK = re.compile(r'^\s*provider\s+"[^"]+"\s*\{')
BACKEND_BLOCK = re.compile(r'^\s*(?:backend\s+"[^"]+"|cloud)\s*\{')


def parse_terraform(text: str) -> TerraformFile:  # noqa: PLR0912
    """Scan a Terraform file for module calls, root configuration and images.

    Args:
        text: The file.

    Returns:
        What the checks need from it.

    """
    parsed = TerraformFile(modules=[], configures_root=False, images=[])
    depth = 0
    module: ModuleCall | None = None
    in_terraform_block = False
    heredoc: str | None = None
    for number, raw in enumerate(text.split("\n"), start=1):
        image = IMAGE_ATTRIBUTE.search(raw)
        if image is not None:
            parsed.images.append((number, image.group(1)))
        if heredoc is not None:
            if raw.strip() == heredoc:
                heredoc = None
            continue
        line = hcl_strip_comment(raw)
        if depth == 0:
            opening = MODULE_BLOCK.match(line)
            if opening is not None:
                module = ModuleCall(name=opening.group(1), line=number)
                parsed.modules.append(module)
            if PROVIDER_BLOCK.match(line):
                parsed.configures_root = True
            in_terraform_block = re.match(r"^\s*terraform\s*\{", line) is not None
        elif depth == 1 and module is not None:
            attribute = ATTRIBUTE.match(line)
            if attribute is not None:
                if attribute.group(1) == "source":
                    module.source = attribute.group(2)
                else:
                    module.version = attribute.group(2)
        elif depth == 1 and in_terraform_block and BACKEND_BLOCK.match(line):
            parsed.configures_root = True
        depth += brace_delta(line)
        if depth <= 0:
            depth = 0
            module = None
            in_terraform_block = False
        opener = re.search(r"<<-?\s*([A-Za-z_][A-Za-z0-9_]*)\s*$", line)
        if opener is not None:
            heredoc = opener.group(1)
    return parsed


def module_problem(module: ModuleCall) -> str | None:  # noqa: PLR0911
    """Decide whether a module call is pinned.

    Args:
        module: The module block.

    Returns:
        Why the call is rejected, or None when it is local or pinned.

    """
    source = module.source
    if source is None or source.startswith(("./", "../")):
        return None
    if source.startswith(("git::", "git@", "github.com/", "bitbucket.org/")) or ".git" in source:
        refs = re.findall(r"[?&]ref=([^&]+)", source)
        if refs and (FULL_SHA.fullmatch(refs[-1]) or VERSION_TAG.fullmatch(refs[-1])):
            return None
        return (
            f'module "{module.name}" source `{source}` must pin `?ref=` to a version '
            "tag or commit SHA"
        )
    if "::" in source or "://" in source:
        return (
            f'module "{module.name}" source `{source}` cannot be pinned; use a '
            "registry module with an exact version"
        )
    if module.version is None:
        return f'module "{module.name}" from `{source}` has no `version`; pin an exact version'
    if not EXACT_VERSION.fullmatch(module.version.strip()):
        return f'module "{module.name}" version `{module.version}` is a range; pin an exact version'
    return None


def terraform_image_problem(value: str) -> str | None:
    """Decide whether a Terraform image string is pinned by digest.

    Args:
        value: The string literal assigned to `image` or `image_uri`.

    Returns:
        Why the value is rejected, or None for a digest, a whole interpolation (checked
        where the value is produced) or an interpolated digest.

    """
    if "${" in value:
        whole = re.fullmatch(r"\$\{[^}]*\}", value) is not None
        if whole or "@" in value:
            return None
        return f"image `{value}` appends a tag to an interpolation; pin it by digest instead"
    return image_problem(value)


def terraform_findings(repository: Repository) -> Iterator[Finding]:
    """Check Terraform module pins, image literals and provider lock files.

    Args:
        repository: The repository.

    Yields:
        Every Terraform finding.

    """
    roots: dict[PurePosixPath, PurePosixPath] = {}
    for path in repository.files:
        if path.suffix not in (".tf", ".tfvars"):
            continue
        parsed = parse_terraform(repository.read(path))
        for line, value in parsed.images:
            problem = terraform_image_problem(value)
            if problem is not None:
                yield Finding(str(path), line, "image-digest", problem)
        for module in parsed.modules:
            problem = module_problem(module)
            if problem is not None:
                yield Finding(str(path), module.line, "terraform-module", problem)
        if parsed.configures_root:
            roots.setdefault(path.parent, path)
    for path in repository.files:
        if path.name.endswith(".tftest.hcl"):
            directory = path.parent.parent if path.parent.name == "tests" else path.parent
            roots.setdefault(directory, path)
    for path in repository.named(".terraform.lock.hcl"):
        roots.setdefault(path.parent, path)
    for directory, witness in sorted(roots.items()):
        lock = directory / ".terraform.lock.hcl"
        if lock not in repository.tracked:
            yield Finding(
                str(witness),
                1,
                "terraform-lock",
                f"`{directory.as_posix()}` is a Terraform root or tested module with "
                "no "
                f"committed .terraform.lock.hcl; run `{LOCK_COMMAND}` and commit it",
            )
            continue
        yield from lock_findings(repository, lock)


def lock_findings(repository: Repository, lock: PurePosixPath) -> Iterator[Finding]:
    """Check that every provider in a lock file is hashed for all three platforms.

    Args:
        repository: The repository.
        lock: The `.terraform.lock.hcl` path.

    Yields:
        A finding for each provider with fewer than three `h1:` hashes or no `zh:` hash.

    """
    text = repository.read(lock)
    for match in re.finditer(r'^provider\s+"([^"]+)"\s*\{(.*?)^\}', text, re.MULTILINE | re.DOTALL):
        h1 = set(re.findall(r'"(h1:[^"]+)"', match.group(2)))
        zh = re.findall(r'"zh:[^"]+"', match.group(2))
        if len(h1) < len(LOCK_PLATFORMS) or not zh:
            yield Finding(
                str(lock),
                text.count("\n", 0, match.start()) + 1,
                "terraform-lock",
                f"provider `{match.group(1)}` has {len(h1)} h1: hash(es), so it is "
                "locked "
                f"for fewer than {len(LOCK_PLATFORMS)} platforms; run `{LOCK_COMMAND}`",
            )


def python_findings(repository: Repository) -> Iterator[Finding]:
    """Check that Python projects are locked and that their locks carry hashes.

    Args:
        repository: The repository.

    Yields:
        A finding for each project with dependencies and no covering `uv.lock`, and for
        each registry package in a lock without a hash.

    """
    for path in repository.named("pyproject.toml"):
        try:
            document = tomllib.loads(repository.read(path))
        except tomllib.TOMLDecodeError:
            continue
        project = document.get("project")
        if not is_table(project):
            continue
        has_dependencies = bool(
            project.get("dependencies")
            or project.get("optional-dependencies")
            or document.get("dependency-groups")
        )
        if has_dependencies and not repository.covering(path.parent, ("uv.lock",)):
            yield Finding(
                str(path),
                1,
                "python-lock",
                "no committed uv.lock covers this project; run `uv lock` and commit it",
            )
    for path in repository.named("uv.lock"):
        text = repository.read(path)
        try:
            document = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            yield Finding(str(path), 1, "python-lock", "uv.lock is not valid TOML")
            continue
        lines = {
            match.group(1): text.count("\n", 0, match.start()) + 2
            for match in re.finditer(r'^\[\[package\]\]\nname = "([^"]+)"', text, re.MULTILINE)
        }
        packages = document.get("package")
        for package in packages if is_array(packages) else []:
            if not is_table(package):
                continue
            source = package.get("source")
            if not is_table(source) or "registry" not in source:
                continue
            sdist = package.get("sdist")
            wheels = package.get("wheels")
            hashed = (is_table(sdist) and "hash" in sdist) or (
                is_array(wheels) and any(is_table(wheel) and "hash" in wheel for wheel in wheels)
            )
            if not hashed:
                name = str(package.get("name"))
                yield Finding(
                    str(path),
                    lines.get(name, 1),
                    "python-lock",
                    f"registry package `{name}` has no hash in uv.lock; re-lock with uv",
                )


def package_lock_findings(repository: Repository, path: PurePosixPath) -> Iterator[Finding]:
    """Check every registry entry of a `package-lock.json` for an integrity hash.

    Args:
        repository: The repository.
        path: The lockfile.

    Yields:
        A finding for each installed package without `integrity`, other than links,
        bundled packages, local files and git dependencies pinned to a commit.

    """
    text = repository.read(path)
    lock = load_json(repository, path)
    if not is_table(lock):
        yield Finding(str(path), 1, "node-lock", "the lockfile is not valid JSON")
        return
    packages = lock.get("packages")
    if not is_table(packages):
        yield Finding(
            str(path),
            1,
            "node-lock",
            "lockfileVersion 1 is not checked; regenerate the lockfile with npm 7 or later",
        )
        return
    for key, entry in packages.items():
        if not key or "node_modules/" not in key or not is_table(entry):
            continue
        if entry.get("link") or entry.get("inBundle") or entry.get("integrity"):
            continue
        resolved = str(entry.get("resolved", ""))
        if resolved.startswith("file:") or re.search(r"#[0-9a-f]{40}$", resolved):
            continue
        offset = text.find(f'"{key}": {{')
        yield Finding(
            str(path),
            text.count("\n", 0, offset) + 1 if offset >= 0 else 1,
            "node-lock",
            f"`{key}` has no integrity hash; regenerate the lockfile from the registry",
        )


def pnpm_lock_findings(repository: Repository, path: PurePosixPath) -> Iterator[Finding]:
    """Check every resolution in a `pnpm-lock.yaml` for an integrity hash.

    Args:
        repository: The repository.
        path: The lockfile.

    Yields:
        A finding for each resolution without `integrity`, other than local
        directories and git dependencies pinned to a commit.

    """
    lines = repository.read(path).split("\n")
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("resolution:"):
            continue
        body = stripped[len("resolution:") :].strip()
        if not body:
            indent = len(line) - len(line.lstrip())
            following: list[str] = []
            for next_line in lines[index + 1 :]:
                if next_line.strip() and len(next_line) - len(next_line.lstrip()) <= indent:
                    break
                following.append(next_line.strip())
            body = " ".join(following)
        if (
            "integrity:" in body
            or "directory:" in body
            or re.search(r"commit:\s*[0-9a-f]{40}", body)
        ):
            continue
        yield Finding(
            str(path),
            index + 1,
            "node-lock",
            "a resolution has no integrity hash; regenerate the lockfile from the registry",
        )


def node_findings(repository: Repository) -> Iterator[Finding]:
    """Check that Node projects are locked and that their locks carry integrity hashes.

    Args:
        repository: The repository.

    Yields:
        A finding for each `package.json` with dependencies and no covering lockfile,
        and every lockfile finding.

    """
    for path in repository.named("package.json"):
        manifest = load_json(repository, path)
        if not is_table(manifest):
            continue
        if not any(manifest.get(key) for key in NODE_DEPENDENCY_KEYS[:3]):
            continue
        if not repository.covering(path.parent, NODE_LOCKFILES):
            yield Finding(
                str(path),
                1,
                "node-lock",
                "no committed lockfile covers this package; run `npm install` or "
                "`pnpm install` once and commit the lockfile",
            )
    for path in repository.named("package-lock.json", "npm-shrinkwrap.json"):
        yield from package_lock_findings(repository, path)
    for path in repository.named("pnpm-lock.yaml"):
        yield from pnpm_lock_findings(repository, path)


def go_findings(repository: Repository, sources: Sequence[Source]) -> Iterator[Finding]:
    """Check Go modules for a `go.sum` and CI for `GOFLAGS=-mod=readonly`.

    Args:
        repository: The repository.
        sources: The workflow and action files, searched for `GOFLAGS`.

    Yields:
        A finding for each module with requirements and no `go.sum`, and one when no
        workflow sets `-mod=readonly`.

    """
    modules = repository.named("go.mod")
    for path in modules:
        requires = re.search(r"^require\b", repository.read(path), re.MULTILINE)
        if requires is not None and path.parent / "go.sum" not in repository.tracked:
            yield Finding(
                str(path),
                1,
                "go-sum",
                "the module has requirements but no committed go.sum; run `go mod tidy`",
            )
    if modules and not any(GOFLAGS_READONLY.search(source.text) for source in sources):
        yield Finding(
            str(modules[0]),
            1,
            "go-readonly",
            "no workflow sets `GOFLAGS: -mod=readonly`; set it in the env of the jobs "
            "that build Go",
        )


def is_workflow(path: PurePosixPath) -> bool:
    """Tell whether a repository path is a GitHub Actions workflow file.

    Args:
        path: A path relative to the repository root.

    Returns:
        True for a YAML file directly under `.github/workflows`.

    """
    return path.parent == WORKFLOWS_DIRECTORY and path.suffix in YAML_SUFFIXES


def is_dockerfile(path: PurePosixPath) -> bool:
    """Tell whether a repository path is a Dockerfile.

    Args:
        path: A path relative to the repository root.

    Returns:
        True for `Dockerfile`, `Containerfile`, `Dockerfile.*` and `*.Dockerfile`.

    """
    name = path.name.lower()
    return (
        name in ("dockerfile", "containerfile")
        or name.startswith("dockerfile.")
        or name.endswith(".dockerfile")
    )


def file_findings(repository: Repository) -> tuple[list[Finding], list[Source]]:
    """Check every workflow, action, Dockerfile, compose file and shell script.

    Args:
        repository: The repository.

    Returns:
        The findings, and the workflow and action sources for the Go check.

    """
    findings: list[Finding] = []
    ci_sources: list[Source] = []
    for path in repository.files:
        workflow = is_workflow(path)
        action = path.name in ACTION_FILE_NAMES
        compose = COMPOSE_NAME.fullmatch(path.name) is not None
        if workflow or action or compose:
            source = Source(path, repository.read(path))
            document = yaml_document(source)
            if workflow or action:
                ci_sources.append(source)
            if document is None:
                continue
            if workflow:
                findings.extend(workflow_findings(repository, source, document))
            elif action:
                findings.extend(action_findings(repository, source, document))
            else:
                findings.extend(compose_findings(source, document))
        elif is_dockerfile(path):
            findings.extend(dockerfile_findings(repository, Source(path, repository.read(path))))
        elif path.suffix in SHELL_SUFFIXES:
            source = Source(path, repository.read(path))
            findings.extend(script_findings(repository, source, source.text, 1))
    return findings, ci_sources


def check(repository: Repository) -> list[Finding]:
    """Run every check over a repository.

    Args:
        repository: The repository.

    Returns:
        Every finding, sorted by path and line.

    """
    findings, ci_sources = file_findings(repository)
    findings.extend(python_findings(repository))
    findings.extend(node_findings(repository))
    findings.extend(terraform_findings(repository))
    findings.extend(go_findings(repository, ci_sources))
    unique = {
        (finding.path, finding.line, finding.rule, finding.message): finding for finding in findings
    }
    return sorted(unique.values(), key=lambda finding: (finding.path, finding.line, finding.rule))


def parse_date(value: object) -> datetime.date | None:
    """Read an allowlist expiry, written as a TOML date or an ISO date string.

    Args:
        value: The raw `expires` value.

    Returns:
        The date, or None when it is missing or malformed.

    """
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        try:
            return datetime.date.fromisoformat(value)
        except ValueError:
            return None
    return None


def load_allowlist(root: Path, relative: str, today: datetime.date) -> Allowlist:
    """Parse the allowlist, reporting invalid and expired entries as findings.

    Args:
        root: The repository root.
        relative: The allowlist path, relative to the root.
        today: The date expiry is judged against.

    Returns:
        The usable entries and the findings about the file itself.

    """
    path = root / relative
    if not path.is_file():
        return Allowlist(entries=(), findings=())
    text = path.read_text(encoding="utf-8")
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return Allowlist(
            entries=(),
            findings=(
                Finding(
                    relative,
                    getattr(error, "lineno", 1) or 1,
                    "allowlist",
                    f"the allowlist is not valid TOML: {error}",
                ),
            ),
        )
    raw_entries = document.get("allow", [])
    entry_lines = [
        text.count("\n", 0, match.start()) + 1
        for match in re.finditer(r"^\s*\[\[allow\]\]", text, re.MULTILINE)
    ]
    entries: list[AllowEntry] = []
    findings: list[Finding] = []
    for index, raw in enumerate(raw_entries if is_array(raw_entries) else []):
        line = entry_lines[index] if index < len(entry_lines) else 1
        if not is_table(raw):
            findings.append(
                Finding(relative, line, "allowlist", "an [[allow]] entry must be a table")
            )
            continue
        rule = raw.get("rule")
        glob = raw.get("path")
        ticket = raw.get("ticket")
        contains = raw.get("contains")
        expires = parse_date(raw.get("expires"))
        problems: list[str] = []
        if rule not in ALLOWABLE_RULES:
            problems.append(f"`rule` must be one of {', '.join(sorted(ALLOWABLE_RULES))}")
        if not isinstance(glob, str) or not glob:
            problems.append("`path` must be a glob of repository paths")
        if not isinstance(ticket, str) or not TICKET.fullmatch(ticket):
            problems.append(
                "`ticket` must name the ticket that removes the exception, e.g. OMNI-123"
            )
        if expires is None:
            problems.append("`expires` must be a date, e.g. 2027-01-31")
        if contains is not None and not isinstance(contains, str):
            problems.append("`contains` must be a string")
        if problems:
            findings.append(Finding(relative, line, "allowlist", "; ".join(problems)))
            continue
        if (
            not isinstance(rule, str)
            or not isinstance(glob, str)
            or not isinstance(ticket, str)
            or expires is None
        ):
            continue
        if expires < today:
            findings.append(
                Finding(
                    relative,
                    line,
                    "allowlist",
                    f"the exception for {ticket} expired on {expires.isoformat()}; "
                    "fix the pin "
                    "or renew the entry with a new date",
                )
            )
            continue
        entries.append(
            AllowEntry(
                rule=rule,
                path=glob,
                contains=contains if isinstance(contains, str) else None,
                ticket=ticket,
                expires=expires,
                line=line,
            )
        )
    return Allowlist(entries=tuple(entries), findings=tuple(findings))


def discover(root: Path) -> list[PurePosixPath]:
    """List the tracked files of a git repository.

    Args:
        root: The repository root.

    Returns:
        The repository-relative paths, sorted.

    Raises:
        subprocess.CalledProcessError: When `git ls-files` fails.

    """
    listing = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return sorted(PurePosixPath(entry) for entry in listing.split("\0") if entry)


def write_summary(
    destination: str,
    findings: Sequence[Finding],
    allowed: Sequence[tuple[Finding, AllowEntry]],
    unused: Sequence[AllowEntry],
) -> None:
    """Append the result to the job summary.

    Args:
        destination: The `GITHUB_STEP_SUMMARY` file.
        findings: The findings that fail the check.
        allowed: The findings an allowlist entry excused, with the entry.
        unused: Allowlist entries that excused nothing.

    """
    lines = ["## Dependency pins", ""]
    if findings:
        lines.append(f"**{len(findings)} finding(s)** break the hash-pin standard.")
    else:
        lines.append("Every dependency meets the hash-pin standard.")
    lines.append("")
    if findings:
        counts: dict[str, int] = {}
        for finding in findings:
            counts[finding.rule] = counts.get(finding.rule, 0) + 1
        lines += ["| Rule | Findings |", "| --- | --- |"]
        lines += [f"| `{rule}` | {count} |" for rule, count in sorted(counts.items())]
        lines += ["", "| Location | Rule | Problem |", "| --- | --- | --- |"]
        lines += [
            f"| `{finding.path}:{finding.line}` | `{finding.rule}` | "
            f"{finding.message.replace('|', '\\|')} |"
            for finding in findings[:SUMMARY_ROW_LIMIT]
        ]
        if len(findings) > SUMMARY_ROW_LIMIT:
            lines.append(f"\n{len(findings) - SUMMARY_ROW_LIMIT} more are in the job log.")
        lines.append("")
    if allowed:
        lines += [
            "### Allowed by exception",
            "",
            "| Location | Rule | Ticket | Expires |",
            "| --- | --- | --- | --- |",
        ]
        lines += [
            f"| `{finding.path}:{finding.line}` | `{finding.rule}` | {entry.ticket} | "
            f"{entry.expires.isoformat()} |"
            for finding, entry in allowed
        ]
        lines.append("")
    if unused:
        lines += ["### Unused exceptions", ""]
        lines += [
            f"- line {entry.line}: {entry.ticket} (`{entry.rule}` on `{entry.path}`)"
            for entry in unused
        ]
        lines.append("")
    with Path(destination).open("a", encoding="utf-8") as summary:
        summary.write("\n".join(lines) + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    """Check every tracked file under a repository root against the hash-pin standard.

    Args:
        argv: Command line arguments; defaults to `sys.argv[1:]`.

    Returns:
        0 when nothing was found, 1 otherwise.

    """
    parser = argparse.ArgumentParser(
        description=("Check a repository's dependencies against the hash-pin standard.")
    )
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--allowlist", default=DEFAULT_ALLOWLIST)
    parser.add_argument(
        "--today",
        type=datetime.date.fromisoformat,
        default=datetime.datetime.now(tz=datetime.UTC).date(),
    )
    arguments = parser.parse_args(argv)
    root: Path = arguments.repo_root
    today: datetime.date = arguments.today
    repository = Repository(root=root, files=tuple(discover(root)))
    allowlist = load_allowlist(root, arguments.allowlist, today)
    raw = check(repository)
    failing: list[Finding] = list(allowlist.findings)
    allowed: list[tuple[Finding, AllowEntry]] = []
    used: set[int] = set()
    for finding in raw:
        entry = next((entry for entry in allowlist.entries if entry.matches(finding)), None)
        if entry is None:
            failing.append(finding)
        else:
            allowed.append((finding, entry))
            used.add(entry.line)
    unused = [entry for entry in allowlist.entries if entry.line not in used]
    annotate = os.environ.get("GITHUB_ACTIONS") == "true"
    for finding in failing:
        sys.stdout.write(f"{finding.annotation() if annotate else finding.render()}\n")
    for entry in unused:
        message = f"the exception for {entry.ticket} matched nothing; remove it"
        if annotate:
            sys.stdout.write(f"::warning file={arguments.allowlist},line={entry.line}::{message}\n")
        else:
            sys.stdout.write(f"{arguments.allowlist}:{entry.line}: warning: {message}\n")
    sys.stdout.write(
        f"Checked {len(repository.files)} tracked files: {len(failing)} findings, "
        f"{len(allowed)} allowed by exception.\n"
    )
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        write_summary(summary, failing, allowed, unused)
    return 1 if failing else 0


if __name__ == "__main__":
    sys.exit(main())
