"""The scope manifest: a CODEOWNERS-style declaration of which SME scope owns which code.

The manifest is a YAML file validated against `manifest.schema.json`, which ships in this
package and can be exported with `omnissiah manifest schema`.

Example:
    ```yaml
    version: 1
    scopes:
      - id: omnissiah
        tracker: {kind: project, id: OMNI}
        repos:
          - repo: WebbPulse/Omnissiah
            paths: ["**"]
        checks: [ruff, pyright, pytest]
        autonomy: propose
        model: claude-opus-5-5
      - id: shared-ui
        description: A shared package, owned through the platform initiative.
        tracker: {kind: initiative, id: PLATFORM}
        repos:
          - repo: WebbPulse/web
            paths: ["packages/ui/**"]
        checks: [test]
        autonomy: observe
        model: claude-fable-5-2
    verification:
      ruff: {command: [uv, run, ruff, check]}
      pyright: {command: [uv, run, pyright], timeout_seconds: 900}
      pytest: {command: [uv, run, pytest, -x]}
    ```

Every scope maps to exactly one tracker project or initiative, so code that belongs to no
project, such as a shared package, is still owned through a tracker scope. Several scopes
may share one tracker scope.

One scope may instead report to the workspace, `tracker: {kind: workspace, id: <name>}`.
It configures the hub SME (`omnissiah.core.hub`): its description is the hub's standing
directive, and it may own no code at all, so its `repos` may be empty.

Ownership of a path is decided by the matching glob with the highest `specificity`, across
every scope that lists the repository. If several scopes hold matching globs of equal
specificity, the path is co-owned and every one of those scopes is an owner. Resolution
depends only on the manifest's content, never on the order of scopes, repositories, globs
or paths.

`verification` says how to run checks locally, by check name, so an SME can verify its
work in a worktree before it opens a pull request. A repository rule may override a
definition for its own repository. A required check with no definition anywhere is
verified on the forge only, but a scope that requires checks must define at least one of
them: if none has a definition, the verification gate refuses the scope's pushes and pull
requests (`omnissiah.core.verification.unmapped_scopes`).

A scope may report to a tracker team, `tracker: {kind: team, id: <TEAM KEY>}`
(Decision, Tyler, 2026-12-11). It opts the whole team in: the team's own hub SME,
`team-<KEY>`, takes the team's issues that belong to no project, and every project of the
team gets its own SME through a scope derived from this one (`omnissiah.core.team_scopes`),
whatever its status, unless the project is canceled, archived or labelled `omni:off`. A
completed project keeps its SME as a consultant for the code it shipped. The derived scopes
co-own the team scope's repositories and count as one owner with it, so they never need
each other's sign-off. A manifest may opt in several teams with one team scope each, for
example:

    scopes:
      - id: omni
        tracker: {kind: team, id: OMNI}
        repos: [{repo: acme/omni, paths: ["**"]}]
      - id: car
        tracker: {kind: team, id: CAR}
        repos: [{repo: acme/car, paths: ["**"]}]

Two scopes on the same team, its key matched case-insensitively, are rejected. Each team
scope derives its own hub and project SMEs; an issue in a team no scope opts in goes to the
workspace hub or the ad-hoc SME. The workspace hub's prompt lists every team hub.

`qa_charter` opts a scope into exploratory QA; see `omnissiah.core.charter`.

`enabled` opts a scope in or out (Decision, Tyler, 2026-12-09: an agent goes on a project
or initiative only when that scope is opted in). It defaults to true, so a manifest that
leaves it out runs every scope it lists. An opted-out scope keeps its definition, but
`Manifest.opted_in` leaves it out, so at runtime it gets no SME, owns no code and wakes
nothing, as if it were not listed.

`adhoc` configures the one ad-hoc SME that a summons wakes when its issue sits outside
every enabled scope: its autonomy (`propose` unless set), model and turn limits. The block
is optional, and the ad-hoc SME exists whether or not the manifest names it.

`escalation` configures how SMEs escalate to the owner (see `omnissiah.core.escalation`):
`human_action_queue` names the team, title prefix, project, labels and priority that
human-action issues are filed with. Left out, each is filed beside the issue it comes
from, so no workspace's own queue is built in. `answerers` names the tracker actor ids
whose replies answer a decision; left out, no reply does, so nobody but a named owner can
settle what an SME escalates.

`planning` configures restructures that touch another SME's projects (see
`omnissiah.core.restructure`): `consult_minutes` is how long the acting SME waits for the
owning SMEs to answer its plan before their silence counts as consent, 15 unless set.
`opted_out_teams` lists the keys of teams whose backlog no SME re-plans: their SMEs still
answer, but every planning and restructure write into them is refused (see
`omnissiah.core.planning`).

`daily_budget_usd` gives a scope its own daily spending budget, in US dollars, beneath the
global daily ceiling in the local config (Decision, Tyler, 2026-12-09). An SME serving
several scopes reserves against each one's budget, so the strictest binds. A scope without
one is bounded by the ceiling only, as is the ad-hoc SME, which has no budget of its own.
`scope_budget_problems` finds budgets that cannot all be spent under the ceiling, which
the local config treats as a warning or, if it says so, an error.

`merge` sets each repository's merge conventions, by `owner/name`: the merge method, the
release branches, whether a merged head branch is deleted, and the house rules for pull
request text: `title_issue_key` and `body_lines`. A release pull request
always merges with a merge commit. A repository left out merges with a merge commit, keeps
its branches and treats `staging` as its release branch; `Manifest.merge_conventions`
reads them.
"""

