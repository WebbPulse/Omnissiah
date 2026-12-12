"""Tests for the ownership config: areas, routing, removed keys, overlaps and write rights."""

import json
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
    migrate_removed_keys,
    parse_ownership,
    removed_key_paths,
    schema_text,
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
    repos:
      - repo: example/modules
      - repo: example/python-lib
        paths: ["**"]
      - repo: example/shared
        paths: ["infra/**"]
  - id: product
    teams: [PROD]
    repos:
      - repo: example/shared
        paths: ["app/**"]
"""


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
        _scope("plat--modules", TrackerScopeKind.PROJECT, "proj-modules", "plat"),
        _scope("plat--python", TrackerScopeKind.PROJECT, "proj-python", "plat"),
        _scope("prod", TrackerScopeKind.TEAM, "PROD"),
        _scope("loose", TrackerScopeKind.PROJECT, "proj-loose"),
    ),
)


def test_example_config_parses_with_a_multi_repo_area() -> None:
    """Example config parses with a multi repo area."""
    config = parse_ownership(EXAMPLE.read_text(encoding="utf-8"))
    platform = config.area_of_team("PLAT")
    assert platform is not None
    assert len(platform.repos) > 1
    assert config.areas_of("WebbPulse/webbpulse-python", "src/x.py") == {"platform"}
    grant = config.tools.grant(["omnissiah"])
    assert "webbpulse-gh" in grant.binaries
    assert [server.name for server in grant.mcp_servers] == ["browser"]
    assert all(ref.kind.value == "command" for ref in grant.secrets.values())


@pytest.mark.parametrize(
    ("snippet", "named"),
    [
        ("    teams: [PLAT]\n", "areas[0].scopes"),
        ("    teams: [PLAT]\n", "areas[0].default_scope"),
        ("      - repo: example/modules\n", "areas[0].repos[0].scope"),
    ],
)
def test_a_config_holding_a_removed_key_is_refused_naming_it(snippet: str, named: str) -> None:
    """A config still holding scopes, default_scope or a rule scope is refused by name."""
    key = named.rsplit(".", 1)[1]
    indent = "        " if "repos" in named else "    "
    text = PLATFORM.replace(snippet, f"{snippet}{indent}{key}: plat\n", 1)
    with pytest.raises(OwnershipError) as raised:
        parse_ownership(text)
    (problem,) = raised.value.problems
    assert problem.startswith(f"{named}: removed")


def test_every_removed_key_is_named_alongside_other_problems() -> None:
    """Each removed key gets its own line, and other problems are still reported."""
    text = PLATFORM.replace(
        "    teams: [PLAT]\n",
        "    teams: [PLAT]\n    scopes: [plat]\n    default_scope: plat\n",
    ).replace("teams: [PROD]", "teams: [PLAT]")
    with pytest.raises(OwnershipError) as raised:
        parse_ownership(text)
    problems = raised.value.problems
    assert problems[0].startswith("areas[0].scopes: removed")
    assert problems[1].startswith("areas[0].default_scope: removed")
    assert any("already owned by area 'platform'" in line for line in problems)


def test_a_config_with_removed_keys_migrates_to_the_areas_only_shape() -> None:
    """Migration drops area scopes, default scopes and rule scopes and keeps the rest."""
    text = PLATFORM.replace(
        "    teams: [PLAT]\n",
        "    teams: [PLAT]\n    scopes: [plat]\n    default_scope: plat\n",
    ).replace(
        "      - repo: example/modules\n", "      - repo: example/modules\n        scope: plat\n"
    )

    migrated = migrate_removed_keys(text)

    assert migrated is not None
    assert removed_key_paths(migrated) == ()
    assert parse_ownership(migrated) == parse_ownership(PLATFORM)
    assert removed_key_paths(text) == (
        "areas[0].scopes",
        "areas[0].default_scope",
        "areas[0].repos[0].scope",
    )


def test_migration_leaves_current_and_otherwise_invalid_configs_alone() -> None:
    """A config with no removed keys, or still invalid without them, is not migrated."""
    clashing = PLATFORM.replace(
        "    teams: [PLAT]\n", "    teams: [PLAT]\n    scopes: [plat]\n"
    ).replace("teams: [PROD]", "teams: [PLAT]")

    assert migrate_removed_keys(PLATFORM) is None
    assert migrate_removed_keys(clashing) is None
    assert migrate_removed_keys("areas: [") is None
    assert removed_key_paths("areas: [") == ()


def test_the_schema_has_no_scope_keys() -> None:
    """The published schema no longer describes area or rule scopes."""
    definitions = json.loads(schema_text())["$defs"]
    assert definitions["area"]["required"] == ["id", "teams"]
    assert "scopes" not in definitions["area"]["properties"]
    assert "default_scope" not in definitions["area"]["properties"]
    assert definitions["repo"]["required"] == ["repo"]
    assert "scope" not in definitions["repo"]["properties"]


def test_routes_a_ticket_in_a_project_to_that_project_scope() -> None:
    """Routes a ticket in a project to that project's scope."""
    config = parse_ownership(PLATFORM, MANIFEST)
    assert config.route_issue("PLAT", "proj-python", MANIFEST) == "plat--python"
    assert config.route_issue("PLAT", "proj-loose", MANIFEST) == "loose"


