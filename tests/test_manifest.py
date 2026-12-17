"""Tests for the scope manifest: loading, validation, the schema and owner resolution."""

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st
from jsonschema import Draft202012Validator
from typer.testing import CliRunner

from omnissiah.cli import app
from omnissiah.core.escalation import EscalationSettings, HumanActionQueue
from omnissiah.core.manifest import (
    AdhocSettings,
    Autonomy,
    Manifest,
    ManifestError,
    Model,
    RepoRule,
    Scope,
    TrackerScope,
    TrackerScopeKind,
    load_manifest,
    manifest_schema,
    matches,
    normalize_path,
    parse_manifest,
    scope_budget_problems,
    specificity,
    validate,
)
from omnissiah.core.merging import TITLE_PATTERN, MergeConventions
from omnissiah.core.models import (
    Actor,
    ActorKind,
    IssueKey,
    IssuePriority,
    MergeMethod,
    PullRequest,
    PullRequestDraft,
    TurnLimits,
)
from omnissiah.core.traffic import TrafficPolicy

REPO = "WebbPulse/web"

EXAMPLE = """\
version: 1
scopes:
  - id: web
    tracker: {kind: project, id: WEB}
    repos:
      - repo: WebbPulse/web
        paths: ["**"]
    checks: [lint, test]
    autonomy: act
    model: claude-opus-5-5
  - id: shared-ui
    description: The shared UI package, owned through the platform initiative.
    tracker: {kind: initiative, id: PLATFORM}
    repos:
      - repo: WebbPulse/web
        paths: ["packages/ui/**"]
      - repo: WebbPulse/design
        paths: ["tokens/*.json"]
    checks: []
    autonomy: observe
    model: claude-fable-5-2
  - id: docs
    tracker: {kind: project, id: DOCS}
    repos:
      - repo: WebbPulse/web
        paths: ["**/*.md", "packages/ui/README.md"]
    checks: [vale]
    autonomy: propose
    model: claude-opus-5-5
"""


def _scope(scope_id: str, rules: dict[str, list[str]]) -> Scope:
    """Build a scope with fixed settings and the given repository rules.

    Args:
        scope_id: The scope id.
        rules: Globs keyed by repository.

    Returns:
        The scope.
    """
    return Scope(
        id=scope_id,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, scope_id.upper()),
        repos=tuple(RepoRule(repo, tuple(paths)) for repo, paths in rules.items()),
        checks=(),
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
    )


def _ids(scopes: set[Scope] | frozenset[Scope]) -> set[str]:
    """Reduce scopes to their ids.

    Args:
        scopes: The scopes.

    Returns:
        Their ids.
    """
    return {scope.id for scope in scopes}


def _problems(text: str) -> tuple[str, ...]:
    """Parse manifest text that must be invalid and return its problems.

    Args:
        text: The YAML text.

    Returns:
        The problems reported.
    """
    with pytest.raises(ManifestError) as raised:
        parse_manifest(text, "m.yaml")
    return raised.value.problems


def test_parses_example() -> None:
    """The example manifest parses into typed scopes in manifest order."""
    manifest = parse_manifest(EXAMPLE)
    assert manifest.version == 1
    assert [scope.id for scope in manifest.scopes] == ["web", "shared-ui", "docs"]
    shared = manifest.scope("shared-ui")
    assert shared.tracker == TrackerScope(TrackerScopeKind.INITIATIVE, "PLATFORM")
    assert shared.autonomy is Autonomy.OBSERVE
    assert shared.model is Model.FABLE
    assert shared.repos[1] == RepoRule("WebbPulse/design", ("tokens/*.json",))
    assert manifest.scope("web").checks == ("lint", "test")
    assert manifest.scope("web").description == ""


def test_scope_lookup_raises_for_unknown_id() -> None:
    """Looking up an unknown scope id raises KeyError."""
    with pytest.raises(KeyError):
        parse_manifest(EXAMPLE).scope("nope")


