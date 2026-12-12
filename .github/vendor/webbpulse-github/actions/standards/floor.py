"""The `floor` rule: a repository's language config never drops below the presets.

* Python: every ruff config extends the vendored `.webbpulse/ruff.toml` and never sets
  `select`; every pyright config extends the vendored `.webbpulse/pyrightconfig.json`
  and keeps `typeCheckingMode` at `standard` or `strict`. Each vendored copy must be
  byte-identical to the preset published at the `[presets] python` version.
* TypeScript: every `eslint.config.*` imports the shared config, every type-checking
  tsconfig extends a shared tsconfig without turning a strict flag off, and every
  script that runs ESLint passes `--max-warnings 0`.
* Terraform: no `.tflint.hcl` disables a rule or plugin the preset enables.

Ignores and downgrades beyond the preset are findings too, each naming the rule in its
message so an allowlist entry's `contains` can excuse exactly that rule.
"""

from __future__ import annotations

import json
import posixpath
import re
import tomllib
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from comments import javascript_comments

PRESET_SOURCE_DIRECTORY = PurePosixPath("src/webbpulse/presets")
PYTHON_PRESET_URL = (
    "https://raw.githubusercontent.com/WebbPulse/webbpulse-python/v{version}/"
    f"{PRESET_SOURCE_DIRECTORY}/{{name}}"
)
VENDOR_DIRECTORY = ".webbpulse"
RUFF_PRESET = "ruff.toml"
PYRIGHT_PRESET = "pyrightconfig.json"
ESLINT_CONFIGS = frozenset(
    {"@webbpulse/eslint-config", "@webbpulse/eslint-config/react"}
)
TSCONFIG_PRESETS = frozenset(
    {
        "@webbpulse/tsconfig/base.json",
        "@webbpulse/tsconfig/library.json",
        "@webbpulse/tsconfig/vite-app.json",
        "@webbpulse/tsconfig/node.json",
    }
)
STRICT_FLAGS = (
    "strict",
    "noUncheckedIndexedAccess",
    "noImplicitOverride",
    "noFallthroughCasesInSwitch",
)
PYRIGHT_MODES = frozenset({"standard", "strict"})
PYRIGHT_DOWNGRADES = (False, "none", "information", "warning")
RUFF_IGNORE_KEYS = ("ignore", "extend-ignore")
RUFF_PER_FILE_KEYS = ("per-file-ignores", "extend-per-file-ignores")
ESLINT_CONFIG_NAME = re.compile(r"eslint\.config\.(?:js|mjs|cjs|ts|mts|cts)")
IMPORT_SPECIFIER = re.compile(
    r"(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)(['\"])([^'\"]+)\1"
)
RULE_OFF = re.compile(
    r"(['\"])([@\w/.-]+)\1\s*:\s*(?:\[\s*)?(?:(['\"])off\3|0)(?=\s*[,\]}])"
    r"|\b([\w-]+)\s*:\s*(?:\[\s*)?(['\"])off\5(?=\s*[,\]}])"
)
ESLINT_COMMAND = re.compile(r"(?:^|[\s;&|(])eslint(?=\s|$)")
MAX_WARNINGS_ZERO = re.compile(r"--max-warnings(?:=|\s+)0\b")
HCL_BLOCK = re.compile(r'^\s*(rule|plugin)\s+"([^"]+)"\s*\{')
HCL_ENABLED = re.compile(r"^\s*enabled\s*=\s*(true|false)\b")
DISABLED_BY_DEFAULT = re.compile(r"^\s*disabled_by_default\s*=\s*true\b")
JSON_TRAILING_COMMA = re.compile(r",(\s*[}\]])")

Fetch = Callable[[str], bytes]


@dataclass(frozen=True)
class FloorFinding:
    """A floor violation before it becomes a check finding.

    Attributes:
        path: The file, relative to the repository root.
        line: The 1-based line.
        message: What drops below the floor.

    """

    path: str
    line: int
    message: str


