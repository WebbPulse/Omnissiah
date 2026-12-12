"""Tests for the ownership config: areas, routing, overlap validation and write rights."""

from pathlib import Path

import pytest

from omnissiah.core.manifest import (
    Autonomy,
    Manifest,
    Model,
    RepoRule,
    Scope,
    TrackerScope,
    TrackerScopeKind,
)
from omnissiah.core.ownership import (
    SME_WRITE_REFUSED,
    OwnershipError,
    Principal,
    PrincipalKind,
    WriteRefusedError,
    authorize_write,
    globs_overlap,
    parse_ownership,
)

EXAMPLE = (
    Path(__file__).resolve().parents[1] / "examples" / "ownership" / "webbpulse-areas.example.yaml"
)

PLATFORM = """
version: 1
owner: alice
writers: [bob]
areas:
  - id: platform
    teams: [PLAT]
    scopes: [modules, python-lib]
    default_scope: modules
    repos:
      - repo: example/modules
        paths: ["**"]
      - repo: example/python-lib
        paths: ["**"]
        scope: python-lib
      - repo: example/shared
        paths: ["infra/**"]
  - id: product
    teams: [PROD]
    scopes: [product]
    default_scope: product
    repos:
      - repo: example/shared
        paths: ["app/**"]
"""


def _scope(scope_id: str, project: str) -> Scope:
    """Build a manifest scope reporting to one tracker project."""
    return Scope(
        id=scope_id,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, project),
        repos=(RepoRule(repo="example/x", paths=("**",)),),
        checks=(),
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
    )


MANIFEST = Manifest(
    version=1,
    scopes=(
        _scope("modules", "proj-modules"),
        _scope("python-lib", "proj-python"),
        _scope("product", "proj-product"),
    ),
)


def test_example_config_parses_with_a_multi_repo_area() -> None:
    """Example config parses with a multi repo area."""
    config = parse_ownership(EXAMPLE.read_text(encoding="utf-8"))
    platform = config.area_of_team("PLAT")
    assert platform is not None
    assert len(platform.repos) > 1
    assert config.owners_of("WebbPulse/webbpulse-python", "src/x.py") == {"platform-libraries"}
    grant = config.tools.grant(["omnissiah"])
    assert "webbpulse-gh" in grant.binaries
    assert [server.name for server in grant.mcp_servers] == ["browser"]
    assert all(ref.kind.value == "command" for ref in grant.secrets.values())


def test_routes_a_ticket_in_an_area_project_to_that_scope() -> None:
    """Routes a ticket in an area project to that scope."""
    config = parse_ownership(PLATFORM, MANIFEST)
    assert config.route_issue("PLAT", "proj-python", MANIFEST) == "python-lib"


def test_routes_a_loose_team_ticket_to_the_area_default_scope() -> None:
    """Routes a loose team ticket to the area default scope."""
    config = parse_ownership(PLATFORM, MANIFEST)
    assert config.route_issue("PLAT", None, MANIFEST) == "modules"
    assert config.route_issue("plat", "unknown-project", MANIFEST) == "modules"


def test_a_team_no_area_owns_routes_nowhere() -> None:
    """A team no area owns routes nowhere."""
    config = parse_ownership(PLATFORM, MANIFEST)
    assert config.route_issue("OTHER", None, MANIFEST) is None


def test_routes_a_path_by_repo_rule_scope() -> None:
    """Routes a path by repo rule scope."""
    config = parse_ownership(PLATFORM)
    assert config.owners_of("example/modules", "main.tf") == {"modules"}
    assert config.owners_of("Example/Python-Lib", "./src/a.py") == {"python-lib"}
    assert config.owners_of("example/shared", "app/index.ts") == {"product"}
    assert config.owners_of("example/shared", "infra/main.tf") == {"modules"}
    assert config.owners_of("example/shared", "README.md") == frozenset()