def test_most_specific_glob_wins() -> None:
    """A deeper, more literal glob beats a catch-all, and an exact path beats both."""
    manifest = parse_manifest(EXAMPLE)
    assert _ids(manifest.owners_of(REPO, "apps/site/index.ts")) == {"web"}
    assert _ids(manifest.owners_of(REPO, "packages/ui/button.tsx")) == {"shared-ui"}
    assert _ids(manifest.owners_of(REPO, "packages/ui/guide.md")) == {"shared-ui"}
    assert _ids(manifest.owners_of(REPO, "packages/ui/README.md")) == {"docs"}
    assert _ids(manifest.owners_of(REPO, "README.md")) == {"docs"}


def test_owners_unions_paths_and_ignores_unowned() -> None:
    """`owners` unions per-path owners, and other repositories own nothing here."""
    manifest = parse_manifest(EXAMPLE)
    paths = ["apps/a.ts", "packages/ui/b.tsx", "README.md"]
    assert _ids(manifest.owners(REPO, paths)) == {"web", "shared-ui", "docs"}
    assert manifest.owners("WebbPulse/other", paths) == set()
    assert manifest.owners(REPO, []) == set()
    assert _ids(manifest.owners("WebbPulse/design", ["tokens/a.json", "x.json"])) == {"shared-ui"}


def test_repo_matching_is_case_insensitive_and_paths_are_normalized() -> None:
    """Repositories match regardless of case, and `./`, `/` and `//` are normalized."""
    manifest = parse_manifest(EXAMPLE)
    assert _ids(manifest.owners_of("webbpulse/WEB", "./packages//ui/x.ts")) == {"shared-ui"}
    assert _ids(manifest.owners_of(REPO, "/packages/ui/x.ts")) == {"shared-ui"}


def test_equal_specificity_is_co_owned() -> None:
    """Scopes whose best matching globs tie are all owners of the path."""
    manifest = Manifest(
        1,
        (
            _scope("a", {REPO: ["src/*.py"]}),
            _scope("b", {REPO: ["src/?.py", "src/*.py"]}),
            _scope("c", {REPO: ["src/**"]}),
        ),
    )
    assert specificity("src/*.py") == specificity("src/*.py")
    assert _ids(manifest.owners_of(REPO, "src/x.py")) == {"a", "b"}
    assert _ids(manifest.owners_of(REPO, "src/pkg/x.py")) == {"c"}


@pytest.mark.parametrize(
    ("winner", "loser"),
    [
        ("src/main.py", "src/*.py"),
        ("src/*/manifest.py", "src/core/*.py"),
        ("a/b/*", "abcdefgh/*"),
        ("src/core/**", "src/**"),
        ("src/*/x.py", "src/**/x.py"),
        ("docs/guide.md", "**/*.md"),
        ("src/a?c.py", "src/a*.py"),
    ],
)
def test_specificity_order(winner: str, loser: str) -> None:
    """Each documented precedence rule ranks the first glob above the second."""
    assert specificity(winner) > specificity(loser)


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("src/**", "src/a/b.py", True),
        ("src/**", "src", False),
        ("**/*.md", "README.md", True),
        ("**/*.md", "a/b/c.md", True),
        ("*.py", "a/b.py", False),
        ("a/**/b", "a/b", True),
        ("*", ".github", True),
        ("app/[id].tsx", "app/[id].tsx", True),
        ("app/[id].tsx", "app/i.tsx", False),
        ("src/?.py", "src/ab.py", False),
    ],
)
def test_glob_semantics(pattern: str, path: str, *, expected: bool) -> None:
    """Globs follow the documented segment, recursion, dotfile and bracket rules."""
    assert matches(pattern, path) is expected