from __future__ import annotations

import glob
import json
import re
from dataclasses import dataclass, field, replace
from datetime import timedelta
from enum import StrEnum
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING, Any, cast

import yaml
from jsonschema import Draft202012Validator

from omnissiah.core.charter import (
    ForbiddenAction,
    QaAccount,
    QaAction,
    QaBudget,
    QaCharter,
    SecretRef,
    SecretStore,
    host_matches,
    merge_forbidden,
    web_host,
)
from omnissiah.core.escalation import EscalationSettings, HumanActionQueue
from omnissiah.core.merging import MergeConventions
from omnissiah.core.models import IssuePriority, MergeMethod, TurnLimits
from omnissiah.core.traffic import TrafficPolicy

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

    from jsonschema.exceptions import ValidationError

MANIFEST_VERSION = 1
SCHEMA_RESOURCE = "manifest.schema.json"
WILDCARDS = frozenset("*?")
RECURSIVE = "**"
DEFAULT_CHECK_TIMEOUT_SECONDS = 600
DEFAULT_TRAFFIC = TrafficPolicy()
DEFAULT_TURN_LIMITS = TurnLimits()
SECOND = timedelta(seconds=1)


class Autonomy(StrEnum):
    """How far a scope's SME may act without a human, least first.

    The levels are the promotion ladder a scope climbs: shadow, comment-only, PR-only and
    merge-when-allowed.

    Attributes:
        SHADOW: Read, and attempt anything up to `PROPOSE`, but every write is recorded in
            the audit log instead of performed.
        OBSERVE: Comment-only. Read code and the tracker, and comment. No pushes.
        PROPOSE: PR-only. Also push branches and open pull requests, but never merge.
        ACT: Merge-when-allowed. Also merge its own pull requests once every required check
            passes.
    """

    SHADOW = "shadow"
    OBSERVE = "observe"
    PROPOSE = "propose"
    ACT = "act"


DEFAULT_AUTONOMY = Autonomy.OBSERVE
DEFAULT_ADHOC_AUTONOMY = Autonomy.PROPOSE
DEFAULT_CONSULT_TIMEOUT = timedelta(minutes=15)


class Model(StrEnum):
    """The Claude models a scope's SME may run on."""

    OPUS = "claude-opus-5-5"
    FABLE = "claude-fable-5-2"


class TrackerScopeKind(StrEnum):
    """The kinds of tracker scope an SME stands for.

    A manifest scope reports to a project, an initiative, a team or the workspace. A
    `WORKSPACE` scope configures the hub SME, which stands above every initiative: it
    routes work that spans areas or that no area owns, and keeps the cross-area
    constraints. A manifest holds at most one. A `TEAM` scope opts a tracker team in, so
    each of its projects that is not canceled, archived or opted out gets an SME, and
    configures the team hub SME for the team's issues outside every project; a manifest
    holds at most one per team, and any number of teams. `ADHOC` names the
    one ad-hoc SME that summonses outside every enabled scope wake; the manifest schema
    does not accept it on a scope.
    """

    PROJECT = "project"
    INITIATIVE = "initiative"
    WORKSPACE = "workspace"
    TEAM = "team"
    ADHOC = "adhoc"


class ManifestError(Exception):
    """The manifest could not be loaded or is invalid.

    Attributes:
        problems: Every problem found, one human-readable line each.
    """

    def __init__(self, problems: Sequence[str]) -> None:
        """Create the error from the problems found.

        Args:
            problems: Every problem found, one human-readable line each.
        """
        super().__init__("; ".join(problems))
        self.problems = tuple(problems)


@dataclass(frozen=True, slots=True)
class TrackerScope:
    """A tracker project or initiative.

    Attributes:
        kind: Whether it is a project or an initiative.
        id: The tracker's identifier for it.
    """

    kind: TrackerScopeKind
    id: str


@dataclass(frozen=True, slots=True)
class VerificationCheck:
    """How to run one required check locally.

    Attributes:
        name: The check name, as listed in a scope's `checks`.
        command: The program and its arguments, run without a shell.
        timeout_seconds: How long the command may run before it is killed and fails.
        cwd: The repository-relative directory to run in, or an empty string for the root.
    """

    name: str
    command: tuple[str, ...]
    timeout_seconds: int = DEFAULT_CHECK_TIMEOUT_SECONDS
    cwd: str = ""