@dataclass(frozen=True)
class Tree:
    """The repository files the floor rule reads.

    Attributes:
        root: The repository root on disk.
        files: Every tracked file, relative to the root.

    """

    root: Path
    files: frozenset[PurePosixPath]

    def read(self, path: PurePosixPath) -> str:
        """Read a tracked file as text.

        Args:
            path: The file, relative to the root.

        Returns:
            The contents, with undecodable bytes replaced.

        """
        return (self.root / path).read_text(encoding="utf-8", errors="replace")


def fetch_url(url: str) -> bytes:
    """Download a public file.

    Args:
        url: An https URL.

    Returns:
        The response body.

    Raises:
        ValueError: When the URL is not https.

    """
    if not url.startswith("https://"):
        message = f"refusing to fetch a non-https URL: {url}"
        raise ValueError(message)
    with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310
        body: bytes = response.read()
    return body


def line_of(text: str, pattern: str) -> int:
    """Find the first line holding a piece of text.

    Args:
        text: The file's contents.
        pattern: The text to look for.

    Returns:
        The 1-based line, or 1 when the text is absent.

    """
    index = text.find(pattern)
    return 1 if index < 0 else text.count("\n", 0, index) + 1


def strip_json_comments(text: str) -> str:
    """Remove comments and trailing commas so JSONC parses as JSON.

    Args:
        text: A tsconfig or pyrightconfig file.

    Returns:
        The text as strict JSON.

    """
    pieces: list[str] = []
    cursor = 0
    for comment in javascript_comments(text):
        pieces.append(text[cursor : comment.offset])
        pieces.append("\n" * comment.text.count("\n"))
        cursor = comment.stop
    pieces.append(text[cursor:])
    return JSON_TRAILING_COMMA.sub(r"\1", "".join(pieces))


def load_jsonc(text: str) -> dict[str, object] | None:
    """Parse a JSON-with-comments object.

    Args:
        text: The file's contents.

    Returns:
        The object, or None when the file is not a JSON object.

    """
    try:
        document: object = json.loads(strip_json_comments(text))
    except json.JSONDecodeError:
        return None
    return as_table(document)


def as_table(value: object) -> dict[str, object] | None:
    """Narrow a parsed value to a string-keyed table.

    Args:
        value: A value from a TOML or JSON document.

    Returns:
        The table, or None when the value is not one.

    """
    if not isinstance(value, dict):
        return None
    table: dict[str, object] = {}
    for key, item in value.items():
        table[str(key)] = item
    return table


def strings(value: object) -> list[str]:
    """Narrow a parsed value to a list of strings, dropping anything else.

    Args:
        value: A value from a TOML or JSON document.

    Returns:
        The strings in the value when it is a list, a one-item list for a string,
        and an empty list otherwise.

    """
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


def resolves_to_vendored(config: PurePosixPath, target: str, name: str) -> bool:
    """Tell whether a config's `extend`/`extends` points at a vendored preset.

    Args:
        config: The config file, relative to the repository root.
        target: The `extend` or `extends` value, relative to the config's directory.
        name: The preset file name.

    Returns:
        True when the path resolves to `<dir>/.webbpulse/<name>`.

    """
    resolved = PurePosixPath(posixpath.normpath(str(config.parent / target)))
    return resolved.name == name and resolved.parent.name == VENDOR_DIRECTORY


@dataclass(frozen=True)
class RuffTables:
    """The parts of one ruff config the floor rule inspects.

    Attributes:
        top: The top-level ruff table, where `extend` lives.
        lint: The `lint` table, or the top table for the legacy flat layout.

    """

    top: dict[str, object]
    lint: dict[str, object]


def ruff_tables(path: PurePosixPath, document: dict[str, object]) -> RuffTables | None:
    """Pick the ruff tables out of a pyproject.toml or ruff.toml document.

    Args:
        path: The config file.
        document: The parsed TOML.

    Returns:
        The tables, or None when a pyproject.toml has no `[tool.ruff]`.

    """
    if path.name == "pyproject.toml":
        tool = as_table(document.get("tool")) or {}
        top = as_table(tool.get("ruff"))
        if top is None:
            return None
    else:
        top = document
    return RuffTables(top=top, lint=as_table(top.get("lint")) or {})