def test_reports_every_problem_at_once() -> None:
    """Schema and duplicate problems are all reported, each with its location."""
    text = (
        EXAMPLE.replace("claude-fable-5-2", "claude-sonnet")
        .replace("autonomy: act", "autonomy: yolo")
        .replace("id: docs", "id: web")
        .replace("tokens/*.json", "/abs/**x")
        .replace("kind: initiative", "kind: cohort")
        .replace("WebbPulse/design", "webbpulse/WEB")
    )
    problems = _problems(text)
    assert all(problem.startswith("m.yaml: ") for problem in problems)
    joined = "\n".join(problems)
    assert "scopes[0].autonomy: 'yolo' is not one of" in joined
    assert "scopes[1].model: 'claude-sonnet' is not one of" in joined
    assert "scopes[1].tracker.kind" in joined
    assert "scopes[1].repos[1].paths[0]: '/abs/**x' is not a valid path glob" in joined
    assert "scopes[1].repos[1].repo: 'webbpulse/WEB' is already listed" in joined
    assert "scopes[2].id: 'web' is already used by scopes[0]" in joined
    assert len(problems) == 6


@pytest.mark.parametrize(
    "glob",
    ["/src", "src/", "a//b", "./a", "a/../b", "a/**b", "**x", "", "a/.", "a\\b"],
)
def test_rejects_malformed_globs(glob: str) -> None:
    """Globs with leading or trailing slashes, empty or dot segments, or partial `**` fail."""
    problems = _problems(EXAMPLE.replace('"packages/ui/**"', json.dumps(glob)))
    assert any("paths[0]" in problem for problem in problems)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "the document is empty"),
        ("version: [", "not valid YAML"),
        ("- 1\n", "is not of type 'object'"),
        ("version: 1\nscopes: []\n", "should be non-empty"),
        ("version: 2\nscopes: []\n", "version: 1 was expected"),
        ("version: 1\n", "'scopes' is a required property"),
        (EXAMPLE + "extra: true\n", "Additional properties are not allowed"),
    ],
)
def test_rejects_bad_documents(text: str, expected: str) -> None:
    """Empty, non-YAML, wrongly shaped and wrongly versioned documents are rejected."""
    assert any(expected in problem for problem in _problems(text))


def test_validate_accepts_example_document() -> None:
    """A valid document has no problems."""
    assert validate(yaml.safe_load(EXAMPLE)) == []


def test_load_manifest_reads_files(tmp_path: Path) -> None:
    """Files load, and missing, directory and non-UTF-8 paths are reported."""
    path = tmp_path / "manifest.yaml"
    path.write_text(EXAMPLE)
    assert len(load_manifest(path).scopes) == 3
    with pytest.raises(ManifestError, match="does not exist"):
        load_manifest(tmp_path / "absent.yaml")
    with pytest.raises(ManifestError, match="is not a file"):
        load_manifest(tmp_path)
    path.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ManifestError, match="not UTF-8"):
        load_manifest(path)


def test_schema_is_valid_and_matches_enums() -> None:
    """The shipped schema is valid 2020-12 JSON Schema and agrees with the Python enums."""
    schema = manifest_schema()
    Draft202012Validator.check_schema(schema)
    definitions = schema["$defs"]
    assert definitions["model"]["enum"] == [model.value for model in Model]
    assert definitions["autonomy"]["enum"] == [level.value for level in Autonomy]
    assert definitions["tracker"]["properties"]["kind"]["enum"] == [
        kind.value for kind in TrackerScopeKind if kind is not TrackerScopeKind.ADHOC
    ]
    assert definitions["adhoc"]["properties"]["autonomy"]["default"] == Autonomy.PROPOSE
    assert schema["properties"]["version"]["const"] == 1


def test_cli_exports_schema(tmp_path: Path) -> None:
    """`omnissiah manifest schema` prints the schema and can write it to a file."""
    printed = CliRunner().invoke(app, ["manifest", "schema"])
    assert printed.exit_code == 0, printed.output
    assert json.loads(printed.output) == manifest_schema()
    target = tmp_path / "schema.json"
    written = CliRunner().invoke(app, ["manifest", "schema", "--output", str(target)])
    assert written.exit_code == 0, written.output
    assert json.loads(target.read_text()) == manifest_schema()