def test_routes_a_ticket_in_a_derived_project_to_the_derived_scope() -> None:
    """A project a team area scope derived routes its tickets to the derived scope."""
    team = Scope(
        id="modules",
        tracker=TrackerScope(TrackerScopeKind.TEAM, "PLAT"),
        repos=(RepoRule(repo="example/x", paths=("**",)),),
        checks=(),
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
    )
    derived = Scope(
        id="modules--proj-new",
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "proj-new"),
        repos=team.repos,
        checks=(),
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        derived_from="modules",
    )
    manifest = Manifest(
        version=1,
        scopes=(team, derived, _scope("python-lib", "proj-python"), MANIFEST.scopes[2]),
    )
    config = parse_ownership(PLATFORM, manifest)
    assert config.route_issue("PLAT", "proj-new", manifest) == "modules--proj-new"
    assert config.route_issue("PLAT", "proj-python", manifest) == "python-lib"
    assert config.route_issue("PLAT", None, manifest) == "modules"


TEAM_AREA = """
version: 1
owner: alice
areas:
  - id: platform
    teams: [PLAT]
    scopes: [modules, modules--proj-new, modules--proj-later]
    default_scope: modules
    repos:
      - repo: example/modules
        paths: ["**"]
      - repo: example/modules
        paths: ["billing/**"]
        scope: modules--proj-new
"""


def _team_manifest() -> Manifest:
    """Build a manifest with a PLAT team scope and one project scope derived from it."""
    team = Scope(
        id="modules",
        tracker=TrackerScope(TrackerScopeKind.TEAM, "PLAT"),
        repos=(RepoRule(repo="example/modules", paths=("**",)),),
        checks=(),
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
    )
    derived = Scope(
        id="modules--proj-new",
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "proj-new"),
        repos=team.repos,
        checks=(),
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        derived_from="modules",
    )
    return Manifest(version=1, scopes=(team, derived))


def test_an_area_may_name_project_scopes_a_team_scope_derives() -> None:
    """Derived ids pass the manifest check whether or not that project is covered now."""
    manifest = _team_manifest()
    config = parse_ownership(TEAM_AREA, manifest)
    assert config.owners_of("example/modules", "billing/a.py") == {"modules--proj-new"}
    assert config.owners_of("example/modules", "main.tf") == {"modules"}
    assert config.route_issue("PLAT", "proj-new", manifest) == "modules--proj-new"
    base = Manifest(version=1, scopes=manifest.scopes[:1])
    assert parse_ownership(TEAM_AREA, base).area_of_team("PLAT") is not None


def test_an_area_may_not_name_a_scope_no_team_scope_derives() -> None:
    """An id with a derived shape but no team scope behind it is still unknown."""
    text = TEAM_AREA.replace("modules--proj-later", "other--proj-later")
    with pytest.raises(OwnershipError, match="other--proj-later"):
        parse_ownership(text, _team_manifest())
    with pytest.raises(OwnershipError, match="modules--proj-later"):
        parse_ownership(TEAM_AREA, MANIFEST)


def test_path_owners_is_the_union_over_the_changed_paths() -> None:
    """Path owners is the union of each changed path's owners."""
    config = parse_ownership(PLATFORM)
    assert config.path_owners("example/shared", ["app/a.ts", "infra/b.tf", "README.md"]) == {
        "product",
        "modules",
    }
    assert config.path_owners("example/shared", ["README.md"]) == frozenset()
    assert config.path_owners("example/shared", []) == frozenset()


def test_overlapping_paths_across_areas_are_refused_with_a_clear_error() -> None:
    """Overlapping paths across areas are refused with a clear error."""
    text = PLATFORM.replace('paths: ["app/**"]', 'paths: ["**/*.ts"]').replace(
        'paths: ["infra/**"]', 'paths: ["app/**"]'
    )
    with pytest.raises(OwnershipError) as raised:
        parse_ownership(text)
    (problem,) = raised.value.problems
    assert "example/shared" in problem
    assert "'platform'" in problem
    assert "'product'" in problem
    assert "shared: true" in problem


def test_overlap_is_allowed_when_both_rules_are_shared() -> None:
    """Overlap is allowed when both rules are shared."""
    text = PLATFORM.replace('paths: ["infra/**"]', 'paths: ["**"]\n        shared: true').replace(
        'paths: ["app/**"]', 'paths: ["app/**"]\n        shared: true'
    )
    config = parse_ownership(text)
    assert config.owners_of("example/shared", "app/a.ts") == {"product"}