def ruff_ignores(tables: RuffTables) -> tuple[set[str], set[tuple[str, str]]]:
    """Collect the codes a ruff config ignores, globally and per file.

    Args:
        tables: The config's ruff tables.

    Returns:
        The globally ignored codes and the (glob, code) per-file ignores.

    """
    ignored: set[str] = set()
    per_file: set[tuple[str, str]] = set()
    for table in (tables.top, tables.lint):
        for key in RUFF_IGNORE_KEYS:
            ignored.update(strings(table.get(key)))
        for key in RUFF_PER_FILE_KEYS:
            for glob, codes in (as_table(table.get(key)) or {}).items():
                per_file.update((glob, code) for code in strings(codes))
    return ignored, per_file


def ruff_preset_ignores(
    canonical: bytes | None,
) -> tuple[set[str], set[tuple[str, str]]]:
    """Collect the ignores the published ruff preset already carries.

    Args:
        canonical: The published preset, or None when it could not be fetched.

    Returns:
        The preset's global and per-file ignores.

    """
    if canonical is None:
        return set(), set()
    try:
        document = tomllib.loads(canonical.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return set(), set()
    return ruff_ignores(
        RuffTables(top=document, lint=as_table(document.get("lint")) or {})
    )


def ruff_findings(
    path: PurePosixPath, text: str, tables: RuffTables, canonical: bytes | None
) -> Iterator[FloorFinding]:
    """Check one ruff config against the floor.

    Args:
        path: The config file.
        text: Its contents, for line numbers.
        tables: Its ruff tables.
        canonical: The published ruff preset, for the ignores it already has.

    Yields:
        Each way the config drops below the preset.

    """
    where = str(path)
    extend = tables.top.get("extend")
    if not isinstance(extend, str) or not resolves_to_vendored(
        path, extend, RUFF_PRESET
    ):
        yield FloorFinding(
            where,
            line_of(text, "extend") if isinstance(extend, str) else 1,
            f'ruff must `extend = "{VENDOR_DIRECTORY}/{RUFF_PRESET}"`, the vendored '
            "WebbPulse preset",
        )
    for table in (tables.top, tables.lint):
        if "select" in table:
            yield FloorFinding(
                where,
                line_of(text, "select"),
                "ruff sets `select`, which replaces the preset's selection; use "
                "`extend-select` to add rules",
            )
    preset_ignored, preset_per_file = ruff_preset_ignores(canonical)
    ignored, per_file = ruff_ignores(tables)
    for code in sorted(ignored - preset_ignored):
        yield FloorFinding(
            where,
            line_of(text, f'"{code}"'),
            f"ruff ignores {code} beyond the preset",
        )
    for glob, code in sorted(per_file - preset_per_file):
        yield FloorFinding(
            where,
            line_of(text, glob),
            f"ruff per-file-ignores {glob} ignores {code} beyond the preset",
        )


def pyright_findings(
    path: PurePosixPath,
    text: str,
    table: dict[str, object],
    canonical: bytes | None,
) -> Iterator[FloorFinding]:
    """Check one pyright config against the floor.

    Args:
        path: The pyrightconfig.json or pyproject.toml.
        text: Its contents, for line numbers.
        table: The pyright settings.
        canonical: The published pyright preset, for the settings it already has.

    Yields:
        Each way the config drops below the preset.

    """
    where = str(path)
    extends = table.get("extends")
    if not isinstance(extends, str) or not resolves_to_vendored(
        path, extends, PYRIGHT_PRESET
    ):
        yield FloorFinding(
            where,
            line_of(text, "extends") if isinstance(extends, str) else 1,
            f'pyright must extend "{VENDOR_DIRECTORY}/{PYRIGHT_PRESET}", the vendored '
            "WebbPulse preset",
        )
    mode = table.get("typeCheckingMode")
    if mode is not None and mode not in PYRIGHT_MODES:
        yield FloorFinding(
            where,
            line_of(text, "typeCheckingMode"),
            f"pyright typeCheckingMode {mode} is below standard",
        )
    preset = (
        load_jsonc(canonical.decode("utf-8", errors="replace")) if canonical else None
    )
    for key, value in table.items():
        if not key.startswith("report") or value not in PYRIGHT_DOWNGRADES:
            continue
        if preset is not None and preset.get(key) == value:
            continue
        yield FloorFinding(
            where,
            line_of(text, key),
            f"pyright turns {key} down to {json.dumps(value)} beyond the preset",
        )


def is_preset_source(path: PurePosixPath) -> bool:
    """Tell whether a file is one of the Python presets webbpulse-python publishes.

    Args:
        path: A file path relative to the repository root.

    Returns:
        True for the ruff and pyright presets at their published source path.

    """
    return path.parent == PRESET_SOURCE_DIRECTORY and path.name in {
        RUFF_PRESET,
        PYRIGHT_PRESET,
    }


class PythonFloor:
    """Checks the Python configs and vendored presets of a repository.

    Attributes:
        tree: The repository.
        version: The `[presets] python` version, or None when unset.
        fetch: Downloads a published preset.

    """

    def __init__(self, tree: Tree, version: str | None, fetch: Fetch) -> None:
        """Prepare to check a repository.

        Args:
            tree: The repository.
            version: The `[presets] python` version, or None when unset.
            fetch: Downloads a published preset.

        """
        self.tree = tree
        self.version = version
        self.fetch = fetch
        self.cache: dict[str, bytes | None] = {}
        self.fetch_errors: dict[str, str] = {}

    def canonical(self, name: str) -> bytes | None:
        """Download a published preset once.

        Args:
            name: The preset file name.

        Returns:
            Its bytes, or None when no version is set or the download failed.

        """
        if self.version is None:
            return None
        if name not in self.cache:
            url = PYTHON_PRESET_URL.format(version=self.version, name=name)
            try:
                self.cache[name] = self.fetch(url)
            except (OSError, ValueError) as error:
                self.cache[name] = None
                self.fetch_errors[name] = f"could not download {url}: {error}"
        return self.cache[name]

    def configs(self) -> Iterator[tuple[PurePosixPath, str]]:
        """List the repository's own Python tool configs, presets excluded.

        Vendored presets are checked byte for byte instead, and the preset sources
        webbpulse-python publishes are the floor itself rather than configs above it.

        Yields:
            Each config path with its contents.

        """
        for path in sorted(self.tree.files):
            if VENDOR_DIRECTORY in path.parts[:-1] or is_preset_source(path):
                continue
            if path.name in {
                "pyproject.toml",
                "ruff.toml",
                ".ruff.toml",
                PYRIGHT_PRESET,
            }:
                yield path, self.tree.read(path)

    def findings(self, standards_path: str) -> Iterator[FloorFinding]:
        """Check every Python config and vendored preset.

        Args:
            standards_path: The standards file, where a missing version is reported.

        Yields:
            Each way the repository drops below the Python presets.

        """
        configured = False
        for path, text in self.configs():
            configures, findings = self.config_findings(path, text)
            configured = configured or configures
            yield from findings
        vendored = [
            path
            for path in sorted(self.tree.files)
            if path.parent.name == VENDOR_DIRECTORY
            and path.name in {RUFF_PRESET, PYRIGHT_PRESET}
        ]
        if (configured or vendored) and self.version is None:
            yield FloorFinding(
                standards_path,
                1,
                "set `[presets] python` to the webbpulse-python version whose presets "
                f"are vendored under {VENDOR_DIRECTORY}/",
            )
            return
        for path in vendored:
            canonical = self.canonical(path.name)
            if canonical is None:
                yield FloorFinding(
                    str(path), 1, self.fetch_errors.get(path.name, "preset unavailable")
                )
            elif (self.tree.root / path).read_bytes() != canonical:
                yield FloorFinding(
                    str(path),
                    1,
                    f"{path} differs from the webbpulse-python v{self.version} preset; "
                    "re-vendor it byte for byte",
                )

    def config_findings(
        self, path: PurePosixPath, text: str
    ) -> tuple[bool, list[FloorFinding]]:
        """Check one Python config file.

        Args:
            path: The config file.
            text: Its contents.

        Returns:
            Whether the file configures ruff or pyright, and its findings.

        """
        if path.name == PYRIGHT_PRESET:
            table = load_jsonc(text)
            if table is None:
                return True, [
                    FloorFinding(str(path), 1, "pyrightconfig.json is not valid JSON")
                ]
            return True, list(
                pyright_findings(path, text, table, self.canonical(PYRIGHT_PRESET))
            )
        try:
            document = tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            return True, [
                FloorFinding(str(path), 1, f"{path.name} is not valid TOML: {error}")
            ]
        findings: list[FloorFinding] = []
        tables = ruff_tables(path, document)
        if tables is not None:
            findings.extend(
                ruff_findings(path, text, tables, self.canonical(RUFF_PRESET))
            )
        tool = as_table(document.get("tool")) or {}
        pyright = (
            as_table(tool.get("pyright")) if path.name == "pyproject.toml" else None
        )
        if pyright is not None:
            findings.extend(
                pyright_findings(path, text, pyright, self.canonical(PYRIGHT_PRESET))
            )
        return tables is not None or pyright is not None, findings


def eslint_findings(tree: Tree) -> Iterator[FloorFinding]:
    """Check every ESLint flat config and every script that runs ESLint.

    Args:
        tree: The repository.

    Yields:
        Each config that skips the shared config or turns a rule off, and each
        ESLint script without `--max-warnings 0`.

    """
    for path in sorted(tree.files):
        if ESLINT_CONFIG_NAME.fullmatch(path.name):
            text = tree.read(path)
            code = strip_json_comments(text)
            specifiers = {match.group(2) for match in IMPORT_SPECIFIER.finditer(code)}
            if not specifiers & ESLINT_CONFIGS:
                yield FloorFinding(
                    str(path),
                    1,
                    "the ESLint config must import @webbpulse/eslint-config or "
                    "@webbpulse/eslint-config/react",
                )
            for match in RULE_OFF.finditer(code):
                rule = match.group(2) or match.group(4)
                yield FloorFinding(
                    str(path),
                    code.count("\n", 0, match.start()) + 1,
                    f"eslint turns {rule} off beyond the preset",
                )
        elif path.name == "package.json":
            yield from package_script_findings(path, tree.read(path))


def package_script_findings(path: PurePosixPath, text: str) -> Iterator[FloorFinding]:
    """Check that every package.json script running ESLint fails on warnings.

    Args:
        path: The package.json.
        text: Its contents.

    Yields:
        Each ESLint script without `--max-warnings 0`.

    """
    try:
        document = as_table(json.loads(text)) or {}
    except json.JSONDecodeError:
        return
    for name, script in (as_table(document.get("scripts")) or {}).items():
        if (
            isinstance(script, str)
            and ESLINT_COMMAND.search(script)
            and not MAX_WARNINGS_ZERO.search(script)
        ):
            yield FloorFinding(
                str(path),
                line_of(text, f'"{name}"'),
                f"the {name} script runs ESLint without --max-warnings 0",
            )


def tsconfig_findings(tree: Tree) -> Iterator[FloorFinding]:
    """Check that every type-checking tsconfig extends a shared tsconfig.

    A solution-style tsconfig with `"files": []` type-checks nothing and is skipped.

    Args:
        tree: The repository.

    Yields:
        Each tsconfig that reaches no shared tsconfig or turns a strict flag off.

    """
    for path in sorted(tree.files):
        if not (path.name.startswith("tsconfig") and path.suffix == ".json"):
            continue
        document = load_jsonc(tree.read(path))
        if document is None:
            yield FloorFinding(str(path), 1, f"{path.name} is not valid JSON")
            continue
        if document.get("files") == []:
            continue
        reached, loosened = walk_tsconfig(tree, path, set())
        if not reached:
            yield FloorFinding(
                str(path),
                1,
                f"{path.name} must extend one of "
                f"{', '.join(sorted(TSCONFIG_PRESETS))}, directly or through a local "
                "tsconfig",
            )
        for owner, flag in loosened:
            yield FloorFinding(
                str(owner),
                line_of(tree.read(owner), flag),
                f"tsconfig turns {flag} off beyond the preset",
            )


def walk_tsconfig(
    tree: Tree, path: PurePosixPath, seen: set[PurePosixPath]
) -> tuple[bool, list[tuple[PurePosixPath, str]]]:
    """Follow a tsconfig's local `extends` chain.

    Args:
        tree: The repository.
        path: The tsconfig to start from.
        seen: The tsconfigs already visited, to stop on a cycle.

    Returns:
        Whether the chain reaches a shared tsconfig, and every (file, flag) in the
        chain that turns a strict flag off.

    """
    if path in seen or path not in tree.files:
        return False, []
    seen.add(path)
    document = load_jsonc(tree.read(path)) or {}
    options = as_table(document.get("compilerOptions")) or {}
    loosened = [(path, flag) for flag in STRICT_FLAGS if options.get(flag) is False]
    reached = False
    for parent in strings(document.get("extends")):
        normalised = parent if parent.endswith(".json") else f"{parent}.json"
        if normalised in TSCONFIG_PRESETS:
            reached = True
        elif parent.startswith("."):
            local = PurePosixPath(posixpath.normpath(str(path.parent / normalised)))
            parent_reached, parent_loosened = walk_tsconfig(tree, local, seen)
            reached = reached or parent_reached
            loosened.extend(parent_loosened)
    return reached, loosened


def enabled_blocks(text: str) -> dict[tuple[str, str], tuple[bool | None, int]]:
    """Read the `rule` and `plugin` blocks of a tflint config.

    Args:
        text: The config's contents.

    Returns:
        For each (kind, name), its `enabled` value (None when unset) and its line.

    """
    blocks: dict[tuple[str, str], tuple[bool | None, int]] = {}
    current: tuple[str, str] | None = None
    depth = 0
    for number, line in enumerate(text.split("\n"), start=1):
        header = HCL_BLOCK.match(line)
        if header is not None and depth == 0:
            current = (header.group(1), header.group(2))
            blocks[current] = (None, number)
        enabled = HCL_ENABLED.match(line)
        if enabled is not None and current is not None and depth == 1:
            blocks[current] = (enabled.group(1) == "true", blocks[current][1])
        depth += line.count("{") - line.count("}")
        if depth <= 0:
            depth = 0
            current = None
    return blocks


def tflint_findings(tree: Tree, preset: Path | None) -> Iterator[FloorFinding]:
    """Check that no `.tflint.hcl` disables what the preset enables.

    Args:
        tree: The repository.
        preset: The preset `templates/tflint.hcl`, or None to skip the check.

    Yields:
        Each disabled preset rule or plugin, and each `disabled_by_default = true`.

    """
    if preset is None or not preset.is_file():
        return
    required = {
        key
        for key, (enabled, _) in enabled_blocks(
            preset.read_text(encoding="utf-8")
        ).items()
        if enabled
    }
    for path in sorted(tree.files):
        if path.name != ".tflint.hcl":
            continue
        text = tree.read(path)
        for (kind, name), (enabled, line) in enabled_blocks(text).items():
            if enabled is False and (kind, name) in required:
                yield FloorFinding(
                    str(path),
                    line,
                    f"tflint disables the {kind} {name}, which the preset enables",
                )
        for number, line in enumerate(text.split("\n"), start=1):
            if DISABLED_BY_DEFAULT.match(line):
                yield FloorFinding(
                    str(path),
                    number,
                    "tflint sets disabled_by_default, which drops every preset rule",
                )


def floor_findings(
    tree: Tree,
    python_version: str | None,
    standards_path: str,
    tflint_preset: Path | None,
    fetch: Fetch,
) -> list[FloorFinding]:
    """Run every floor check.

    Args:
        tree: The repository.
        python_version: The `[presets] python` version, or None when unset.
        standards_path: The standards file, where a missing version is reported.
        tflint_preset: The preset `templates/tflint.hcl`, or None to skip Terraform.
        fetch: Downloads a published Python preset.

    Returns:
        Every floor finding.

    """
    findings = list(PythonFloor(tree, python_version, fetch).findings(standards_path))
    findings.extend(eslint_findings(tree))
    findings.extend(tsconfig_findings(tree))
    findings.extend(tflint_findings(tree, tflint_preset))
    return findings


def preset_table(document: Mapping[str, object]) -> str | None:
    """Read the `[presets] python` version from the standards file.

    Args:
        document: The parsed standards file.

    Returns:
        The version, or None when unset.

    """
    presets = as_table(document.get("presets")) or {}
    version = presets.get("python")
    return version if isinstance(version, str) else None