SEGMENTS = st.sampled_from(["src", "pkg", "a", "b.py", "c.md", "*", "*.py", "?.md", "**"])
PATH_SEGMENTS = st.sampled_from(["src", "pkg", "a", "b.py", "c.md", "x.py", "y.md"])
GLOBS = st.lists(SEGMENTS, min_size=1, max_size=4).map("/".join)
PATHS = st.lists(PATH_SEGMENTS, min_size=1, max_size=4).map("/".join)
REPOS = st.sampled_from([REPO, "WebbPulse/other"])


@st.composite
def manifests(draw: st.DrawFn) -> Manifest:
    """Generate manifests with overlapping globs across a few scopes and repositories.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        A manifest.
    """
    count = draw(st.integers(min_value=1, max_value=5))
    scopes = [
        _scope(
            f"s{index}",
            draw(st.dictionaries(REPOS, st.lists(GLOBS, min_size=1, max_size=4, unique=True))),
        )
        for index in range(count)
    ]
    return Manifest(1, tuple(scopes))


def _reordered(manifest: Manifest, data: st.DataObject) -> Manifest:
    """Shuffle the scopes, repository rules and globs of a manifest.

    Args:
        manifest: The manifest.
        data: Hypothesis's interactive data source.

    Returns:
        An equivalent manifest in a different order.
    """
    scopes = [
        Scope(
            id=scope.id,
            tracker=scope.tracker,
            repos=tuple(
                RepoRule(rule.repo, tuple(data.draw(st.permutations(rule.paths))))
                for rule in data.draw(st.permutations(scope.repos))
            ),
            checks=scope.checks,
            autonomy=scope.autonomy,
            model=scope.model,
        )
        for scope in data.draw(st.permutations(manifest.scopes))
    ]
    return Manifest(manifest.version, tuple(scopes))


@given(manifests(), st.lists(PATHS, max_size=6), st.data())
def test_resolution_ignores_order(
    manifest: Manifest, paths: list[str], data: st.DataObject
) -> None:
    """Owners do not depend on the order of scopes, rules, globs or paths."""
    shuffled = _reordered(manifest, data)
    shuffled_paths = data.draw(st.permutations(paths))
    assert _ids(manifest.owners(REPO, paths)) == _ids(shuffled.owners(REPO, shuffled_paths))


@given(manifests(), st.lists(PATHS, max_size=6))
def test_owners_is_union_of_owners_of(manifest: Manifest, paths: list[str]) -> None:
    """`owners` equals the union of `owners_of` over each path, and is repeatable."""
    expected: set[Scope] = set()
    for path in paths:
        expected |= manifest.owners_of(REPO, path)
    assert manifest.owners(REPO, paths) == expected
    assert manifest.owners(REPO, paths) == manifest.owners(REPO, paths)


@given(manifests(), PATHS)
def test_owners_hold_a_maximal_matching_glob(manifest: Manifest, path: str) -> None:
    """Every owner holds a matching glob of the top specificity, and no other scope does."""
    ranked = [
        (specificity(pattern), scope.id)
        for scope in manifest.scopes
        for rule in scope.repos
        if rule.repo == REPO
        for pattern in rule.paths
        if matches(pattern, normalize_path(path))
    ]
    owners = _ids(manifest.owners_of(REPO, path))
    if not ranked:
        assert owners == set()
        return
    best = max(rank for rank, _ in ranked)
    assert owners == {scope_id for rank, scope_id in ranked if rank == best}


@given(manifests(), PATHS)
def test_owners_are_scopes_of_the_manifest(manifest: Manifest, path: str) -> None:
    """Resolution only ever returns scopes that list the repository."""
    listing = {scope for scope in manifest.scopes if any(r.repo == REPO for r in scope.repos)}
    assert manifest.owners_of(REPO, path) <= listing


def test_autonomy_defaults_to_comment_only_and_accepts_shadow() -> None:
    """A scope that omits autonomy is comment-only, and shadow is a valid level."""
    text = EXAMPLE.replace("    autonomy: act\n", "").replace(
        "autonomy: propose", "autonomy: shadow"
    )
    manifest = parse_manifest(text)
    assert manifest.scope("web").autonomy is Autonomy.OBSERVE
    assert manifest.scope("docs").autonomy is Autonomy.SHADOW


