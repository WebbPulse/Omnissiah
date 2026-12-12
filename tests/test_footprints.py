"""Tests for project footprints: linked issue keys, learning, and routing by overlap."""

import pytest

from omnissiah.core.footprints import (
    Change,
    change_owners,
    footprint_overlap,
    footprint_winner,
    known_team_issue_keys,
    known_teams,
    learn_footprint,
    linked_issue_keys,
    linked_scopes,
)
from omnissiah.core.manifest import (
    Autonomy,
    Manifest,
    Model,
    RepoRule,
    Scope,
    TrackerScope,
    TrackerScopeKind,
)
from omnissiah.core.models import Issue, IssueKey, Status, StatusCategory
from omnissiah.core.ownership import parse_ownership
from tests.fakes import InMemoryFootprintStore

pytestmark = pytest.mark.anyio

REPO = "example/modules"
SHARED = "example/shared"
CONFIG = parse_ownership(
    """
version: 1
owner: alice
areas:
  - id: platform
    teams: [PLAT]
    repos:
      - repo: example/modules
      - repo: example/shared
        paths: ["infra/**"]
  - id: product
    teams: [PROD]
    repos:
      - repo: example/shared
        paths: ["app/**"]
"""
)


def _scope(
    scope_id: str,
    kind: TrackerScopeKind,
    tracker_id: str,
    derived_from: str | None = None,
) -> Scope:
    """Build a manifest scope reporting to one tracker team or project."""
    return Scope(
        id=scope_id,
        tracker=TrackerScope(kind, tracker_id),
        repos=(RepoRule(repo="example/x", paths=("**",)),),
        checks=(),
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        derived_from=derived_from,
    )


MANIFEST = Manifest(
    version=1,
    scopes=(
        _scope("plat", TrackerScopeKind.TEAM, "PLAT"),
        _scope("plat--auth", TrackerScopeKind.PROJECT, "proj-auth", "plat"),
        _scope("plat--billing", TrackerScopeKind.PROJECT, "proj-billing", "plat"),
        _scope("prod", TrackerScopeKind.TEAM, "PROD"),
        _scope("prod--shop", TrackerScopeKind.PROJECT, "proj-shop", "prod"),
    ),
)


def _issue(key: str, project_id: str | None = None) -> Issue:
    """Build an issue in a team, optionally in a project."""
    return Issue(
        key=IssueKey(key),
        title="Work",
        status=Status("In Progress", StatusCategory.STARTED),
        project_id=project_id,
    )


@pytest.mark.parametrize(
    ("title", "body", "head_ref", "expected"),
    [
        ("PLAT-12: fix login", "", "tw/x", ("PLAT-12",)),
        ("Fix login", "Fixes PLAT-12 and refs PROD-3.", "tw/x", ("PLAT-12", "PROD-3")),
        ("Fix login", "", "plat-12-fix-login", ("PLAT-12",)),
        ("Fix login", "", "tw/plat-12-fix-login", ("PLAT-12",)),
        ("PLAT-12 again PLAT-12", "", "plat-12-x", ("PLAT-12",)),
        ("Bump to UTF-0 and x-PLAT-1", "", "main", ()),
        ("Fix login", "", "feature-branch", ()),
    ],
)
def test_linked_issue_keys_come_from_the_title_body_and_branch(
    title: str, body: str, head_ref: str, expected: tuple[str, ...]
) -> None:
    """Issue keys are found in the title, body and branch, first mention first, once each."""
    assert linked_issue_keys(title, body, head_ref) == expected


def test_linked_issues_route_to_their_project_or_team_scope() -> None:
    """A project issue routes to its project scope, a loose one to its team, others nowhere."""
    issues = [_issue("PLAT-1", "proj-auth"), _issue("PROD-2"), _issue("MISC-3")]

    assert linked_scopes(CONFIG, MANIFEST, issues) == {"plat--auth", "prod"}


async def test_a_footprint_grows_over_two_linked_pull_requests() -> None:
    """Each linked pull request adds its paths to the project's footprint, keeping the old."""
    store = InMemoryFootprintStore()

    await learn_footprint(store, MANIFEST, REPO, ["src/auth/login.py"], {"plat--auth"})
    assert await store.footprints(REPO) == {"plat--auth": {"src/auth/login.py"}}

    second = ["./src/auth/login.py", "src/auth/token.py"]
    await learn_footprint(store, MANIFEST, "Example/Modules", second, {"plat--auth"})
    assert await store.footprints(REPO) == {
        "plat--auth": {"src/auth/login.py", "src/auth/token.py"}
    }


async def test_team_and_unknown_scopes_learn_no_footprint() -> None:
    """A team scope, a scope the manifest lacks, and an empty change teach nothing."""
    store = InMemoryFootprintStore()

    await learn_footprint(store, MANIFEST, REPO, ["src/x.py"], {"plat", "ghost"})
    await learn_footprint(store, MANIFEST, REPO, [], {"plat--auth"})

    assert await store.footprints(REPO) == {}


