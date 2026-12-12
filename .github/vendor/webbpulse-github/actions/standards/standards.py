"""Enforce the machine-checkable WebbPulse code standards (PLAT-351) on a repository.

Rules over the whole tree:

* `markdown`: no tracked `*.md` beyond README, CHANGELOG, CONTRIBUTING, SECURITY,
  CODE_OF_CONDUCT and LICENSE at any depth, `.github/**`, `CLAUDE.md` at any depth, and
  `.claude/agents/**` and `.claude/skills/**`. A Terraform provider, one with a
  `terraform-registry-manifest.json` at its root, may also track the registry docs
  tfplugindocs generates: `docs/index.md` and `docs/<kind>/*.md`. A repository that
  tracks `.changeset/config.json` may also track the pending Changesets entries,
  `.changeset/*.md` directly in that directory. Markdown under a
  content directory the standards file declares in `[markdown] content` is also allowed.
* `floor`: the repository's ruff, pyright, ESLint, tsconfig and tflint configs do not
  drop below the shared presets; see `floor.py`.
* `shellcheck`: every tracked `*.sh` or `*.bash` file, and every file with a shell
  shebang, passes shellcheck at every severity.
* `pr-trigger`: the `pull_request` trigger of `.github/workflows/ci.yml` (or `ci.yaml`)
  sets no `branches` or `branches-ignore` filter, so a stacked pull request whose base
  is a feature branch still runs CI.

Rules over a pull request only:

* `comment`: no new comment on a line the pull request adds, found with a tokenizer
  per language. Docstrings, TSDoc, Go doc comments, tool directives, a line-1 shebang,
  the declared license header, the `# vX.Y.Z` trailer after a SHA-pinned `uses:`, and a
  line whose old counterpart in the same hunk already had a comment are exempt. Files
  a tool writes, such as `.terraform.lock.hcl` and `pnpm-lock.yaml`, are not scanned.
* `directive-scope`: no added directive that disables checks for a whole file or block,
  or for every rule on a line.
* `pr-title`: the title is `KEY-N: Capitalised sentence`, at most 100 characters; a
  `staging` to `main` release may use `Release YYYY-MM-DD: ...`, and Dependabot and
  github-actions are exempt.
* `ai-attribution`: no AI co-author trailer or "Generated with" footer in any commit
  message of the pull request or in its body.

Exceptions come from `.github/standards.toml`, whose `[[allow]]` entries name a rule, a
path glob, a ticket and an expiry at most 90 days out; an expired or malformed entry is
itself a finding. The same file holds `[presets] python`, the webbpulse-python version
whose presets the repository vendors, an optional `[license] header`, and an optional
`[markdown]` table: `content`, exact tracked directories whose `*.md` files a product
renders and serves, and `decision`, the ticket that decided it. That table never
expires.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal, TypeAlias, get_args

import yaml

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "checks-common")]

import checks_common
import floor
from checks_common import Allowlist, Report, discover, load_allowlist, publish
from comments import Comment, Language, find_comments, language_of

Rule = Literal[
    "markdown",
    "comment",
    "directive-scope",
    "pr-title",
    "ai-attribution",
    "floor",
    "shellcheck",
    "pr-trigger",
    "allowlist",
]
RULES: frozenset[str] = frozenset(get_args(Rule))
ALLOWABLE_RULES: frozenset[str] = frozenset(
    {"markdown", "comment", "directive-scope", "floor", "shellcheck", "pr-trigger"}
)
Finding: TypeAlias = checks_common.Finding[Rule]  # noqa: UP040
REPORT = Report(
    tool="standards",
    heading="Standards",
    failing="break the code standards.",
    passing="The change meets every machine-checked code standard.",
)

DEFAULT_ALLOWLIST = ".github/standards.toml"
MAX_EXCEPTION_DAYS = 90
TITLE_LIMIT = 100
SHELLCHECK_BATCH = 200
PULL_REQUEST_EVENTS = frozenset({"pull_request", "pull_request_target"})
EXEMPT_AUTHORS = frozenset({"dependabot[bot]", "github-actions[bot]"})
ALLOWED_MARKDOWN = frozenset(
    {"README", "CHANGELOG", "CONTRIBUTING", "SECURITY", "CODE_OF_CONDUCT", "LICENSE"}
)
GLOB_CHARACTERS = frozenset("*?[")
RESERVED_CONTENT_PARTS = frozenset({".github", ".claude"})
REGISTRY_MANIFEST = PurePosixPath("terraform-registry-manifest.json")
CHANGESET_CONFIG = PurePosixPath(".changeset/config.json")
REGISTRY_DOC_KINDS = frozenset(
    {
        "actions",
        "data-sources",
        "ephemeral-resources",
        "functions",
        "guides",
        "list-resources",
        "resources",
    }
)
VERSION = re.compile(r"\d+\.\d+\.\d+")
TITLE = re.compile(r"[A-Z][A-Z0-9]+-\d+: [A-Z]")
RELEASE_TITLE = re.compile(r"Release \d{4}-\d{2}-\d{2}: ")
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
PINNED_USES = re.compile(r"^\s*(?:-\s+)?uses:\s*\S+@[0-9a-f]{40}\s*$")
VERSION_TRAILER = re.compile(r"v?\d+(?:\.\d+)*(?:[-+][0-9A-Za-z.-]+)?")
AI_TOOLS = r"(?:claude|anthropic|copilot|chatgpt|openai|gpt-\d|gemini|cursor|codex|devin|aider|windsurf)"
ATTRIBUTION = (
    re.compile(rf"^\s*co-authored-by:.*\b{AI_TOOLS}\b", re.IGNORECASE | re.MULTILINE),
    re.compile(
        r"^\s*co-authored-by:.*noreply@anthropic\.com", re.IGNORECASE | re.MULTILINE
    ),
    re.compile(
        rf"generated\s+(?:with|by|using)\s+\[?(?:{AI_TOOLS}|an?\s+ai\b)", re.IGNORECASE
    ),
    re.compile(r"^\s*claude-session:", re.IGNORECASE | re.MULTILINE),
    re.compile("\N{ROBOT FACE}\\s*generated", re.IGNORECASE),
)
DIRECTIVES = re.compile(
    r"(?:noqa\b|(?:ruff|flake8):\s*noqa\b|type:\s*ignore\b|pyright:\s*|mypy:\s*"
    r"|fmt:\s*(?:off|on|skip)\b|isort:\s*(?:skip|off|on)\b|pragma:\s*no\s*(?:cover|branch)\b"
    r"|-\*-.*coding[:=]|eslint-(?:disable|enable|env)\b|eslint\s+[@\w/-]+\s*:"
    r"|@ts-(?:expect-error|ignore|nocheck|check)\b"
    r"|prettier-ignore\b|(?:istanbul|c8|v8)\s+ignore\b|<reference\s|<amd-module\b"
    r"|shellcheck\s+(?:disable|enable|source|shell|external-sources)="
    r"|tflint-ignore(?:-file)?:|nolint\b|go:\w|lint:(?:ignore|file-ignore)\b"
    r"|yamllint\s+(?:disable|enable)|zizmor:\s*ignore\b|yaml-language-server:"
    r"|nosec\b|checkov:skip=)"
)
CODES = r"\s*:\s*[A-Z]+[0-9]+"
UNSCOPED: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(rf"(?:ruff|flake8):\s*noqa\b(?!{CODES})"),
        "a file-level noqa without codes disables every rule in the file",
    ),
    (
        re.compile(rf"noqa\b(?!{CODES})"),
        "a bare noqa disables every rule on the line; name the codes",
    ),
    (
        re.compile(r"type:\s*ignore\b(?!\[)"),
        "a bare type: ignore hides every error on the line; name the code",
    ),
    (
        re.compile(r"pyright:\s*ignore\b(?!\[)"),
        "a bare pyright: ignore hides every error on the line; name the rule",
    ),
    (
        re.compile(r"eslint-disable(?![-\w])"),
        (
            "a block eslint-disable turns rules off for the rest of the file; use "
            "eslint-disable-next-line with one rule"
        ),
    ),
    (
        re.compile(r"eslint-disable-(?:next-)?line\s*$"),
        "an eslint-disable without a rule turns every rule off; name the rule",
    ),
    (
        re.compile(r"@ts-nocheck\b"),
        "@ts-nocheck turns type checking off for the whole file",
    ),
    (
        re.compile(r"@ts-ignore\b"),
        "@ts-ignore hides any error; use @ts-expect-error with a reason",
    ),
    (
        re.compile(r"tflint-ignore-file:"),
        "tflint-ignore-file turns rules off for the whole file",
    ),
    (
        re.compile(r"nolint\b(?!:)"),
        "a bare nolint disables every linter on the line; name the linter",
    ),
    (
        re.compile(r"nosec\b(?!\s*:?\s*B[0-9]+)"),
        "a bare nosec hides every bandit finding on the line; name the test ID",
    ),
    (
        re.compile(r"checkov:skip=(?![A-Z][A-Z0-9]*_[A-Z0-9_]+)"),
        "a checkov skip without a check ID; name the check",
    ),
)
SHELLCHECK_FILE_SCOPE = re.compile(r"shellcheck\s+disable=")
SHELL_SUFFIXES = frozenset({".sh", ".bash"})
GENERATED_FILES = frozenset({".terraform.lock.hcl", "pnpm-lock.yaml"})
CI_WORKFLOWS = frozenset(
    {
        PurePosixPath(".github/workflows/ci.yml"),
        PurePosixPath(".github/workflows/ci.yaml"),
    }
)
BRANCH_FILTERS = frozenset({"branches", "branches-ignore"})


@dataclass(frozen=True)
class FileChange:
    """The lines a pull request adds to one file.

    Attributes:
        path: The file at the head commit.
        old_path: The file at the merge base, or None when the file is new.
        added: The 1-based head lines the pull request adds.
        counterparts: For each added line, the merge-base line it replaces in the
            same hunk, when there is one.

    """

    path: PurePosixPath
    old_path: PurePosixPath | None
    added: frozenset[int]
    counterparts: Mapping[int, int] = field(default_factory=dict[int, int])


@dataclass(frozen=True)
class PullRequest:
    """The parts of a pull request event the rules read.

    Attributes:
        title: The pull request title.
        body: The pull request body.
        author: The login that opened it.
        head_ref: The source branch.
        base_ref: The target branch.
        base_sha: The target branch commit the event names.
        head_sha: The pull request's head commit.

    """

    title: str
    body: str
    author: str
    head_ref: str
    base_ref: str
    base_sha: str
    head_sha: str


def text_field(table: Mapping[str, object], *keys: str) -> str:
    """Read a nested string from an event payload.

    Args:
        table: The payload, or a table inside it.
        *keys: The path of keys to follow.

    Returns:
        The string, or empty when any key is missing or the value is not a string.

    """
    current: object = table
    for key in keys:
        if not isinstance(current, Mapping):
            return ""
        current = floor.as_table(current) or {}
        current = current.get(key)
    return current if isinstance(current, str) else ""


def pull_request_of(
    event_name: str, payload: Mapping[str, object]
) -> PullRequest | None:
    """Read the pull request from an event payload.

    Args:
        event_name: The `GITHUB_EVENT_NAME`.
        payload: The parsed `GITHUB_EVENT_PATH` file.

    Returns:
        The pull request, or None for any other event.

    """
    if event_name not in PULL_REQUEST_EVENTS:
        return None
    pull = floor.as_table(payload.get("pull_request"))
    if pull is None:
        return None
    return PullRequest(
        title=text_field(pull, "title"),
        body=text_field(pull, "body"),
        author=text_field(pull, "user", "login"),
        head_ref=text_field(pull, "head", "ref"),
        base_ref=text_field(pull, "base", "ref"),
        base_sha=text_field(pull, "base", "sha"),
        head_sha=text_field(pull, "head", "sha"),
    )


def git(root: Path, *arguments: str) -> str:
    """Run git in the repository and return its output.

    Args:
        root: The repository root.
        *arguments: The git arguments.

    Returns:
        The standard output.

    Raises:
        subprocess.CalledProcessError: When git fails.

    """
    return subprocess.run(  # noqa: S603
        ["git", "-c", "core.quotePath=false", *arguments],  # noqa: S607
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout


def parse_diff(diff: str) -> list[FileChange]:
    """Parse `git diff --unified=0` output into the lines each file gains.

    Args:
        diff: The diff text.

    Returns:
        One change per file that still exists at the head and gains lines.

    """
    changes: list[FileChange] = []
    old_path: PurePosixPath | None = None
    path: PurePosixPath | None = None
    added: set[int] = set()
    counterparts: dict[int, int] = {}

    def flush() -> None:
        """Record the file being read, if it gained lines."""
        if path is not None and added:
            changes.append(
                FileChange(path, old_path, frozenset(added), dict(counterparts))
            )

    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            flush()
            old_path, path, added, counterparts = None, None, set(), {}
        elif line.startswith("--- "):
            old_path = None if line == "--- /dev/null" else PurePosixPath(line[6:])
        elif line.startswith("+++ "):
            path = None if line == "+++ /dev/null" else PurePosixPath(line[6:])
        elif match := HUNK.match(line):
            old_start, old_count = int(match.group(1)), int(match.group(2) or "1")
            new_start, new_count = int(match.group(3)), int(match.group(4) or "1")
            for index in range(new_count):
                added.add(new_start + index)
                if index < old_count:
                    counterparts[new_start + index] = old_start + index
    flush()
    return changes


def commented_lines(comments: Sequence[Comment]) -> set[int]:
    """List every line a comment touches.

    Args:
        comments: The comments in a file.

    Returns:
        The 1-based lines.

    """
    return {
        line for comment in comments for line in range(comment.start, comment.end + 1)
    }


def license_lines(document: Mapping[str, object]) -> tuple[str, ...]:
    """Read the declared license header, one entry per non-blank line.

    Args:
        document: The parsed standards file.

    Returns:
        The header's lines, stripped, or none when no header is declared.

    """
    table = floor.as_table(document.get("license")) or {}
    header = table.get("header")
    if not isinstance(header, str):
        return ()
    return tuple(line.strip() for line in header.splitlines() if line.strip())


def is_license(comment: Comment, header: tuple[str, ...]) -> bool:
    """Tell whether a comment is part of the declared license header.

    Args:
        comment: A comment.
        header: The declared header lines.

    Returns:
        True when the comment sits within the file's opening lines and its words
        are lines of the header.

    """
    if not header or comment.start > len(header) + 2:
        return False
    words = [line.strip() for line in comment.body.splitlines() if line.strip()]
    return bool(words) and all(word in header for word in words)


def is_version_trailer(
    language: Language, comment: Comment, lines: Sequence[str]
) -> bool:
    """Tell whether a YAML comment is the version trailer on a SHA-pinned `uses:`.

    Args:
        language: The file's language.
        comment: A comment.
        lines: The file's lines.

    Returns:
        True for `uses: owner/repo@<sha> # vX.Y.Z`.

    """
    if language != "yaml" or comment.start > len(lines):
        return False
    line = lines[comment.start - 1]
    before = line[: line.index("#")] if "#" in line else line
    return bool(PINNED_USES.match(before) and VERSION_TRAILER.fullmatch(comment.body))


@dataclass(frozen=True)
class DiffScan:
    """Inputs for the rules that read the lines a pull request adds.

    Attributes:
        root: The repository root.
        merge_base: The merge base of the pull request's base and head.
        head: The pull request's head commit.
        header: The declared license header lines.

    """

    root: Path
    merge_base: str
    head: str
    header: tuple[str, ...]

    def show(self, commit: str, path: PurePosixPath) -> str | None:
        """Read a file at a commit.

        Args:
            commit: The commit.
            path: The file.

        Returns:
            The contents, or None when the file is absent there.

        """
        try:
            return git(self.root, "show", f"{commit}:{path}")
        except subprocess.CalledProcessError:
            return None

    def findings(self) -> Iterator[Finding]:
        """Check every file the pull request adds lines to.

        Yields:
            Each new comment and each unscoped directive.

        """
        diff = git(
            self.root,
            "diff",
            "--unified=0",
            "--no-color",
            "--no-ext-diff",
            "--find-renames",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            f"{self.merge_base}...{self.head}",
        )
        for change in parse_diff(diff):
            if change.path.name in GENERATED_FILES:
                continue
            text = self.show(self.head, change.path)
            if text is None:
                continue
            language = language_of(change.path, text)
            if language is None:
                continue
            comments = find_comments(language, text)
            old_text = (
                self.show(self.merge_base, change.old_path)
                if change.old_path is not None
                else None
            )
            old_commented = (
                commented_lines(find_comments(language, old_text))
                if old_text is not None
                else set()
            )
            yield from self.file_findings(
                change, language, text, comments, old_commented
            )

    def file_findings(
        self,
        change: FileChange,
        language: Language,
        text: str,
        comments: Sequence[Comment],
        old_commented: set[int],
    ) -> Iterator[Finding]:
        """Check the comments on one file's added lines.

        Args:
            change: The lines the file gains.
            language: The file's language.
            text: The file at the head.
            comments: The comments in the file at the head.
            old_commented: The merge-base lines that carry a comment.

        Yields:
            Each new comment and each unscoped directive on an added line.

        """
        lines = text.split("\n")
        first_code = first_code_line(language, lines)
        for comment in comments:
            touched = sorted(
                line
                for line in range(comment.start, comment.end + 1)
                if line in change.added
            )
            if not touched:
                continue
            where = str(change.path)
            if DIRECTIVES.match(comment.body):
                problem = unscoped(language, comment, first_code)
                if problem is not None:
                    yield Finding(where, touched[0], "directive-scope", problem)
                continue
            if comment.doc or is_license(comment, self.header):
                continue
            if is_version_trailer(language, comment, lines):
                continue
            if any(change.counterparts.get(line) in old_commented for line in touched):
                continue
            snippet = " ".join(comment.text.split())
            yield Finding(
                where,
                touched[0],
                "comment",
                f"new comment `{snippet[:80]}`; the standard bans code comments: "
                "rename or split the code, and put the prose in the commit, PR or ticket",
            )


def first_code_line(language: Language, lines: Sequence[str]) -> int:
    """Find the first line of a shell script that is neither blank nor a comment.

    Args:
        language: The file's language.
        lines: The file's lines.

    Returns:
        The 1-based line, or one past the end for a file of only comments; 0 for
        other languages, where file scope does not apply.

    """
    if language != "shell":
        return 0
    for number, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return number
    return len(lines) + 1


def unscoped(language: Language, comment: Comment, first_code: int) -> str | None:
    """Say why a directive disables too much, if it does.

    Args:
        language: The file's language.
        comment: A directive comment.
        first_code: The first code line of a shell script, else 0.

    Returns:
        The problem, or None for a directive scoped to one rule on one line.

    """
    for pattern, problem in UNSCOPED:
        if pattern.match(comment.body):
            return problem
    if (
        language == "shell"
        and SHELLCHECK_FILE_SCOPE.match(comment.body)
        and comment.start < first_code
    ):
        return (
            "a shellcheck disable before the first command applies to the whole file; "
            "move it onto the line it excuses"
        )
    return None


def is_registry_doc(path: PurePosixPath) -> bool:
    """Tell whether a path is in the Terraform registry docs layout tfplugindocs writes.

    Args:
        path: A tracked markdown file.

    Returns:
        True for `docs/index.md` and `docs/<kind>/<name>.md` with a registry kind.

    """
    match path.parts:
        case ("docs", "index.md"):
            return True
        case ("docs", kind, _):
            return kind in REGISTRY_DOC_KINDS
        case _:
            return False


def is_changeset_file(path: PurePosixPath) -> bool:
    """Tell whether a path is a pending entry Changesets writes and consumes at release.

    Args:
        path: A tracked markdown file.

    Returns:
        True for `.changeset/<name>.md` directly in the root `.changeset` directory.

    """
    match path.parts:
        case (".changeset", _):
            return True
        case _:
            return False


@dataclass(frozen=True)
class MarkdownContent:
    """The `[markdown]` table of the standards file, validated.

    Attributes:
        directories: The content directories whose markdown is exempt.
        problems: What is wrong with the table, one message each.

    """

    directories: tuple[PurePosixPath, ...] = ()
    problems: tuple[str, ...] = ()


def tracked_directories(files: Sequence[PurePosixPath]) -> frozenset[PurePosixPath]:
    """List every directory that holds a tracked file, at any depth.

    Args:
        files: The tracked files.

    Returns:
        Each ancestor directory of a tracked file, without the repository root.

    """
    root = PurePosixPath()
    return frozenset(
        parent for path in files for parent in path.parents if parent != root
    )


def content_shape(entry: str) -> str | None:
    """Check that a `[markdown] content` entry is an exact directory a product may own.

    Args:
        entry: The entry.

    Returns:
        What is wrong with the entry's shape, or None when it is an exact directory.

    """
    path = PurePosixPath(entry)
    if any(character in GLOB_CHARACTERS for character in entry):
        return "must be an exact directory, not a glob"
    if entry in {"", ".", "/"} or path.is_absolute():
        return "must be a directory below the repository root"
    if str(path) != entry or ".." in path.parts:
        return "must be a plain repository-relative path, such as content/posts"
    if RESERVED_CONTENT_PARTS.intersection(path.parts):
        return "may not be under `.github` or `.claude`"
    return None


def content_problem(entry: object, directories: frozenset[PurePosixPath]) -> str | None:
    """Check one `[markdown] content` entry.

    Args:
        entry: The parsed entry.
        directories: The directories that hold a tracked file.

    Returns:
        Why the entry is not a usable content directory, or None when it is.

    """
    if not isinstance(entry, str):
        return "`[markdown] content` entries must be directory strings"
    reason = content_shape(entry)
    if reason is None and PurePosixPath(entry) not in directories:
        reason = "is not a tracked directory"
    return None if reason is None else f"`[markdown] content` entry `{entry}` {reason}"


def markdown_content(
    document: Mapping[str, object], files: Sequence[PurePosixPath]
) -> MarkdownContent:
    """Read and validate the `[markdown]` table of the standards file.

    Args:
        document: The parsed standards file.
        files: The tracked files.

    Returns:
        The usable content directories and the problems with the table. No directory is
        usable while `decision` is not a ticket key.

    """
    if "markdown" not in document:
        return MarkdownContent()
    table = floor.as_table(document["markdown"])
    if table is None:
        return MarkdownContent(problems=("`[markdown]` must be a table",))
    problems: list[str] = []
    decision = table.get("decision")
    decided = isinstance(decision, str) and bool(
        checks_common.TICKET.fullmatch(decision)
    )
    if not decided:
        problems.append(
            "`[markdown] decision` must name the ticket that decided the content "
            "directories, e.g. PLAT-411"
        )
    raw_content = table.get("content")
    if not isinstance(raw_content, list) or not raw_content:
        problems.append("`[markdown] content` must be a non-empty list of directories")
        raw_content = []
    known = tracked_directories(files)
    directories: list[PurePosixPath] = []
    for entry in raw_content:
        problem = content_problem(entry, known)
        if problem is not None:
            problems.append(problem)
        elif isinstance(entry, str):
            directories.append(PurePosixPath(entry))
    usable = tuple(directories) if decided else ()
    return MarkdownContent(directories=usable, problems=tuple(problems))


def markdown_findings(
    files: Sequence[PurePosixPath], content: Sequence[PurePosixPath] = ()
) -> Iterator[Finding]:
    """Flag every tracked markdown file outside the standard repository documents.

    Args:
        files: The tracked files.
        content: The declared content directories whose markdown is exempt.

    Yields:
        One finding per disallowed markdown file.

    """
    provider = REGISTRY_MANIFEST in files
    changesets = CHANGESET_CONFIG in files
    exempt = frozenset(content)
    for path in files:
        if path.suffix.lower() != ".md":
            continue
        parts = path.parts
        if path.stem.upper() in ALLOWED_MARKDOWN or path.name == "CLAUDE.md":
            continue
        if provider and is_registry_doc(path):
            continue
        if changesets and is_changeset_file(path):
            continue
        if exempt.intersection(path.parents):
            continue
        if parts[0] == ".github":
            continue
        if any(
            part == ".claude"
            and index + 1 < len(parts) - 1
            and parts[index + 1] in {"agents", "skills"}
            for index, part in enumerate(parts)
        ):
            continue
        yield Finding(
            str(path),
            1,
            "markdown",
            "markdown documents are banned; move the content to a ticket, a "
            "Standupless document, a docstring or the PR body",
        )


def shell_scripts(root: Path, files: Sequence[PurePosixPath]) -> list[PurePosixPath]:
    """List the tracked shell scripts: by suffix, or by a shell shebang.

    Args:
        root: The repository root.
        files: The tracked files.

    Returns:
        The scripts, sorted.

    """
    scripts: list[PurePosixPath] = []
    for path in files:
        if path.suffix in SHELL_SUFFIXES:
            scripts.append(path)
            continue
        if path.suffix:
            continue
        full = root / path
        if full.is_symlink() or not full.is_file():
            continue
        with full.open("rb") as handle:
            first = handle.readline(200).decode("utf-8", errors="replace")
        if language_of(path, first) == "shell":
            scripts.append(path)
    return sorted(scripts)


def shellcheck_binary() -> str | None:
    """Find shellcheck, preferring the copy installed beside this interpreter.

    Returns:
        The executable's path, or None when it is not installed.

    """
    beside = Path(sys.executable).parent / "shellcheck"
    if beside.is_file():
        return str(beside)
    return shutil.which("shellcheck")


def shellcheck_findings(
    root: Path, files: Sequence[PurePosixPath]
) -> Iterator[Finding]:
    """Run shellcheck over every tracked shell script.

    Args:
        root: The repository root.
        files: The tracked files.

    Yields:
        One finding per shellcheck diagnostic, at every severity.

    """
    scripts = shell_scripts(root, files)
    if not scripts:
        return
    binary = shellcheck_binary()
    if binary is None:
        yield Finding(str(scripts[0]), 1, "shellcheck", "shellcheck is not installed")
        return
    for start in range(0, len(scripts), SHELLCHECK_BATCH):
        batch = [str(path) for path in scripts[start : start + SHELLCHECK_BATCH]]
        result = subprocess.run(  # noqa: S603
            [binary, "--format=json1", "--", *batch],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
        try:
            report = floor.as_table(json.loads(result.stdout or "{}")) or {}
        except json.JSONDecodeError:
            report = {}
        diagnostics = report.get("comments")
        if result.returncode not in {0, 1} or not isinstance(diagnostics, list):
            yield Finding(
                batch[0], 1, "shellcheck", f"shellcheck failed: {result.stderr.strip()}"
            )
            continue
        for raw in diagnostics:
            diagnostic = floor.as_table(raw) or {}
            line = diagnostic.get("line")
            yield Finding(
                str(diagnostic.get("file", batch[0])),
                line if isinstance(line, int) else 1,
                "shellcheck",
                f"SC{diagnostic.get('code')} ({diagnostic.get('level')}): "
                f"{diagnostic.get('message')}",
            )


def mapping_entry(node: yaml.Node, key: str) -> yaml.Node | None:
    """Find the value of a key in a composed YAML mapping.

    Args:
        node: A composed YAML node.
        key: The scalar key to look up.

    Returns:
        The key's value node, or None when the node is not a mapping or lacks the key.

    """
    if not isinstance(node, yaml.MappingNode):
        return None
    for key_node, value_node in node.value:
        if isinstance(key_node, yaml.ScalarNode) and key_node.value == key:
            return value_node
    return None


def pr_trigger_findings(
    root: Path, files: Sequence[PurePosixPath]
) -> Iterator[Finding]:
    """Flag a branch filter on the CI workflow's `pull_request` trigger.

    A file that does not parse is left to workflow lint.

    Args:
        root: The repository root.
        files: The tracked files.

    Yields:
        One finding per `branches` or `branches-ignore` key under `on.pull_request`.

    """
    for path in sorted(CI_WORKFLOWS.intersection(files)):
        try:
            document = yaml.compose((root / path).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if document is None:
            continue
        triggers = mapping_entry(document, "on")
        trigger = None if triggers is None else mapping_entry(triggers, "pull_request")
        if not isinstance(trigger, yaml.MappingNode):
            continue
        for key_node, _ in trigger.value:
            if (
                isinstance(key_node, yaml.ScalarNode)
                and key_node.value in BRANCH_FILTERS
            ):
                yield Finding(
                    str(path),
                    key_node.start_mark.line + 1,
                    "pr-trigger",
                    f"`on.pull_request.{key_node.value}` skips CI on stacked pull "
                    "requests; drop the filter so CI runs against any base branch",
                )


def title_findings(pull: PullRequest) -> Iterator[Finding]:
    """Check the pull request title's shape.

    Args:
        pull: The pull request.

    Yields:
        A finding when the title breaks the shape or the length limit.

    """
    if pull.author in EXEMPT_AUTHORS:
        return
    release = pull.head_ref == "staging" and pull.base_ref == "main"
    if not (TITLE.match(pull.title) or (release and RELEASE_TITLE.match(pull.title))):
        shape = "`KEY-N: Capitalised sentence`"
        if release:
            shape += " or `Release YYYY-MM-DD: ...`"
        yield Finding("", 0, "pr-title", f"the title `{pull.title}` must be {shape}")
    if len(pull.title) > TITLE_LIMIT:
        yield Finding(
            "",
            0,
            "pr-title",
            f"the title is {len(pull.title)} characters; the limit is {TITLE_LIMIT}",
        )


def attribution_findings(root: Path, pull: PullRequest) -> Iterator[Finding]:
    """Check every commit message and the pull request body for AI attribution.

    Args:
        root: The repository root.
        pull: The pull request.

    Yields:
        One finding per commit or body that carries an attribution.

    """
    log = git(root, "log", "--format=%H%x00%B%x1e", f"{pull.base_sha}..{pull.head_sha}")
    sources = [
        (f"commit {sha[:12]}", message)
        for sha, _, message in (
            entry.strip("\n").partition("\0")
            for entry in log.split("\x1e")
            if entry.strip()
        )
    ]
    sources.append(("the pull request body", pull.body))
    for where, text in sources:
        for pattern in ATTRIBUTION:
            match = pattern.search(text)
            if match is not None:
                yield Finding(
                    "",
                    0,
                    "ai-attribution",
                    f"{where} carries AI attribution `{match.group(0).strip()}`; remove it",
                )
                break


def config_findings(allowlist: Allowlist[Rule], relative: str) -> Iterator[Finding]:
    """Check the non-allowlist tables of the standards file.

    Args:
        allowlist: The parsed standards file.
        relative: Its path, relative to the repository root.

    Yields:
        A finding for a malformed `[presets]` or `[license]` table.

    """
    document = allowlist.document
    version = floor.preset_table(document)
    presets = floor.as_table(document.get("presets")) or {}
    if "python" in presets and (version is None or not VERSION.fullmatch(version)):
        yield Finding(
            relative,
            1,
            "allowlist",
            "`[presets] python` must be a version such as 0.126.0",
        )
    license_table = floor.as_table(document.get("license")) or {}
    if "header" in license_table and not isinstance(license_table["header"], str):
        yield Finding(relative, 1, "allowlist", "`[license] header` must be a string")


@dataclass(frozen=True)
class Options:
    """The command line, parsed.

    Attributes:
        root: The repository root.
        allowlist: The standards file, relative to the root.
        today: The date expiry is judged against.
        event_name: The GitHub event name, or empty outside Actions.
        event_path: The GitHub event payload file, or None.
        tflint_preset: The preset `templates/tflint.hcl`, or None to skip Terraform.

    """

    root: Path
    allowlist: str
    today: datetime.date
    event_name: str
    event_path: Path | None
    tflint_preset: Path | None


def repository_relative(root: Path, path: str) -> str:
    """Express a command-line path relative to the repository root.

    Findings and `[[allow]]` globs use repository paths, so a file named by an
    absolute path must be reported by its repository path for entries to match it.

    Args:
        root: The repository root.
        path: The path as given, absolute or relative to the root.

    Returns:
        The path relative to the root, or the path unchanged when it is relative
        or lies outside the root.

    """
    candidate = Path(path)
    if not candidate.is_absolute():
        return path
    try:
        return candidate.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path


def parse_options(argv: Sequence[str] | None) -> Options:
    """Parse the command line.

    Args:
        argv: Command line arguments; defaults to `sys.argv[1:]`.

    Returns:
        The options.

    """
    parser = argparse.ArgumentParser(
        description="Check a repository against the WebbPulse code standards."
    )
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--allowlist", default=DEFAULT_ALLOWLIST)
    parser.add_argument(
        "--today",
        type=datetime.date.fromisoformat,
        default=datetime.datetime.now(tz=datetime.UTC).date(),
    )
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument(
        "--event-path", type=Path, default=os.environ.get("GITHUB_EVENT_PATH") or None
    )
    parser.add_argument("--tflint-preset", type=Path, default=None)
    arguments = parser.parse_args(argv)
    return Options(
        root=arguments.repo_root,
        allowlist=repository_relative(arguments.repo_root, arguments.allowlist),
        today=arguments.today,
        event_name=arguments.event_name,
        event_path=arguments.event_path,
        tflint_preset=arguments.tflint_preset,
    )


def load_event(path: Path | None) -> Mapping[str, object]:
    """Read the GitHub event payload.

    Args:
        path: The payload file, or None.

    Returns:
        The payload, or an empty table when there is none.

    """
    if path is None or not path.is_file():
        return {}
    return floor.as_table(json.loads(path.read_text(encoding="utf-8"))) or {}


def pull_request_findings(
    root: Path, pull: PullRequest, header: tuple[str, ...]
) -> Iterator[Finding]:
    """Run the rules that read a pull request.

    Args:
        root: The repository root.
        pull: The pull request.
        header: The declared license header lines.

    Yields:
        Each comment, directive-scope, pr-title and ai-attribution finding.

    """
    yield from title_findings(pull)
    if not pull.base_sha or not pull.head_sha:
        return
    merge_base = git(root, "merge-base", pull.base_sha, pull.head_sha).strip()
    yield from DiffScan(root, merge_base, pull.head_sha, header).findings()
    yield from attribution_findings(root, pull)


def check(options: Options, allowlist: Allowlist[Rule]) -> tuple[list[Finding], int]:
    """Run every rule over the repository.

    Args:
        options: The command line.
        allowlist: The parsed standards file.

    Returns:
        Every finding, sorted, and the number of tracked files.

    """
    root = options.root
    files = discover(root)
    findings: list[Finding] = list(config_findings(allowlist, options.allowlist))
    content = markdown_content(allowlist.document, files)
    findings.extend(
        Finding(options.allowlist, 1, "allowlist", problem)
        for problem in content.problems
    )
    findings.extend(markdown_findings(files, content.directories))
    tree = floor.Tree(root=root, files=frozenset(files))
    findings.extend(
        Finding(item.path, item.line, "floor", item.message)
        for item in floor.floor_findings(
            tree,
            floor.preset_table(allowlist.document),
            options.allowlist,
            options.tflint_preset,
            floor.fetch_url,
        )
    )
    findings.extend(shellcheck_findings(root, files))
    findings.extend(pr_trigger_findings(root, files))
    pull = pull_request_of(options.event_name, load_event(options.event_path))
    if pull is not None:
        findings.extend(
            pull_request_findings(root, pull, license_lines(allowlist.document))
        )
    unique = {
        (finding.path, finding.line, finding.rule, finding.message): finding
        for finding in findings
    }
    ordered = sorted(
        unique.values(), key=lambda finding: (finding.path, finding.line, finding.rule)
    )
    return ordered, len(files)


def main(argv: Sequence[str] | None = None) -> int:
    """Check a repository, and a pull request when there is one, against the standards.

    Args:
        argv: Command line arguments; defaults to `sys.argv[1:]`.

    Returns:
        0 when nothing was found, 1 otherwise.

    """
    options = parse_options(argv)
    allowlist: Allowlist[Rule] = load_allowlist(
        options.root,
        options.allowlist,
        options.today,
        allowable=ALLOWABLE_RULES,
        allowlist_rule="allowlist",
        remedy="fix the code",
        max_days=MAX_EXCEPTION_DAYS,
    )
    findings, count = check(options, allowlist)
    return publish(
        REPORT, findings, allowlist, options.allowlist, f"{count} tracked files"
    )


if __name__ == "__main__":
    sys.exit(main())