def test_traffic_defaults_and_overrides_per_scope() -> None:
    """A scope without traffic gets the defaults; one with it overrides what it names."""
    text = EXAMPLE.replace(
        "    autonomy: act\n",
        "    autonomy: act\n    traffic: {debounce_seconds: 60, max_wakes_per_hour: 4}\n",
    )
    manifest = parse_manifest(text)
    assert manifest.scope("docs").traffic == TrafficPolicy()
    assert manifest.scope("web").traffic == TrafficPolicy(
        debounce=timedelta(seconds=60), max_delay=timedelta(minutes=5), max_wakes_per_hour=4
    )


def test_rewake_floor_and_turn_limits_default_and_override_per_scope() -> None:
    """A scope may set its re-wake floor and per-turn limits; others get the defaults."""
    text = EXAMPLE.replace(
        "    autonomy: act\n",
        "    autonomy: act\n    traffic: {min_rewake_seconds: 1800}\n"
        "    turn_limits: {max_budget_usd: 0.5}\n",
    )
    manifest = parse_manifest(text)
    assert manifest.scope("docs").traffic.min_rewake_delay == timedelta(minutes=10)
    assert manifest.scope("docs").turn_limits == TurnLimits()
    assert manifest.scope("web").traffic.min_rewake_delay == timedelta(minutes=30)
    assert manifest.scope("web").turn_limits == TurnLimits(max_budget_usd=0.5)


@pytest.mark.parametrize(
    "limits", ["{max_budget_usd: 0}", "{max_budget_usd: 5000}", "{max_turns: 10}"]
)
def test_turn_limits_out_of_range_are_problems(limits: str) -> None:
    """A zero, huge or unknown turn limit is reported, not parsed."""
    text = EXAMPLE.replace("    autonomy: act\n", f"    autonomy: act\n    turn_limits: {limits}\n")
    assert _problems(text)


def test_traffic_rejects_a_debounce_past_the_max_delay() -> None:
    """A debounce longer than the max delay is a problem, not a crash."""
    text = EXAMPLE.replace(
        "    autonomy: act\n",
        "    autonomy: act\n    traffic: {debounce_seconds: 600}\n",
    )
    assert _problems(text) == (
        "m.yaml: scopes[0].traffic: debounce_seconds 600 exceeds max_delay_seconds 300",
    )


def test_adhoc_block_defaults_to_propose_when_left_out() -> None:
    """A manifest without `adhoc` gives the ad-hoc SME propose autonomy and default limits."""
    assert parse_manifest(EXAMPLE).adhoc == AdhocSettings(
        Autonomy.PROPOSE, Model.OPUS, TurnLimits()
    )


def test_adhoc_block_sets_autonomy_model_and_turn_limits() -> None:
    """The `adhoc` block configures the ad-hoc SME."""
    text = EXAMPLE + (
        "adhoc:\n  autonomy: act\n  model: claude-fable-5-2\n  turn_limits: {max_budget_usd: 0.5}\n"
    )
    assert parse_manifest(text).adhoc == AdhocSettings(
        Autonomy.ACT, Model.FABLE, TurnLimits(max_budget_usd=0.5)
    )


@pytest.mark.parametrize(
    "block",
    ["adhoc: {autonomy: everything}\n", "adhoc: {scopes: [web]}\n", "adhoc: {model: gpt}\n"],
)
def test_invalid_adhoc_block_is_a_problem(block: str) -> None:
    """An unknown autonomy, model or key in `adhoc` is reported, not parsed."""
    assert _problems(EXAMPLE + block)


def _pull_request(head_ref: str) -> PullRequest:
    """Build an open pull request from a branch into `main`.

    Args:
        head_ref: The branch it comes from.

    Returns:
        The pull request.
    """
    return PullRequest(
        number=1,
        title="change",
        url="https://github.com/WebbPulse/Omnissiah/pull/1",
        head_ref=head_ref,
        base_ref="main",
        head_sha="a" * 40,
        head_repo_id=1,
        base_repo_id=1,
        author=Actor(actor_id="1", name="omnissiah[bot]", kind=ActorKind.APP),
    )