@dataclass(frozen=True, slots=True)
class RepoRule:
    """The paths a scope owns in one repository.

    Attributes:
        repo: The repository as `owner/name`.
        paths: The path globs, as written in the manifest.
        verification: Check definitions that apply to this repository only, by name order.
    """

    repo: str
    paths: tuple[str, ...]
    verification: tuple[VerificationCheck, ...] = ()


@dataclass(frozen=True, slots=True)
class Scope:
    """One SME scope.

    Attributes:
        id: The unique scope id.
        tracker: The tracker project or initiative the scope reports to.
        repos: The repositories and paths the scope owns.
        checks: The verification checks required before the scope's changes land.
        autonomy: How far the scope's SME may act alone. `DEFAULT_AUTONOMY` when the
            manifest leaves it out.
        model: The model the scope's SME runs on.
        description: A human-readable summary, or an empty string.
        traffic: How upstream events wake the scope's SME. `DEFAULT_TRAFFIC` when the
            manifest leaves it out.
        turn_limits: The hard ceilings on each of the scope's SME turns.
            `DEFAULT_TURN_LIMITS` when the manifest leaves them out.
        qa_charter: The scope's exploratory QA charter, or None if it has none.
        enabled: Whether the scope is opted in. True when the manifest leaves it out.
        daily_budget_usd: What the scope's SME may spend in one UTC day, in US dollars,
            or None to be bounded by the global daily ceiling only.
        derived_from: The id of the team scope this scope was derived from, or None for
            a scope the manifest lists.
        completed: Whether the tracker project the scope reports to is completed and a team
            scope covers it, so its SME acts as a consultant. Set only by
            `derive_project_scopes`, so always False as the manifest is read.
    """

    id: str
    tracker: TrackerScope
    repos: tuple[RepoRule, ...]
    checks: tuple[str, ...]
    autonomy: Autonomy
    model: Model
    description: str = ""
    traffic: TrafficPolicy = DEFAULT_TRAFFIC
    turn_limits: TurnLimits = DEFAULT_TURN_LIMITS
    qa_charter: QaCharter | None = None
    enabled: bool = True
    daily_budget_usd: float | None = None
    derived_from: str | None = None
    completed: bool = False

    @property
    def owner_id(self) -> str:
        """The id this scope owns code under: its team scope's for a derived scope."""
        return self.derived_from or self.id


@dataclass(frozen=True, slots=True)
class AdhocSettings:
    """How the ad-hoc SME runs: the SME a summons outside every enabled scope wakes.

    Attributes:
        autonomy: How far the ad-hoc SME may act alone.
        model: The model the ad-hoc SME runs on.
        turn_limits: The hard ceilings on each of its turns.
    """

    autonomy: Autonomy = DEFAULT_ADHOC_AUTONOMY
    model: Model = Model.OPUS
    turn_limits: TurnLimits = DEFAULT_TURN_LIMITS