def test_overlap_marked_shared_on_one_side_only_is_refused() -> None:
    """Overlap marked shared on one side only is refused."""
    text = PLATFORM.replace('paths: ["infra/**"]', 'paths: ["**"]\n        shared: true')
    with pytest.raises(OwnershipError):
        parse_ownership(text)


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("**", "src/**", True),
        ("docs/**", "src/**", False),
        ("**/*.md", "docs/**", True),
        ("*.md", "docs/**", False),
        ("src/*.py", "src/a?.py", True),
        ("src/*.py", "src/*.ts", False),
        ("a/b", "a/b", True),
        ("a/b", "a/c", False),
    ],
)
def test_globs_overlap(first: str, second: str, *, expected: bool) -> None:
    """Globs overlap."""
    assert globs_overlap(first, second) is expected
    assert globs_overlap(second, first) is expected


def test_rejects_a_default_scope_outside_the_area_and_a_team_in_two_areas() -> None:
    """Rejects a default scope outside the area and a team in two areas."""
    text = PLATFORM.replace("default_scope: product", "default_scope: modules").replace(
        "teams: [PROD]", "teams: [PLAT]"
    )
    with pytest.raises(OwnershipError) as raised:
        parse_ownership(text)
    problems = " ".join(raised.value.problems)
    assert "default_scope" in problems
    assert "already owned by area 'platform'" in problems


def test_rejects_area_scopes_the_manifest_lacks() -> None:
    """Rejects area scopes the manifest lacks."""
    manifest = Manifest(version=1, scopes=(_scope("modules", "proj-modules"),))
    with pytest.raises(OwnershipError) as raised:
        parse_ownership(PLATFORM, manifest)
    assert any("'python-lib' is not a scope in the manifest" in p for p in raised.value.problems)


def test_schema_errors_name_their_location() -> None:
    """Schema errors name their location."""
    with pytest.raises(OwnershipError) as raised:
        parse_ownership("version: 1\nowner: alice\nareas:\n  - id: x\n    teams: []\n")
    assert any(problem.startswith("areas[0]") for problem in raised.value.problems)


def test_an_sme_can_never_write_even_when_listed_as_a_writer() -> None:
    """An SME can never write even when listed as a writer."""
    current = parse_ownership(PLATFORM)
    proposed = parse_ownership(
        PLATFORM.replace("default_scope: modules", "default_scope: python-lib")
    )
    for name in ("alice", "bob", "project-PLAT"):
        with pytest.raises(WriteRefusedError, match="SME cannot write"):
            authorize_write(current, proposed, Principal(name, PrincipalKind.AGENT))
    assert "file a ticket" in SME_WRITE_REFUSED


def test_owner_and_designated_writers_may_write() -> None:
    """Owner and designated writers may write."""
    current = parse_ownership(PLATFORM)
    authorize_write(current, current, Principal("alice", PrincipalKind.PERSON))
    authorize_write(current, current, Principal("bob", PrincipalKind.PERSON))


def test_others_may_not_write() -> None:
    """Others may not write."""
    current = parse_ownership(PLATFORM)
    with pytest.raises(WriteRefusedError, match="neither the owner"):
        authorize_write(current, current, Principal("mallory", PrincipalKind.PERSON))


def test_only_the_owner_changes_who_writes() -> None:
    """Only the owner changes who writes."""
    current = parse_ownership(PLATFORM)
    widened = parse_ownership(PLATFORM.replace("writers: [bob]", "writers: [bob, carol]"))
    with pytest.raises(WriteRefusedError, match="only the owner"):
        authorize_write(current, widened, Principal("bob", PrincipalKind.PERSON))
    authorize_write(current, widened, Principal("alice", PrincipalKind.PERSON))


def test_the_first_write_must_name_its_writer_as_owner() -> None:
    """The first write must name its writer as owner."""
    proposed = parse_ownership(PLATFORM)
    authorize_write(None, proposed, Principal("alice", PrincipalKind.PERSON))
    with pytest.raises(WriteRefusedError, match="as owner"):
        authorize_write(None, proposed, Principal("bob", PrincipalKind.PERSON))