def test_merge_conventions_default_to_merge_commits_and_a_staging_release() -> None:
    """A repository the manifest leaves out merges with a merge commit and keeps branches."""
    conventions = parse_manifest(EXAMPLE).merge_conventions("WebbPulse/omnissiah")
    assert conventions == MergeConventions()
    assert conventions.method is MergeMethod.MERGE
    assert conventions.release_heads == frozenset({"staging"})
    assert not conventions.delete_branch


def test_a_release_merges_with_a_merge_commit_whatever_the_method() -> None:
    """A staging release never squashes, even in a repository that squashes features."""
    text = EXAMPLE + "merge:\n  WebbPulse/Omnissiah: {method: squash}\n"
    conventions = parse_manifest(text).merge_conventions("WebbPulse/Omnissiah")
    release = _pull_request(head_ref="staging")
    feature = _pull_request(head_ref="tw/feature")
    assert conventions.method_for(release) is MergeMethod.MERGE
    assert conventions.method_for(feature) is MergeMethod.SQUASH


def test_merge_block_sets_a_repositorys_conventions() -> None:
    """The `merge` block sets method, release branches and branch cleanup per repository."""
    text = EXAMPLE + (
        "merge:\n"
        "  WebbPulse/Omnissiah:\n"
        "    method: squash\n"
        "    release_heads: [staging]\n"
        "    release_method: merge\n"
        "    delete_branch: true\n"
    )
    manifest = parse_manifest(text)
    assert manifest.merge_conventions("webbpulse/omnissiah") == MergeConventions(
        method=MergeMethod.SQUASH,
        release_heads=frozenset({"staging"}),
        delete_branch=True,
    )
    assert manifest.merge_conventions("WebbPulse/web") == MergeConventions()


def test_merge_block_sets_a_repositorys_house_rules() -> None:
    """`title_issue_key` and `body_lines` set the house rules for pull request text."""
    text = EXAMPLE + (
        "merge:\n"
        "  WebbPulse/Omnissiah:\n"
        "    title_issue_key: true\n"
        "    body_lines: ['Rule-Check: x']\n"
    )
    conventions = parse_manifest(text).merge_conventions("WebbPulse/Omnissiah")
    assert conventions.title_issue_key
    assert conventions.body_lines == ("Rule-Check: x",)
    assert not MergeConventions().house_rule_problems(
        PullRequestDraft("anything", "", "tw/x", "staging"), IssueKey("OMNI-1")
    )


HOUSE_RULES = MergeConventions(title_issue_key=True, body_lines=("Rule-Check: x",))
OK_BODY = "Fixes it.\n\nRule-Check: x"


@pytest.mark.parametrize(
    ("title", "body", "head", "broken"),
    [
        ("OMNI-1: Fix the retry", OK_BODY, "tw/x", 0),
        ("Release 2026-12-11: Ship it", OK_BODY, "staging", 0),
        ("Release 2026-12-11: Ship it", OK_BODY, "tw/x", 1),
        ("OMNI-1: fix the retry", OK_BODY, "tw/x", 1),
        ("OMNI-1: Élan", OK_BODY, "tw/x", 1),
        ("OMNI-2: Fix the retry", OK_BODY, "tw/x", 1),
        ("Fix the retry", "Fixes it.", "tw/x", 2),
        ("OMNI-1: " + "A" * 100, OK_BODY, "tw/x", 1),
        ("OMNI-1: Fix", "Rule-Check: x and more", "tw/x", 1),
    ],
)
def test_house_rules_read_the_title_and_body(title: str, body: str, head: str, broken: int) -> None:
    """A title needs the issue key and a capital, and the body every required line."""
    draft = PullRequestDraft(title, body, head, "main")
    assert len(HOUSE_RULES.house_rule_problems(draft, IssueKey("OMNI-1"))) == broken