@dataclass(frozen=True, slots=True)
class PlanningSettings:
    """How a restructure that touches other SMEs' projects is consulted on, and where not.

    Attributes:
        consult_timeout: How long the owning SMEs have to answer a plan before their
            silence counts as consent.
        opted_out_teams: The keys of the teams that opted out of SME planning writes.
    """

    consult_timeout: timedelta = DEFAULT_CONSULT_TIMEOUT
    opted_out_teams: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Manifest:
    """A validated scope manifest.

    Attributes:
        version: The format version.
        scopes: The scopes, in manifest order.
        verification: The manifest-wide check definitions, in name order.
        adhoc: How the ad-hoc SME runs. The defaults when the manifest leaves it out.
        escalation: How SMEs escalate to the owner. The defaults when the manifest
            leaves it out.
        merge: Each repository's merge conventions, by `owner/name` in lower case.
        planning: How restructures are consulted on. The defaults when the manifest
            leaves it out.
    """

    version: int
    scopes: tuple[Scope, ...]
    verification: tuple[VerificationCheck, ...] = ()
    adhoc: AdhocSettings = AdhocSettings()
    escalation: EscalationSettings = field(default_factory=EscalationSettings)
    merge: tuple[tuple[str, MergeConventions], ...] = ()
    planning: PlanningSettings = PlanningSettings()

    def merge_conventions(self, repo: str) -> MergeConventions:
        """Read how a repository merges its pull requests.

        Args:
            repo: The repository as `owner/name`, in any case.

        Returns:
            The repository's conventions, or the neutral defaults when the manifest
            sets none.
        """
        wanted = repo.lower()
        for name, conventions in self.merge:
            if name == wanted:
                return conventions
        return MergeConventions()

    def opted_in(self) -> Manifest:
        """View the manifest as runtime sees it: only the scopes that are opted in.

        Returns:
            The manifest without its opted-out scopes, or the manifest itself when every
            scope is opted in.
        """
        if all(scope.enabled for scope in self.scopes):
            return self
        return replace(self, scopes=tuple(scope for scope in self.scopes if scope.enabled))

    def verification_checks(self, scope: Scope, repo: str) -> tuple[VerificationCheck, ...]:
        """Resolve how to run a scope's required checks locally in one repository.

        Args:
            scope: The scope whose `checks` are required.
            repo: The repository as `owner/name`, matched case-insensitively.

        Returns:
            One definition per required check that has one, in the scope's `checks` order.
            The scope's own rule for the repository wins over the manifest-wide definition.
            Checks with no definition are left out: they are verified on the forge only.
        """
        target = repo.casefold()
        local: dict[str, VerificationCheck] = {}
        for rule in scope.repos:
            if rule.repo.casefold() == target:
                local = {check.name: check for check in rule.verification}
        shared = {check.name: check for check in self.verification}
        resolved: list[VerificationCheck] = []
        for name in scope.checks:
            check = local.get(name) or shared.get(name)
            if check is not None:
                resolved.append(check)
        return tuple(resolved)

    def scope(self, scope_id: str) -> Scope:
        """Look up a scope by id.

        Args:
            scope_id: The scope id.

        Returns:
            The scope.

        Raises:
            KeyError: If no scope has that id.
        """
        for scope in self.scopes:
            if scope.id == scope_id:
                return scope
        raise KeyError(scope_id)

    def owners_of(self, repo: str, path: str) -> frozenset[Scope]:
        """Find the scopes that own one path.

        Args:
            repo: The repository as `owner/name`, matched case-insensitively.
            path: The repository-relative path. It is normalized by `normalize_path`.

        Returns:
            The scopes whose matching glob has the highest specificity. Several when they
            tie, and none when no glob matches.
        """
        target = repo.casefold()
        normalized = normalize_path(path)
        best: tuple[int, int, int, int] | None = None
        winners: set[Scope] = set()
        for scope in self.scopes:
            for rule in scope.repos:
                if rule.repo.casefold() != target:
                    continue
                for pattern in rule.paths:
                    if not matches(pattern, normalized):
                        continue
                    rank = specificity(pattern)
                    if best is None or rank > best:
                        best, winners = rank, {scope}
                    elif rank == best:
                        winners.add(scope)
        return frozenset(winners)

    def owners(self, repo: str, paths: Iterable[str]) -> set[Scope]:
        """Find every scope that owns at least one of the paths.

        Args:
            repo: The repository as `owner/name`, matched case-insensitively.
            paths: Repository-relative paths, such as the files a pull request changes.

        Returns:
            The union of `owners_of` over the paths. Unowned paths contribute nothing.
        """
        found: set[Scope] = set()
        for path in paths:
            found |= self.owners_of(repo, path)
        return found


def normalize_path(path: str) -> str:
    """Normalize a repository-relative path for matching.

    Args:
        path: The path, with `/` separators.

    Returns:
        The path without leading `/` or `./`, empty segments or `.` segments.
    """
    return "/".join(segment for segment in path.split("/") if segment not in {"", "."})


def specificity(pattern: str) -> tuple[int, int, int, int]:
    """Rank a glob so that the most specific matching glob wins.

    Tuples compare in order, so a higher value in an earlier field decides:

    1. A glob with no wildcard (an exact path) beats any glob with one.
    2. More segments without a wildcard.
    3. More literal characters, not counting `/`, `*` or `?`.
    4. Fewer `**` segments.

    Args:
        pattern: The glob.

    Returns:
        The rank. Higher is more specific, and equal ranks tie.
    """
    segments = pattern.split("/")
    exact = 0 if WILDCARDS.intersection(pattern) else 1
    literal_segments = sum(1 for segment in segments if not WILDCARDS.intersection(segment))
    literal_characters = sum(1 for char in pattern if char not in WILDCARDS and char != "/")
    return (exact, literal_segments, literal_characters, -segments.count(RECURSIVE))


@cache
def _compile(pattern: str) -> re.Pattern[str]:
    """Translate a manifest glob into a regular expression.

    Args:
        pattern: The glob. `[` is escaped so that brackets are literal.

    Returns:
        The compiled expression, which must match the whole path.
    """
    escaped = pattern.replace("[", "[[]")
    return re.compile(glob.translate(escaped, recursive=True, include_hidden=True, seps="/"))


def matches(pattern: str, path: str) -> bool:
    """Tell whether a glob matches a normalized path.

    `*` and `?` match within one segment, including leading dots. A `**` segment matches
    zero or more whole segments, so `**/*.md` matches `README.md` and `src/**` matches
    everything under `src` but not `src` itself.

    Args:
        pattern: The glob.
        path: The normalized, repository-relative path.

    Returns:
        True if the glob matches the whole path.
    """
    return _compile(pattern).fullmatch(path) is not None


@cache
def schema_text() -> str:
    """Read the published JSON Schema for the manifest format.

    Returns:
        The schema document as JSON text.
    """
    return resources.files(__package__).joinpath(SCHEMA_RESOURCE).read_text(encoding="utf-8")


def manifest_schema() -> dict[str, Any]:
    """Parse the published JSON Schema for the manifest format.

    Returns:
        A fresh copy of the schema document.
    """
    return json.loads(schema_text())


@cache
def _validator() -> Draft202012Validator:
    """Build the schema validator once.

    Returns:
        A validator for the published schema.
    """
    return Draft202012Validator(manifest_schema())