async def test_a_change_with_no_linked_issue_routes_by_footprint_overlap() -> None:
    """With no linked issue, the project whose footprint overlaps most works the change."""
    store = InMemoryFootprintStore()
    await learn_footprint(store, MANIFEST, REPO, ["src/auth/login.py"], {"plat--auth"})
    await learn_footprint(store, MANIFEST, REPO, ["src/auth/token.py"], {"plat--auth"})
    await learn_footprint(store, MANIFEST, REPO, ["src/billing/x.py"], {"plat--billing"})
    known = await store.footprints(REPO)

    paths = ["src/auth/login.py", "src/auth/token.py", "src/billing/x.py"]
    assert change_owners(CONFIG, MANIFEST, Change(REPO, paths), known) == {"plat--auth"}
    owners = change_owners(CONFIG, MANIFEST, Change(REPO, ["src/billing/x.py"]), known)
    assert owners == {"plat--billing"}


async def test_a_change_no_footprint_overlaps_goes_to_the_team_scope() -> None:
    """A change that overlaps no footprint, or ties two, goes to the area's team scope."""
    store = InMemoryFootprintStore()
    await learn_footprint(store, MANIFEST, REPO, ["src/auth/login.py"], {"plat--auth"})
    await learn_footprint(store, MANIFEST, REPO, ["src/billing/x.py"], {"plat--billing"})
    known = await store.footprints(REPO)

    assert change_owners(CONFIG, MANIFEST, Change(REPO, ["README.md"]), known) == {"plat"}
    tie = ["src/auth/login.py", "src/billing/x.py"]
    assert change_owners(CONFIG, MANIFEST, Change(REPO, tie), known) == {"plat"}


def test_a_linked_issue_beats_the_footprint() -> None:
    """A linked project inside the area wins over a footprint that overlaps more."""
    known = {"plat--auth": frozenset({"src/a.py", "src/b.py"})}
    paths = ["src/a.py", "src/b.py"]

    change = Change(REPO, paths, frozenset({"plat--billing"}))
    owners = change_owners(CONFIG, MANIFEST, change, known)
    assert owners == {"plat--billing"}


def test_a_link_outside_the_area_does_not_steer_it() -> None:
    """A linked scope from another area leaves the owning area to its footprint or team."""
    change = Change(REPO, ["src/a.py"], frozenset({"prod--shop"}))
    owners = change_owners(CONFIG, MANIFEST, change, {})

    assert owners == {"plat"}


def test_a_change_across_two_areas_routes_once_in_each() -> None:
    """Each area that owns a touched path routes the change to one of its own scopes."""
    known = {"prod--shop": frozenset({"app/cart.ts"})}
    paths = ["infra/main.tf", "app/cart.ts", "README.md"]

    owners = change_owners(CONFIG, MANIFEST, Change(SHARED, paths), known)
    assert owners == {"plat", "prod--shop"}
    assert change_owners(CONFIG, MANIFEST, Change(SHARED, ["README.md"]), known) == set()


def test_the_footprint_winner_needs_a_unique_positive_overlap() -> None:
    """The winner overlaps most, alone; no overlap or a tie picks no one."""
    auth, billing = MANIFEST.scopes[1], MANIFEST.scopes[2]
    known = {"plat--auth": frozenset({"a", "b"}), "plat--billing": frozenset({"b"})}

    assert footprint_winner([auth, billing], known, ["a", "b"]) == "plat--auth"
    assert footprint_winner([auth, billing], known, ["b"]) is None
    assert footprint_winner([auth, billing], known, ["c"]) is None
    assert footprint_winner([], known, ["a"]) is None


def test_a_same_directory_file_counts_below_an_exact_match() -> None:
    """A new file beside footprint paths overlaps, but less than a path in the footprint."""
    footprint = frozenset({"src/auth/login.py", "README.md"})

    assert footprint_overlap(footprint, ["src/auth/login.py"]) == 2
    assert footprint_overlap(footprint, ["src/auth/session.py"]) == 1
    assert footprint_overlap(footprint, ["src/auth/deep/x.py", "CHANGELOG.md"]) == 0


def test_the_footprint_winner_counts_new_files_in_known_directories() -> None:
    """A change of only new files goes to the project whose directory they land in."""
    auth, billing = MANIFEST.scopes[1], MANIFEST.scopes[2]
    known = {
        "plat--auth": frozenset({"src/auth/login.py"}),
        "plat--billing": frozenset({"src/billing/x.py", "src/auth/token.py"}),
    }

    assert footprint_winner([auth, billing], known, ["src/billing/new.py"]) == "plat--billing"
    exact = ["src/auth/login.py", "src/auth/new.py"]
    assert footprint_winner([auth, billing], known, exact) == "plat--auth"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Fix UTF-8 handling for PLAT-12", ("PLAT-12",)),
        ("Bump ISO-8601 parsing", ()),
        ("PLAT-3 and PROD-4", ("PLAT-3", "PROD-4")),
    ],
)
def test_linked_issue_keys_keep_only_known_teams(title: str, expected: tuple[str, ...]) -> None:
    """Keys whose prefix is no known tracker team, such as UTF-8, link nothing."""
    assert linked_issue_keys(title, "", "main", teams={"PLAT", "prod"}) == expected


def test_known_teams_come_from_team_scopes_and_area_teams() -> None:
    """The known teams are the manifest's team scopes and the config's area teams."""
    assert known_teams(CONFIG, MANIFEST) == {"PLAT", "PROD"}
    assert known_teams(None, MANIFEST) == {"PLAT", "PROD"}
    assert known_team_issue_keys(["UTF-8", "PLAT-1"], known_teams(None, MANIFEST)) == (
        "PLAT-1",
    )