@pytest.mark.parametrize(
    ("conventions", "title", "expected"),
    [
        (HOUSE_RULES, "OMNI-1: continue the branch", "OMNI-1: Continue the branch"),
        (HOUSE_RULES, "OMNI-1: Continue the branch", "OMNI-1: Continue the branch"),
        (HOUSE_RULES, "OMNI-1: x", "OMNI-1: X"),
        (HOUSE_RULES, "OMNI-1: éclair", "OMNI-1: éclair"),
        (HOUSE_RULES, "OMNI-1: 2fa login", "OMNI-1: 2fa login"),
        (HOUSE_RULES, "OMNI-1: ", "OMNI-1: "),
        (HOUSE_RULES, "omni-1: continue", "omni-1: continue"),
        (HOUSE_RULES, "continue the branch", "continue the branch"),
        (MergeConventions(), "OMNI-1: continue the branch", "OMNI-1: continue the branch"),
    ],
)
def test_normalised_title_capitalises_only_the_first_word(
    conventions: MergeConventions, title: str, expected: str
) -> None:
    """Only a lowercase ASCII first letter after the key is capitalised, and only when keyed."""
    assert conventions.normalised_title(title, IssueKey("OMNI-1")) == expected


def test_title_pattern_matches_the_ci_standards_check() -> None:
    """`TITLE_PATTERN` is the pattern the vendored CI Standards check compiles."""
    standards = (
        Path(__file__).resolve().parents[1]
        / ".github/vendor/webbpulse-github/actions/standards/standards.py"
    )
    source = standards.read_text("utf-8")
    found = re.search(r'^TITLE = re\.compile\(r"(.+)"\)$', source, re.MULTILINE)
    assert found is not None
    assert found.group(1) == TITLE_PATTERN


@pytest.mark.parametrize(
    "block",
    [
        "merge: {WebbPulse/x: {method: fast-forward}}\n",
        "merge: {not-a-repo: {method: squash}}\n",
        "merge: {WebbPulse/x: {retarget: true}}\n",
        "merge: {WebbPulse/x: {release_method: squash}}\n",
        "merge: {WebbPulse/x: {release_method: rebase}}\n",
        "merge: {WebbPulse/x: {title_issue_key: yes please}}\n",
        "merge: {WebbPulse/x: {body_lines: ['']}}\n",
    ],
)
def test_invalid_merge_block_is_a_problem(block: str) -> None:
    """An unknown method, a malformed repository or an unknown key in `merge` is reported."""
    assert _problems(EXAMPLE + block)


def test_a_scope_cannot_report_to_the_adhoc_kind() -> None:
    """No manifest scope can own the ad-hoc SME by naming its tracker kind."""
    text = EXAMPLE.replace("{kind: project, id: DOCS}", "{kind: adhoc, id: summons}")
    assert _problems(text)


def test_escalation_defaults_to_no_human_action_queue() -> None:
    """Left out, human actions are filed beside their origin with no workspace convention."""
    assert parse_manifest(EXAMPLE).escalation == EscalationSettings(HumanActionQueue())
    assert parse_manifest(EXAMPLE).escalation.answerers == frozenset()


def test_escalation_block_configures_the_human_action_queue() -> None:
    """The `escalation` block names the queue human actions are filed in."""
    text = EXAMPLE + (
        "escalation:\n  human_action_queue:\n    team: OWN\n    title_prefix: 'Owner: '\n"
        "    project: p-own\n    labels: [human]\n    priority: high\n"
        "  answerers: [u-1, u-2]\n"
    )
    assert parse_manifest(text).escalation == EscalationSettings(
        HumanActionQueue("OWN", "Owner: ", "p-own", ("human",), IssuePriority.HIGH),
        frozenset({"u-1", "u-2"}),
    )