def _location(error: ValidationError) -> str:
    """Render where in the document a schema error is.

    Args:
        error: The schema error.

    Returns:
        A path such as `scopes[0].repos[1].paths[2]`, or `manifest` for the root.
    """
    rendered = ""
    for part in error.absolute_path:
        rendered += f"[{part}]" if isinstance(part, int) else f".{part}"
    return rendered.removeprefix(".") or "manifest"


def _message(error: ValidationError) -> str:
    """Render a schema error as one line.

    A failed `pattern` names the kind of value from the schema's `title` instead of
    repeating the regular expression.

    Args:
        error: The schema error.

    Returns:
        The location and the problem.
    """
    if error.validator == "pattern" and isinstance(error.schema, dict):
        title = error.schema.get("title", "value")
        return f"{_location(error)}: {error.instance!r} is not a valid {title}"
    return f"{_location(error)}: {error.message}"


def _mapping(value: object) -> dict[str, object] | None:
    """View a parsed YAML value as a mapping, if it is one.

    Args:
        value: The value.

    Returns:
        The value as a mapping, or None if it is not a mapping.
    """
    return cast("dict[str, object]", value) if isinstance(value, dict) else None


def _items(value: object) -> list[object]:
    """View a parsed YAML value as a list, if it is one.

    Args:
        value: The value.

    Returns:
        The value as a list, or an empty list if it is not a list.
    """
    return cast("list[object]", value) if isinstance(value, list) else []


def _duplicate_problems(document: object) -> list[str]:
    """Find duplicates the schema cannot express: scope ids, and repos within a scope.

    Args:
        document: The parsed document, of any shape.

    Returns:
        One line per duplicate.
    """
    root = _mapping(document)
    if root is None:
        return []
    problems: list[str] = []
    seen_ids: dict[str, int] = {}
    for index, item in enumerate(_items(root.get("scopes"))):
        scope = _mapping(item)
        if scope is None:
            continue
        scope_id = scope.get("id")
        if isinstance(scope_id, str):
            if scope_id in seen_ids:
                problems.append(
                    f"scopes[{index}].id: {scope_id!r} is already used by "
                    f"scopes[{seen_ids[scope_id]}]"
                )
            else:
                seen_ids[scope_id] = index
        seen_repos: dict[str, int] = {}
        for repo_index, entry in enumerate(_items(scope.get("repos"))):
            rule = _mapping(entry)
            repo = rule.get("repo") if rule is not None else None
            if not isinstance(repo, str):
                continue
            key = repo.casefold()
            if key in seen_repos:
                problems.append(
                    f"scopes[{index}].repos[{repo_index}].repo: {repo!r} is already listed "
                    f"at scopes[{index}].repos[{seen_repos[key]}]; merge their paths"
                )
            else:
                seen_repos[key] = repo_index
    return problems


def _workspace_problems(document: object) -> list[str]:
    """Find every workspace scope after the first, and every team scope on a team taken.

    A workspace has one hub SME, and a team has one team hub SME.

    Args:
        document: The parsed document, of any shape.

    Returns:
        One line per extra workspace scope or repeated team scope.
    """
    root = _mapping(document)
    if root is None:
        return []
    first: dict[tuple[str, str], int] = {}
    problems: list[str] = []
    for index, item in enumerate(_items(root.get("scopes"))):
        tracker = _tracker_of(item)
        if tracker is None:
            continue
        kind, key = tracker
        if (kind, key) not in first:
            first[kind, key] = index
        elif kind == TrackerScopeKind.WORKSPACE.value:
            problems.append(
                f"scopes[{index}].tracker: the workspace is already configured by "
                f"scopes[{first[kind, key]}]; a manifest holds one workspace scope"
            )
        else:
            problems.append(
                f"scopes[{index}].tracker: team {key!r} is already opted in by "
                f"scopes[{first[kind, key]}]; a manifest holds one team scope per team"
            )
    return problems


def _tracker_of(item: object) -> tuple[str, str] | None:
    """Read the singleton key of a workspace or team scope in a parsed document.

    Args:
        item: One parsed entry of `scopes`, of any shape.

    Returns:
        `("workspace", "")` for a workspace scope, `("team", <casefolded key>)` for a team
        scope with a string id, and None for anything else.
    """
    scope = _mapping(item)
    tracker = _mapping(scope.get("tracker")) if scope is not None else None
    if tracker is None:
        return None
    kind = tracker.get("kind")
    if kind == TrackerScopeKind.WORKSPACE.value:
        return (TrackerScopeKind.WORKSPACE.value, "")
    team = tracker.get("id")
    if kind == TrackerScopeKind.TEAM.value and isinstance(team, str):
        return (TrackerScopeKind.TEAM.value, team.casefold())
    return None


def _sort_key(error: ValidationError) -> tuple[tuple[str, ...], str]:
    """Order schema errors by where they are in the document, then by message.

    Args:
        error: The schema error.

    Returns:
        A key in which list indexes sort numerically.
    """
    parts = tuple(
        f"{part:09d}" if isinstance(part, int) else str(part) for part in error.absolute_path
    )
    return (parts, error.message)