def test_routes_a_loose_team_ticket_to_the_team_scope() -> None:
    """Routes a ticket in no known project to its team scope."""
    config = parse_ownership(PLATFORM, MANIFEST)
    assert config.route_issue("PLAT", None, MANIFEST) == "plat"
    assert config.route_issue("plat", "unknown-project", MANIFEST) == "plat"
    assert config.route_issue("PROD", None, MANIFEST) == "prod"


def test_a_team_no_area_owns_routes_nowhere() -> None:
    """A team no area owns routes nowhere."""
    config = parse_ownership(PLATFORM, MANIFEST)
    assert config.route_issue("OTHER", None, MANIFEST) is None


def test_an_area_with_no_team_scope_routes_loose_tickets_nowhere() -> None:
    """A team an area owns but no manifest team scope reports to has no fallback."""
    config = parse_ownership(PLATFORM, MANIFEST)
    bare = Manifest(version=1, scopes=MANIFEST.scopes[4:])
    assert config.route_issue("PLAT", None, bare) is None


def test_area_scopes_are_its_team_scopes_and_their_derived_scopes() -> None:
    """An area is worked by its team scopes and the project scopes they derive."""
    config = parse_ownership(PLATFORM, MANIFEST)
    platform = config.area("platform")
    assert [scope.id for scope in config.area_scopes(platform, MANIFEST)] == [
        "plat",
        "plat--modules",
        "plat--python",
    ]
    assert config.area_of_scope("plat--python", MANIFEST) == platform
    assert config.area_of_scope("plat--later", MANIFEST) == platform
    assert config.area_of_scope("loose", MANIFEST) is None
    with pytest.raises(KeyError):
        config.area("nowhere")


def test_routes_a_path_to_the_area_owning_the_repo() -> None:
    """Routes a path to the area whose repository rule matches it."""
    config = parse_ownership(PLATFORM)
    assert config.areas_of("example/modules", "main.tf") == {"platform"}
    assert config.areas_of("Example/Python-Lib", "./src/a.py") == {"platform"}
    assert config.areas_of("example/shared", "app/index.ts") == {"product"}
    assert config.areas_of("example/shared", "infra/main.tf") == {"platform"}
    assert config.areas_of("example/shared", "README.md") == frozenset()


def test_path_areas_is_the_union_over_the_changed_paths() -> None:
    """Path areas is the union of each changed path's areas."""
    config = parse_ownership(PLATFORM)
    assert config.path_areas("example/shared", ["app/a.ts", "infra/b.tf", "README.md"]) == {
        "product",
        "platform",
    }
    assert config.path_areas("example/shared", ["README.md"]) == frozenset()
    assert config.path_areas("example/shared", []) == frozenset()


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
    assert config.areas_of("example/shared", "app/a.ts") == {"product"}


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


def test_rejects_a_team_in_two_areas() -> None:
    """Rejects a team two areas both own."""
    text = PLATFORM.replace("teams: [PROD]", "teams: [PLAT]")
    with pytest.raises(OwnershipError) as raised:
        parse_ownership(text)
    assert any("already owned by area 'platform'" in p for p in raised.value.problems)


def test_rejects_a_tool_profile_scope_the_manifest_lacks() -> None:
    """Rejects a tools.scopes entry naming no manifest scope."""
    text = PLATFORM + "tools:\n  profiles:\n    p:\n      binaries: [gh]\n"
    text += "  scopes:\n    missing: p\n"
    with pytest.raises(OwnershipError) as raised:
        parse_ownership(text, MANIFEST)
    assert raised.value.problems == (
        "tools.scopes.missing: 'missing' is not a scope in the manifest",
    )


def test_schema_errors_name_their_location() -> None:
    """Schema errors name their location."""
    with pytest.raises(OwnershipError) as raised:
        parse_ownership("version: 1\nowner: alice\nareas:\n  - id: x\n    teams: []\n")
    assert any(problem.startswith("areas[0]") for problem in raised.value.problems)


def test_an_sme_can_never_write_even_when_listed_as_a_writer() -> None:
    """An SME can never write even when listed as a writer."""
    current = parse_ownership(PLATFORM)
    proposed = parse_ownership(PLATFORM.replace("teams: [PROD]", "teams: [PROD, OPS]"))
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
