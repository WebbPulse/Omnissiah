"""Tests for holding a manifest against a repository's files and a tracker's IDs."""

from typing import Final

import pytest

from omnissiah.core.manifest import TrackerScopeKind, parse_manifest
from omnissiah.core.manifest_checks import (
    ownership_problems,
    shared_glob_problems,
    unknown_tracker_problems,
)

REPO: Final = "WebbPulse/web"
MANIFEST: Final = parse_manifest("""\
version: 1
scopes:
  - id: web
    tracker: {kind: project, id: WEB}
    repos:
      - repo: WebbPulse/web
        paths: ["src/**", "package.json"]
    checks: []
    model: claude-opus-5-5
  - id: ui
    tracker: {kind: initiative, id: PLATFORM}
    repos:
      - repo: WebbPulse/web
        paths: ["src/ui/**"]
    checks: []
    model: claude-opus-5-5
  - id: docs
    tracker: {kind: project, id: DOCS}
    repos:
      - repo: WebbPulse/web
        paths: ["docs/**"]
    checks: []
    model: claude-opus-5-5
""")
SHARED: Final = parse_manifest("""\
version: 1
scopes:
  - id: one
    tracker: {kind: project, id: ONE}
    repos:
      - repo: WebbPulse/web
        paths: ["src/**", "README.md"]
    checks: []
    model: claude-opus-5-5
  - id: two
    tracker: {kind: project, id: TWO}
    repos:
      - repo: webbpulse/WEB
        paths: ["src/**"]
      - repo: WebbPulse/other
        paths: ["README.md"]
    checks: []
    model: claude-opus-5-5
""")


def test_distinct_globs_are_not_shared() -> None:
    """Nested globs in different scopes are ownership by specificity, not a clash."""
    assert shared_glob_problems(MANIFEST) == []


def test_the_same_glob_in_two_scopes_is_reported_once() -> None:
    """A glob two scopes claim in one repository, in any letter case, is one problem."""
    assert shared_glob_problems(SHARED) == [
        "webbpulse/web: 'src/**' is claimed by several scopes: one, two"
    ]


def test_every_file_with_an_owner_passes() -> None:
    """Every listed file resolving to one scope is no problem."""
    paths = ["src/app.ts", "src/ui/button.tsx", "./docs/index.md", "package.json", "", "  "]
    assert ownership_problems(MANIFEST, REPO, paths) == []


def test_unowned_files_are_listed_once_each_in_path_order() -> None:
    """Files no glob matches are reported, normalized and deduplicated."""
    paths = ["README.md", "src/app.ts", "/README.md", ".github/workflows/ci.yml"]
    assert ownership_problems(MANIFEST, REPO, paths) == [
        f"{REPO}: .github/workflows/ci.yml has no owner",
        f"{REPO}: README.md has no owner",
    ]


def test_co_owned_files_are_reported_unless_allowed() -> None:
    """A file several scopes own is a problem unless co-ownership is allowed."""
    assert ownership_problems(SHARED, REPO, ["src/a.py"]) == [
        f"{REPO}: src/a.py is co-owned by one, two"
    ]
    assert ownership_problems(SHARED, REPO, ["src/a.py"], allow_co_owned=True) == []


def test_a_repository_no_scope_lists_is_one_problem() -> None:
    """Files of an unknown repository give one line, not one per file."""
    assert ownership_problems(MANIFEST, "WebbPulse/elsewhere", ["a", "b"]) == [
        "WebbPulse/elsewhere: no scope lists this repository"
    ]


TRACKER_CASES: Final[list[tuple[dict[TrackerScopeKind, frozenset[str]], list[str]]]] = [
    ({}, []),
    (
        {TrackerScopeKind.PROJECT: frozenset({"WEB", "DOCS"})},
        [],
    ),
    (
        {TrackerScopeKind.PROJECT: frozenset({"WEB"})},
        ["docs: tracker project 'DOCS' is not a known project"],
    ),
    (
        {
            TrackerScopeKind.PROJECT: frozenset({"web", "DOCS"}),
            TrackerScopeKind.INITIATIVE: frozenset(),
        },
        [
            "web: tracker project 'WEB' is not a known project",
            "ui: tracker initiative 'PLATFORM' is not a known initiative",
        ],
    ),
]


@pytest.mark.parametrize(("known", "expected"), TRACKER_CASES)
def test_unknown_tracker_ids_are_reported_per_checked_kind(
    known: dict[TrackerScopeKind, frozenset[str]], expected: list[str]
) -> None:
    """Only the kinds given are checked, and IDs match exactly."""
    assert unknown_tracker_problems(MANIFEST, known) == expected