def validate(document: Any) -> list[str]:  # noqa: ANN401
    """Check a parsed manifest document against the schema and the rules it cannot express.

    Args:
        document: The parsed YAML document, of any shape.

    Returns:
        Every problem found, one line each, in document order. Empty if valid.
    """
    if document is None:
        return ["manifest: the document is empty"]
    errors: list[ValidationError] = list(_validator().iter_errors(document))  # pyright: ignore[reportUnknownMemberType]
    return [
        *(_message(error) for error in sorted(errors, key=_sort_key)),
        *_duplicate_problems(document),
        *_traffic_problems(document),
        *_charter_problems(document),
        *_workspace_problems(document),
    ]


def _verification(definitions: dict[str, Any] | None) -> tuple[VerificationCheck, ...]:
    """Build check definitions from a validated `verification` mapping.

    Args:
        definitions: The mapping from check name to definition, or None if absent.

    Returns:
        The definitions, sorted by name.
    """
    return tuple(
        VerificationCheck(
            name=name,
            command=tuple(definition["command"]),
            timeout_seconds=definition.get("timeout_seconds", DEFAULT_CHECK_TIMEOUT_SECONDS),
            cwd=normalize_path(definition.get("cwd", "")),
        )
        for name, definition in sorted((definitions or {}).items())
    )


def _traffic(settings: dict[str, Any]) -> TrafficPolicy:
    """Build a scope's traffic policy from its validated `traffic` mapping.

    Args:
        settings: The mapping, empty if the scope left it out.

    Returns:
        The policy, with the defaults for every setting left out.
    """
    return TrafficPolicy(
        debounce=timedelta(
            seconds=settings.get("debounce_seconds", DEFAULT_TRAFFIC.debounce.total_seconds())
        ),
        max_delay=timedelta(
            seconds=settings.get("max_delay_seconds", DEFAULT_TRAFFIC.max_delay.total_seconds())
        ),
        max_wakes_per_hour=settings.get("max_wakes_per_hour", DEFAULT_TRAFFIC.max_wakes_per_hour),
        min_rewake_delay=timedelta(
            seconds=settings.get(
                "min_rewake_seconds", DEFAULT_TRAFFIC.min_rewake_delay.total_seconds()
            )
        ),
    )


def _turn_limits(settings: dict[str, Any]) -> TurnLimits:
    """Build a scope's per-turn limits from its validated `turn_limits` mapping.

    Args:
        settings: The mapping, empty if the scope left it out.

    Returns:
        The limits, with the defaults for every setting left out.
    """
    return TurnLimits(
        max_budget_usd=float(settings.get("max_budget_usd", DEFAULT_TURN_LIMITS.max_budget_usd))
    )