@pytest.mark.parametrize(
    "block",
    [
        "escalation: {human_action_queue: {team: ''}}\n",
        "escalation: {human_action_queue: {priority: someday}}\n",
        "escalation: {human_action_queue: {assignee: tyler}}\n",
        "escalation: {slack: {channel: owners}}\n",
        "escalation: {answerers: ['']}\n",
        "escalation: {answerers: [u-1, u-1]}\n",
        "escalation: {answerers: u-1}\n",
    ],
)
def test_invalid_escalation_block_is_a_problem(block: str) -> None:
    """A blank team, unknown priority or unknown key in `escalation` is reported."""
    assert _problems(EXAMPLE + block)


def test_scopes_are_opted_in_unless_the_manifest_says_otherwise() -> None:
    """A manifest without `enabled` loads every scope opted in, exactly as before."""
    manifest = parse_manifest(EXAMPLE)
    assert all(scope.enabled for scope in manifest.scopes)
    assert manifest.opted_in() is manifest


def test_enabled_false_opts_a_scope_out_of_the_runtime_view() -> None:
    """An opted-out scope keeps its definition but leaves the opted-in view."""
    text = EXAMPLE.replace("  - id: web\n", "  - id: web\n    enabled: false\n", 1)
    manifest = parse_manifest(text)
    web = manifest.scope("web")
    assert web.enabled is False
    assert web.autonomy is Autonomy.ACT
    assert [scope.id for scope in manifest.opted_in().scopes] == ["shared-ui", "docs"]
    assert manifest.owners_of(REPO, "src/app.ts") == {web}
    assert manifest.opted_in().owners_of(REPO, "src/app.ts") == frozenset()


def test_enabled_must_be_a_boolean() -> None:
    """A non-boolean `enabled` is a schema problem, not a silent opt-out."""
    text = EXAMPLE.replace("  - id: web\n", "  - id: web\n    enabled: nope\n", 1)
    assert any("enabled" in problem for problem in _problems(text))


def _budgeted(web: str, docs: str, *, docs_enabled: bool = True) -> Manifest:
    """Parse the example with daily budgets on its `web` and `docs` scopes.

    Args:
        web: The `web` scope's budget as YAML.
        docs: The `docs` scope's budget as YAML.
        docs_enabled: Whether `docs` is opted in.

    Returns:
        The manifest.
    """
    text = EXAMPLE.replace(
        "    autonomy: act\n", f"    autonomy: act\n    daily_budget_usd: {web}\n"
    ).replace(
        "    checks: [vale]\n",
        f"    checks: [vale]\n    daily_budget_usd: {docs}\n"
        f"    enabled: {str(docs_enabled).lower()}\n",
    )
    return parse_manifest(text, "m.yaml")


def test_a_scope_may_set_a_daily_budget() -> None:
    """`daily_budget_usd` is read per scope, and a scope without one has none."""
    manifest = _budgeted("12.5", "3")
    assert manifest.scope("web").daily_budget_usd == 12.5
    assert manifest.scope("docs").daily_budget_usd == 3
    assert manifest.scope("shared-ui").daily_budget_usd is None


@pytest.mark.parametrize("value", ["0", "-1", '"lots"', "true"])
def test_rejects_a_scope_budget_that_is_not_a_positive_number(value: str) -> None:
    """A scope budget must be a positive number."""
    text = EXAMPLE.replace(
        "    autonomy: act\n", f"    autonomy: act\n    daily_budget_usd: {value}\n"
    )
    assert any("daily_budget_usd" in problem for problem in _problems(text))


def test_scope_budgets_over_the_ceiling_are_one_problem() -> None:
    """Opted-in scope budgets that add up past the ceiling are reported once."""
    manifest = _budgeted("6", "5")
    problem = (
        "scope daily budgets add up to $11.00, more than the global daily ceiling "
        "daily_budget_usd $10.00"
    )
    assert scope_budget_problems(manifest, 10) == [problem]
    assert scope_budget_problems(manifest, 11) == []
    assert scope_budget_problems(manifest, None) == []


def test_an_opted_out_scope_budget_does_not_count_against_the_ceiling() -> None:
    """Only opted-in scopes' budgets are summed."""
    assert scope_budget_problems(_budgeted("6", "5", docs_enabled=False), 10) == []