def _traffic_problems(document: object) -> list[str]:
    """Find traffic settings the schema cannot reject: a debounce past the max delay.

    Args:
        document: The parsed document, of any shape.

    Returns:
        One line per scope whose debounce exceeds its max delay.
    """
    root = _mapping(document)
    if root is None:
        return []
    problems: list[str] = []
    for index, item in enumerate(_items(root.get("scopes"))):
        scope = _mapping(item)
        traffic = _mapping(scope.get("traffic")) if scope is not None else None
        if traffic is None:
            continue
        debounce = traffic.get("debounce_seconds", DEFAULT_TRAFFIC.debounce // SECOND)
        max_delay = traffic.get("max_delay_seconds", DEFAULT_TRAFFIC.max_delay // SECOND)
        if (
            isinstance(debounce, int | float)
            and isinstance(max_delay, int | float)
            and debounce > max_delay
        ):
            problems.append(
                f"scopes[{index}].traffic: debounce_seconds {debounce} exceeds "
                f"max_delay_seconds {max_delay}"
            )
    return problems


def _target_problem(target: object, hosts: list[str]) -> str | None:
    """Check a charter's target URL against its allow list.

    Args:
        target: The `target_url` value, of any type.
        hosts: The `allowed_hosts` entries that are strings.

    Returns:
        The problem, or None if the target is an http or https URL without credentials
        on an allowed host, or is not a string, which the schema reports.
    """
    if not isinstance(target, str):
        return None
    try:
        host = web_host(target)
    except ValueError as error:
        return f"target_url {error}"
    if not any(host_matches(entry, host) for entry in hosts):
        return f"target_url host {host!r} is not in allowed_hosts"
    return None


def _duplicates(entries: list[object], key: str) -> list[str]:
    """Find entries of a list of mappings that repeat an earlier entry's key.

    Args:
        entries: The list, of any shape.
        key: The field that must be unique.

    Returns:
        One line per repeat, naming both indexes.
    """
    seen: dict[str, int] = {}
    problems: list[str] = []
    for index, entry in enumerate(entries):
        mapping = _mapping(entry)
        value = mapping.get(key) if mapping is not None else None
        if not isinstance(value, str):
            continue
        if value in seen:
            problems.append(f"[{index}].{key}: {value!r} is already used by [{seen[value]}]")
        else:
            seen[value] = index
    return problems


def _charter_problems(document: object) -> list[str]:
    """Find QA charter problems the schema cannot express.

    A charter's target must be on its allow list, its account names and forbidden ids
    must be unique, and its spend may not exceed the scope's per-turn limit.

    Args:
        document: The parsed document, of any shape.

    Returns:
        One line per problem.
    """
    root = _mapping(document)
    if root is None:
        return []
    problems: list[str] = []
    for index, item in enumerate(_items(root.get("scopes"))):
        scope = _mapping(item)
        charter = _mapping(scope.get("qa_charter")) if scope is not None else None
        if scope is None or charter is None:
            continue
        where = f"scopes[{index}].qa_charter"
        hosts = [host for host in _items(charter.get("allowed_hosts")) if isinstance(host, str)]
        target = _target_problem(charter.get("target_url"), hosts)
        if target is not None:
            problems.append(f"{where}: {target}")
        problems.extend(
            f"{where}.accounts{problem}"
            for problem in _duplicates(_items(charter.get("accounts")), "name")
        )
        problems.extend(
            f"{where}.forbidden{problem}"
            for problem in _duplicates(_items(charter.get("forbidden")), "id")
        )
        budget = _mapping(charter.get("budget"))
        limits = _mapping(scope.get("turn_limits")) or {}
        spend = budget.get("max_budget_usd") if budget is not None else None
        cap = limits.get("max_budget_usd", DEFAULT_TURN_LIMITS.max_budget_usd)
        if (
            isinstance(spend, int | float)
            and isinstance(cap, int | float)
            and not isinstance(spend, bool)
            and spend > cap
        ):
            problems.append(
                f"{where}.budget: max_budget_usd {spend} exceeds the scope's "
                f"turn_limits.max_budget_usd {cap}"
            )
    return problems


def _charter(settings: dict[str, Any] | None, limits: TurnLimits) -> QaCharter | None:
    """Build a scope's QA charter from its validated `qa_charter` mapping.

    Args:
        settings: The mapping, or None if the scope has no charter.
        limits: The scope's per-turn limits, whose budget is the charter's default spend.

    Returns:
        The charter, or None.
    """
    if settings is None:
        return None
    budget = settings["budget"]
    return QaCharter(
        target_url=settings["target_url"],
        allowed_hosts=tuple(settings["allowed_hosts"]),
        accounts=tuple(
            QaAccount(
                name=account["name"],
                secret=SecretRef(
                    store=SecretStore(account["secret"]["store"]), id=account["secret"]["id"]
                ),
                description=account.get("description", ""),
            )
            for account in settings.get("accounts", [])
        ),
        allowed_actions=tuple(QaAction(action) for action in settings["allowed_actions"]),
        forbidden=merge_forbidden(
            tuple(
                ForbiddenAction(
                    id=action["id"],
                    description=action["description"],
                    paths=tuple(action.get("paths", [])),
                )
                for action in settings.get("forbidden", [])
            )
        ),
        focus=tuple(settings.get("focus", [])),
        budget=QaBudget(
            max_tokens=budget["max_tokens"],
            max_minutes=budget["max_minutes"],
            max_pages=budget["max_pages"],
            max_budget_usd=float(budget.get("max_budget_usd", limits.max_budget_usd)),
        ),
    )


def _scope(scope: dict[str, Any]) -> Scope:
    """Build one scope from its validated mapping.

    Args:
        scope: The validated scope mapping.

    Returns:
        The scope.
    """
    limits = _turn_limits(scope.get("turn_limits", {}))
    return Scope(
        id=scope["id"],
        tracker=TrackerScope(
            kind=TrackerScopeKind(scope["tracker"]["kind"]), id=scope["tracker"]["id"]
        ),
        repos=tuple(
            RepoRule(
                repo=rule["repo"],
                paths=tuple(rule["paths"]),
                verification=_verification(rule.get("verification")),
            )
            for rule in scope["repos"]
        ),
        checks=tuple(scope["checks"]),
        autonomy=Autonomy(scope.get("autonomy", DEFAULT_AUTONOMY)),
        model=Model(scope["model"]),
        description=scope.get("description", ""),
        traffic=_traffic(scope.get("traffic", {})),
        turn_limits=limits,
        qa_charter=_charter(scope.get("qa_charter"), limits),
        enabled=scope.get("enabled", True),
        daily_budget_usd=(
            None if scope.get("daily_budget_usd") is None else float(scope["daily_budget_usd"])
        ),
    )


def _adhoc(settings: dict[str, Any]) -> AdhocSettings:
    """Build the ad-hoc SME's settings from its validated `adhoc` mapping.

    Args:
        settings: The mapping, empty if the manifest left it out.

    Returns:
        The settings, with the defaults for every setting left out.
    """
    return AdhocSettings(
        autonomy=Autonomy(settings.get("autonomy", DEFAULT_ADHOC_AUTONOMY)),
        model=Model(settings.get("model", Model.OPUS)),
        turn_limits=_turn_limits(settings.get("turn_limits", {})),
    )


def _escalation(settings: dict[str, Any]) -> EscalationSettings:
    """Build the escalation settings from their validated `escalation` mapping.

    Args:
        settings: The mapping, empty if the manifest left it out.

    Returns:
        The settings, with the defaults for every setting left out.
    """
    queue: dict[str, Any] = settings.get("human_action_queue", {})
    return EscalationSettings(
        human_action_queue=HumanActionQueue(
            team_key=queue.get("team"),
            title_prefix=queue.get("title_prefix", ""),
            project_id=queue.get("project"),
            labels=tuple(queue.get("labels", ())),
            priority=IssuePriority(queue.get("priority", IssuePriority.NONE)),
        ),
        answerers=frozenset(settings.get("answerers", ())),
    )


def _planning(settings: dict[str, Any]) -> PlanningSettings:
    """Build the planning settings from their validated `planning` mapping.

    Args:
        settings: The mapping, empty if the manifest left it out.

    Returns:
        The settings, with the defaults for every setting left out.
    """
    minutes = settings.get("consult_minutes")
    teams = frozenset(str(team) for team in settings.get("opted_out_teams", ()))
    if minutes is None:
        return PlanningSettings(opted_out_teams=teams)
    return PlanningSettings(consult_timeout=timedelta(minutes=int(minutes)), opted_out_teams=teams)


def _merge(settings: dict[str, Any]) -> tuple[tuple[str, MergeConventions], ...]:
    """Build each repository's merge conventions from the `merge` block.

    Args:
        settings: The validated block, by repository.

    Returns:
        Each repository's conventions, by lower-case `owner/name`, in name order.
    """
    defaults = MergeConventions()
    built = {
        repo.lower(): MergeConventions(
            method=MergeMethod(conventions.get("method", defaults.method)),
            release_heads=frozenset(conventions.get("release_heads", defaults.release_heads)),
            delete_branch=bool(conventions.get("delete_branch", defaults.delete_branch)),
            title_issue_key=bool(conventions.get("title_issue_key", defaults.title_issue_key)),
            body_lines=tuple(conventions.get("body_lines", defaults.body_lines)),
        )
        for repo, conventions in settings.items()
    }
    return tuple(sorted(built.items()))


def _build(document: dict[str, Any]) -> Manifest:
    """Build a manifest from a document that has passed `validate`.

    Args:
        document: The validated document.

    Returns:
        The manifest.
    """
    return Manifest(
        version=document["version"],
        scopes=tuple(_scope(scope) for scope in document["scopes"]),
        verification=_verification(document.get("verification")),
        adhoc=_adhoc(document.get("adhoc", {})),
        escalation=_escalation(document.get("escalation", {})),
        merge=_merge(document.get("merge", {})),
        planning=_planning(document.get("planning", {})),
    )


def parse_manifest(text: str, source: str = "manifest") -> Manifest:
    """Parse and validate manifest YAML.

    Args:
        text: The YAML text.
        source: Where the text came from, to prefix each problem with.

    Returns:
        The validated manifest.

    Raises:
        ManifestError: If the text is not YAML or the manifest is invalid, with every
            problem found.
    """
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ManifestError([f"{source}: not valid YAML: {error}"]) from None
    problems = validate(document)
    if problems:
        raise ManifestError([f"{source}: {problem}" for problem in problems])
    return _build(document)


def scope_budget_problems(manifest: Manifest, ceiling_usd: float | None) -> list[str]:
    """Find opted-in scope budgets that the global daily ceiling cannot cover.

    Args:
        manifest: The manifest.
        ceiling_usd: The global daily ceiling, in US dollars, or None for no ceiling.

    Returns:
        One line if the opted-in scopes' budgets add up to more than the ceiling, which
        names the total and the ceiling. Empty when they fit or there is no ceiling.
    """
    budgets = [
        scope.daily_budget_usd
        for scope in manifest.opted_in().scopes
        if scope.daily_budget_usd is not None
    ]
    total = sum(budgets)
    if ceiling_usd is None or total <= ceiling_usd:
        return []
    problem = (
        f"scope daily budgets add up to ${total:,.2f}, more than the global daily ceiling "
        f"daily_budget_usd ${ceiling_usd:,.2f}"
    )
    return [problem]


def load_manifest(path: Path) -> Manifest:
    """Read, parse and validate a manifest file.

    Args:
        path: The manifest file.

    Returns:
        The validated manifest.

    Raises:
        ManifestError: If the file cannot be read or the manifest is invalid, with every
            problem found.
    """
    if not path.exists():
        raise ManifestError([f"{path} does not exist"])
    if not path.is_file():
        raise ManifestError([f"{path} is not a file"])
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ManifestError([f"{path} is not UTF-8 text"]) from None
    except OSError as error:
        raise ManifestError([f"cannot read {path}: {error.strerror}"]) from None
    return parse_manifest(text, str(path))
