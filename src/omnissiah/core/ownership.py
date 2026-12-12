"""The ownership config: which tracker teams own which repositories and paths.

The ownership config lives in Omnissiah's own config store, never in a product
repository, and is edited without code review by its owner or a principal the owner
designates (Decision, Tyler, 2026-12-10). It is a YAML document validated against
`ownership.schema.json`, which ships in this package.

Example, with one area whose tracker team owns several repositories:
    ```yaml
    version: 1
    owner: alice
    writers: [bob]
    mention_aliases: [omni]
    areas:
      - id: platform
        teams: [PLAT]
        repos:
          - repo: example/terraform-modules
          - repo: example/python-lib
            paths: ["src/**"]
    ```

The config holds team to repository ownership only. Projects churn every few weeks and
many share one repository, so which project works a change is learned at runtime from
the paths its linked pull requests touch (`omnissiah.core.footprints`), never written
here. An area's SMEs are the manifest team scopes that report to its teams and the
project scopes those derive. A ticket in a project goes to that project's scope; a ticket
in an area team that sits in no project goes to the team scope. A path goes to the area
whose repository rule has the most specific matching glob; a rule with no `paths` owns
the whole repository. The keys `scopes`, `default_scope` and a repository rule's `scope`
were removed, and a config that still holds them is refused with each one named. A stored
version that still holds them is rewritten without them (`migrate_removed_keys`).

Two areas may not hold globs that can match the same path in the same repository unless
both rules say `shared: true`. Only people may write the config: an SME never can, for its
own scope or another's, and proposes a change by filing a ticket instead. The forge's own
rules, such as CODEOWNERS and rulesets, are not read or changed by any of this; they stay
the hard floor beneath it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING, Any, cast

import yaml
from jsonschema import Draft202012Validator

from omnissiah.core.manifest import (
    RECURSIVE,
    TrackerScope,
    TrackerScopeKind,
    matches,
    normalize_path,
    specificity,
)
from omnissiah.core.rules import (
    DEFAULT_CACHE_SECONDS,
    DEFAULT_MAX_BYTES,
    RuleSettings,
    RuleSource,
    RuleSourceKind,
)
from omnissiah.core.team_scopes import deriving_team
from omnissiah.core.tool_profiles import (
    CredentialRef,
    CredentialRefKind,
    McpServerGrant,
    ToolProfile,
    ToolSettings,
    reserved_env,
    runs_programs,
)
from omnissiah.observability.redaction import is_sensitive_name

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from jsonschema.exceptions import ValidationError

    from omnissiah.core.manifest import Manifest, Scope

OWNERSHIP_VERSION = 1
SCHEMA_RESOURCE = "ownership.schema.json"
SOURCE = "ownership config"
REMOVED_AREA_KEYS = ("scopes", "default_scope")
REMOVED_RULE_KEY = "scope"
REMOVED_REASON = (
    "removed; the config holds team to repository ownership only, and the project that "
    "works a change is learned from the paths its linked pull requests touch"
)
SME_WRITE_REFUSED = (
    "an SME cannot write the ownership config, for its own scope or another's; "
    "file a ticket to propose the change"
)


class OwnershipError(Exception):
    """The ownership config could not be parsed or is invalid.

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


class WriteRefusedError(Exception):
    """A principal tried to write the ownership config without the right to."""


class PrincipalKind(StrEnum):
    """Whether a principal is a person or an agent."""

    PERSON = "person"
    AGENT = "agent"


@dataclass(frozen=True, slots=True)
class Principal:
    """Who is writing the ownership config.

    Attributes:
        id: The principal's identifier, as named in `owner` and `writers`.
        kind: Whether it is a person or an agent, such as an SME. Required, so that no
            caller is taken for a person by default.
    """

    id: str
    kind: PrincipalKind


@dataclass(frozen=True, slots=True)
class AreaRepo:
    """The paths an area owns in one repository.

    Attributes:
        repo: The repository as `owner/name`.
        paths: The path globs, as written; `**` when the rule names none.
        shared: Whether another area may own overlapping paths here.
    """

    repo: str
    paths: tuple[str, ...] = (RECURSIVE,)
    shared: bool = False


@dataclass(frozen=True, slots=True)
class Area:
    """One area: tracker teams and the repositories they own.

    Attributes:
        id: The unique area id.
        teams: The tracker team keys the area owns.
        repos: The repositories and paths the area owns.
        description: A human-readable summary, or an empty string.
        rules: The operating rule sources the area's SMEs read.
    """

    id: str
    teams: tuple[str, ...]
    repos: tuple[AreaRepo, ...] = ()
    description: str = ""
    rules: tuple[RuleSource, ...] = ()


@dataclass(frozen=True, slots=True)
class OwnershipConfig:
    """A validated ownership config.

    Attributes:
        version: The format version.
        owner: The principal that owns the config.
        writers: The principals the owner designates to write it.
        areas: The areas, in document order.
        rules: The workspace operating rule sources and the limits on reading them.
        tools: The tool and credential profiles, and which scope uses which.
        mention_aliases: The extra handles, without `@`, that summon Omnissiah as its
            own handle does, such as `omni`. See `omnissiah.core.mentions`.
    """

    version: int
    owner: str
    writers: tuple[str, ...] = ()
    areas: tuple[Area, ...] = ()
    rules: RuleSettings = field(default_factory=RuleSettings)
    tools: ToolSettings = field(default_factory=ToolSettings)
    mention_aliases: tuple[str, ...] = ()

    def may_write(self, principal: Principal) -> bool:
        """Tell whether a principal may write this config.

        Args:
            principal: The writer.

        Returns:
            True for the owner and the designated writers, when they are people.
        """
        if principal.kind is not PrincipalKind.PERSON:
            return False
        return principal.id == self.owner or principal.id in self.writers

    def area_of_team(self, team_key: str) -> Area | None:
        """Find the area that owns a tracker team.

        Args:
            team_key: The team key, such as `OMNI`, matched case-insensitively.

        Returns:
            The first area listing the team, or None.
        """
        target = team_key.casefold()
        for area in self.areas:
            if any(team.casefold() == target for team in area.teams):
                return area
        return None

    def area(self, area_id: str) -> Area:
        """Look up an area by id.

        Args:
            area_id: The area id.

        Returns:
            The area.

        Raises:
            KeyError: If no area has that id.
        """
        for area in self.areas:
            if area.id == area_id:
                return area
        raise KeyError(area_id)

    def team_scopes(self, area: Area, manifest: Manifest) -> tuple[Scope, ...]:
        """List the manifest team scopes that report to an area's teams.

        Args:
            area: The area.
            manifest: The scope manifest.

        Returns:
            The team scopes, in the order the area lists its teams.
        """
        found: list[Scope] = []
        for team in area.teams:
            found.extend(
                scope
                for scope in manifest.scopes
                if scope.tracker.kind is TrackerScopeKind.TEAM
                and scope.tracker.id.casefold() == team.casefold()
            )
        return tuple(found)

    def team_scope(self, team_key: str, manifest: Manifest) -> Scope | None:
        """Find the team scope of the area that owns a tracker team.

        Args:
            team_key: The team key, matched case-insensitively.
            manifest: The scope manifest.

        Returns:
            The team scope reporting to that team when an area owns it, otherwise the
            area's first team scope, or None when no area owns the team or it has none.
        """
        area = self.area_of_team(team_key)
        if area is None:
            return None
        scopes = self.team_scopes(area, manifest)
        own = [scope for scope in scopes if scope.tracker.id.casefold() == team_key.casefold()]
        return next(iter(own or scopes), None)

    def area_scopes(self, area: Area, manifest: Manifest) -> tuple[Scope, ...]:
        """List the scopes that work an area: its team scopes and the scopes they derive.

        Args:
            area: The area.
            manifest: The scope manifest, with any derived scopes.

        Returns:
            The team scopes, then the derived project scopes in manifest order.
        """
        teams = self.team_scopes(area, manifest)
        ids = {scope.id for scope in teams}
        derived = tuple(scope for scope in manifest.scopes if scope.derived_from in ids)
        return (*teams, *derived)

    def area_of_scope(self, scope_id: str, manifest: Manifest) -> Area | None:
        """Find the area a scope works, through the team its team scope reports to.

        Args:
            scope_id: A scope id, derived or not, and present in the manifest or not.
            manifest: The scope manifest.

        Returns:
            The area owning the team of the scope's team scope, or None for a scope that
            is not a team scope and was not derived from one.
        """
        known = {scope.id: scope for scope in manifest.scopes}
        scope = known.get(scope_id)
        if scope is not None and scope.derived_from is not None:
            scope = known.get(scope.derived_from)
        elif scope is None:
            scope = deriving_team(manifest, scope_id)
        if scope is None or scope.tracker.kind is not TrackerScopeKind.TEAM:
            return None
        return self.area_of_team(scope.tracker.id)

    def route_issue(self, team_key: str, project_id: str | None, manifest: Manifest) -> str | None:
        """Pick the scope that works a ticket, by its project first and its team second.

        Args:
            team_key: The ticket's team key.
            project_id: The tracker project the ticket is in, or None.
            manifest: The scope manifest, which names each scope's tracker project, with
                any scopes a team scope derived.

        Returns:
            For a team an area owns, the scope whose tracker project holds the ticket,
            otherwise the team scope; None when no area owns the team or neither exists.
        """
        if self.area_of_team(team_key) is None:
            return None
        if project_id is not None:
            target = TrackerScope(TrackerScopeKind.PROJECT, project_id)
            for scope in manifest.scopes:
                if scope.tracker == target:
                    return scope.id
        team = self.team_scope(team_key, manifest)
        return None if team is None else team.id

    def areas_of(self, repo: str, path: str) -> frozenset[str]:
        """Find the areas that own one path.

        Args:
            repo: The repository as `owner/name`, matched case-insensitively.
            path: The repository-relative path.

        Returns:
            The ids of the areas whose rules hold the most specific matching glob. Several
            when shared rules tie, and none when no area rule matches.
        """
        target = repo.casefold()
        normalized = normalize_path(path)
        best: tuple[int, int, int, int] | None = None
        winners: set[str] = set()
        for area in self.areas:
            for rule in area.repos:
                if rule.repo.casefold() != target:
                    continue
                for pattern in rule.paths:
                    if not matches(pattern, normalized):
                        continue
                    rank = specificity(pattern)
                    if best is None or rank > best:
                        best, winners = rank, {area.id}
                    elif rank == best:
                        winners.add(area.id)
        return frozenset(winners)

    def path_areas(self, repo: str, paths: Iterable[str]) -> frozenset[str]:
        """Find the areas that own any of several paths.

        Args:
            repo: The repository as `owner/name`.
            paths: The repository-relative paths, such as a pull request's changed files.

        Returns:
            The union of `areas_of` over the paths.
        """
        found: set[str] = set()
        for path in paths:
            found |= self.areas_of(repo, path)
        return frozenset(found)


def authorize_write(
    current: OwnershipConfig | None, proposed: OwnershipConfig, principal: Principal
) -> None:
    """Refuse a write the principal has no right to make.

    An agent never writes. With no config yet, the writer becomes its owner and must name
    themselves as `owner`. Otherwise the writer must be the owner or a designated writer,
    and only the owner may change who owns or writes the config.

    Args:
        current: The config in force, or None if the store is empty.
        proposed: The config the principal wants in force.
        principal: Who is writing.

    Raises:
        WriteRefusedError: If the write is not allowed, saying why.
    """
    if principal.kind is not PrincipalKind.PERSON:
        raise WriteRefusedError(SME_WRITE_REFUSED)
    if current is None:
        if proposed.owner != principal.id:
            msg = f"the first ownership config must name its writer {principal.id!r} as owner"
            raise WriteRefusedError(msg)
        return
    if not current.may_write(principal):
        msg = (
            f"{principal.id!r} is neither the owner nor a designated writer of the ownership config"
        )
        raise WriteRefusedError(msg)
    changes_writers = (proposed.owner, set(proposed.writers)) != (
        current.owner,
        set(current.writers),
    )
    if changes_writers and principal.id != current.owner:
        msg = "only the owner may change who owns or writes the ownership config"
        raise WriteRefusedError(msg)


@cache
def schema_text() -> str:
    """Read the published JSON Schema for the ownership config.

    Returns:
        The schema document as JSON text.
    """
    return resources.files(__package__).joinpath(SCHEMA_RESOURCE).read_text(encoding="utf-8")


@cache
def _validator() -> Draft202012Validator:
    """Build the schema validator once.

    Returns:
        A validator for the published schema.
    """
    return Draft202012Validator(json.loads(schema_text()))


def _message(error: ValidationError) -> str:
    """Render a schema error as one line with its location.

    Args:
        error: The schema error.

    Returns:
        A line such as `areas[0].teams: [] should be non-empty`.
    """
    location = ""
    for part in error.absolute_path:
        location += f"[{part}]" if isinstance(part, int) else f".{part}"
    location = location.removeprefix(".") or SOURCE
    if error.validator == "pattern" and isinstance(error.schema, dict):
        title = error.schema.get("title", "value")
        return f"{location}: {error.instance!r} is not a valid {title}"
    return f"{location}: {error.message}"


def _build(document: dict[str, Any]) -> OwnershipConfig:
    """Build a config from a document that has passed the schema.

    Args:
        document: The validated document.

    Returns:
        The config.
    """
    areas: list[Area] = []
    for area in document.get("areas", []):
        repos = tuple(
            AreaRepo(
                repo=rule["repo"],
                paths=tuple(rule.get("paths", [RECURSIVE])),
                shared=rule.get("shared", False),
            )
            for rule in area.get("repos", [])
        )
        areas.append(
            Area(
                id=area["id"],
                teams=tuple(area["teams"]),
                repos=repos,
                description=area.get("description", ""),
                rules=_sources(area.get("rules", [])),
            )
        )
    settings = document.get("rules", {})
    return OwnershipConfig(
        version=document["version"],
        owner=document["owner"],
        writers=tuple(document.get("writers", [])),
        areas=tuple(areas),
        rules=RuleSettings(
            workspace=_sources(settings.get("workspace", [])),
            gotchas=_sources(settings.get("gotchas", [])),
            max_bytes=settings.get("max_bytes", DEFAULT_MAX_BYTES),
            cache_seconds=settings.get("cache_seconds", DEFAULT_CACHE_SECONDS),
        ),
        tools=_tools(document.get("tools", {})),
        mention_aliases=tuple(document.get("mention_aliases", [])),
    )


def _tools(document: dict[str, Any]) -> ToolSettings:
    """Build the tool settings from a validated `tools` block.

    Args:
        document: The block, or an empty mapping when the config has none.

    Returns:
        The profiles and the scope each one serves.
    """
    profiles = {
        name: ToolProfile(
            name=name,
            binaries=frozenset(entry.get("binaries", [])),
            mcp_servers=tuple(
                McpServerGrant(server, tuple(spec["command"]))
                for server, spec in sorted(entry.get("mcp_servers", {}).items())
            ),
            env=dict(entry.get("env", {})),
            secrets={
                variable: _credential(ref) for variable, ref in entry.get("secrets", {}).items()
            },
        )
        for name, entry in document.get("profiles", {}).items()
    }
    return ToolSettings(profiles=profiles, scopes=dict(document.get("scopes", {})))


def _credential(entry: dict[str, Any]) -> CredentialRef:
    """Build a credential reference from a validated entry.

    Args:
        entry: Either `{env: NAME}` or `{command: [argv...]}`.

    Returns:
        The reference.
    """
    if "env" in entry:
        return CredentialRef(CredentialRefKind.ENV, (entry["env"],))
    return CredentialRef(CredentialRefKind.COMMAND, tuple(entry["command"]))


def tool_problems(tools: ToolSettings) -> list[str]:
    """Find what the schema cannot express about the tool profiles.

    Args:
        tools: The tool settings.

    Returns:
        One line per scope naming an unknown profile, per variable Omnissiah manages,
        per literal variable whose name marks it as a credential, which belongs under
        `secrets` as a reference instead, and per granted program that runs other
        programs.
    """
    problems = [
        f"tools.scopes.{scope}: profile {name!r} is not defined"
        for scope, name in sorted(tools.scopes.items())
        if name not in tools.profiles
    ]
    for name, profile in sorted(tools.profiles.items()):
        where = f"tools.profiles.{name}"
        problems.extend(
            f"{where}: variable {variable!r} is managed by Omnissiah or runs code, "
            "so it cannot be granted"
            for variable in sorted({*profile.env, *profile.secrets})
            if reserved_env(variable)
        )
        problems.extend(
            f"{where}.env.{variable}: a credential's value never goes in the config; "
            "name it under secrets as an env or command reference"
            for variable in sorted(profile.env)
            if is_sensitive_name(variable)
        )
        problems.extend(
            f"{where}: variable {variable!r} is under both env and secrets"
            for variable in sorted(profile.env.keys() & profile.secrets.keys())
        )
        problems.extend(
            f"{where}.binaries: {binary!r} runs other programs, so granting it grants "
            "everything; grant the programs it would run instead"
            for binary in sorted(profile.binaries)
            if runs_programs(binary)
        )
    return problems


def _sources(entries: list[dict[str, str]]) -> tuple[RuleSource, ...]:
    """Build rule sources from validated schema entries.

    Args:
        entries: The `rules` entries, each naming a file, a URL or a tracker document.

    Returns:
        The sources, in document order.
    """
    sources: list[RuleSource] = []
    for entry in entries:
        title = entry.get("title", "")
        if "file" in entry:
            sources.append(RuleSource(RuleSourceKind.FILE, entry["file"], title=title))
        elif "url" in entry:
            sources.append(RuleSource(RuleSourceKind.URL, entry["url"], title=title))
        else:
            sources.append(
                RuleSource(
                    RuleSourceKind.DOCUMENT, entry["document"], entry["project"], title=title
                )
            )
    return tuple(sources)


def _area_problems(config: OwnershipConfig) -> list[str]:
    """Find what the schema cannot express inside each area and across areas.

    Args:
        config: The config built from a schema-valid document.

    Returns:
        One line per duplicate area id, team claimed twice, and overlap between two
        areas' paths.
    """
    problems: list[str] = []
    seen_ids: set[str] = set()
    team_owner: dict[str, str] = {}
    for index, area in enumerate(config.areas):
        where = f"areas[{index}]"
        if area.id in seen_ids:
            problems.append(f"{where}.id: {area.id!r} is already used by another area")
        seen_ids.add(area.id)
        for team in area.teams:
            key = team.casefold()
            if key in team_owner and team_owner[key] != area.id:
                problems.append(
                    f"{where}.teams: team {team!r} is already owned by area {team_owner[key]!r}"
                )
            team_owner.setdefault(key, area.id)
    return [*problems, *overlap_problems(config), *tool_problems(config.tools)]


def overlap_problems(config: OwnershipConfig) -> list[str]:
    """Find paths two areas both claim in one repository without both marking them shared.

    Args:
        config: The config.

    Returns:
        One line per pair of overlapping globs, naming both areas and the repository.
    """
    problems: list[str] = []
    claims = [(area, rule) for area in config.areas for rule in area.repos]
    for first_index, (first_area, first) in enumerate(claims):
        for second_area, second in claims[first_index + 1 :]:
            if first_area.id == second_area.id or first.repo.casefold() != second.repo.casefold():
                continue
            if first.shared and second.shared:
                continue
            problems.extend(
                f"{first.repo}: areas {first_area.id!r} ({mine!r}) and {second_area.id!r} "
                f"({theirs!r}) both own paths there; give each area its own paths, or mark "
                "both repository rules `shared: true`"
                for mine in first.paths
                for theirs in second.paths
                if globs_overlap(mine, theirs)
            )
    return problems


def globs_overlap(first: str, second: str) -> bool:
    """Tell whether some path matches both globs.

    Args:
        first: One glob, in the manifest's syntax.
        second: The other.

    Returns:
        True if at least one path matches both.
    """
    return _segments_overlap(tuple(first.split("/")), tuple(second.split("/")))


@cache
def _segments_overlap(first: tuple[str, ...], second: tuple[str, ...]) -> bool:
    """Tell whether two segment sequences can match the same path.

    A `**` segment matches zero or more whole segments; any other segment matches one.

    Args:
        first: One glob's segments.
        second: The other's.

    Returns:
        True if some path matches both.
    """
    if not first and not second:
        return True
    if first and first[0] == RECURSIVE:
        return _segments_overlap(first[1:], second) or (
            bool(second) and _segments_overlap(first, second[1:])
        )
    if second and second[0] == RECURSIVE:
        return _segments_overlap(first, second[1:]) or (
            bool(first) and _segments_overlap(first[1:], second)
        )
    if not first or not second:
        return False
    return _segment_overlap(first[0], second[0]) and _segments_overlap(first[1:], second[1:])


@cache
def _segment_overlap(first: str, second: str) -> bool:
    """Tell whether two one-segment globs can match the same name.

    Args:
        first: One segment glob, where `*` matches any run and `?` any one character.
        second: The other.

    Returns:
        True if some name matches both.
    """
    if not first and not second:
        return True
    if first and first[0] == "*":
        return _segment_overlap(first[1:], second) or (
            bool(second) and _segment_overlap(first, second[1:])
        )
    if second and second[0] == "*":
        return _segment_overlap(first, second[1:]) or (
            bool(first) and _segment_overlap(first[1:], second)
        )
    if not first or not second:
        return False
    compatible = first[0] == second[0] or "?" in {first[0], second[0]}
    return compatible and _segment_overlap(first[1:], second[1:])


def manifest_problems(config: OwnershipConfig, manifest: Manifest) -> list[str]:
    """Find tool profile scopes the manifest does not define.

    Args:
        config: The ownership config.
        manifest: The scope manifest.

    Returns:
        One line per scope given a tool profile that names no manifest scope.
    """
    known = {scope.id for scope in manifest.scopes}
    return [
        f"tools.scopes.{scope_id}: {scope_id!r} is not a scope in the manifest"
        for scope_id in sorted(config.tools.scopes)
        if scope_id not in known
    ]


def removed_key_problems(document: Any) -> list[str]:  # noqa: ANN401
    """Name every key a document still holds that the config format removed.

    Args:
        document: The parsed YAML document, of any shape.

    Returns:
        One line per area `scopes` or `default_scope` and per repository rule `scope`.
    """
    if not isinstance(document, dict):
        return []
    areas = cast("dict[str, Any]", document).get("areas")
    if not isinstance(areas, list):
        return []
    problems: list[str] = []
    for index, area in enumerate(cast("list[Any]", areas)):
        if not isinstance(area, dict):
            continue
        entry = cast("dict[str, Any]", area)
        problems.extend(
            f"areas[{index}].{key}: {REMOVED_REASON}" for key in REMOVED_AREA_KEYS if key in entry
        )
        rules = entry.get("repos")
        if not isinstance(rules, list):
            continue
        for rule_index, rule in enumerate(cast("list[Any]", rules)):
            if isinstance(rule, dict) and REMOVED_RULE_KEY in rule:
                problems.append(
                    f"areas[{index}].repos[{rule_index}].{REMOVED_RULE_KEY}: {REMOVED_REASON}"
                )
    return problems


def _without_removed_keys(document: Any) -> Any:  # noqa: ANN401
    """Copy a document without the keys the config format removed.

    Args:
        document: The parsed YAML document, of any shape.

    Returns:
        The document with no area `scopes` or `default_scope` and no rule `scope`.
    """
    if not isinstance(document, dict):
        return document
    copied = dict(cast("dict[str, Any]", document))
    areas = copied.get("areas")
    if not isinstance(areas, list):
        return copied
    cleaned: list[Any] = []
    for area in cast("list[Any]", areas):
        if not isinstance(area, dict):
            cleaned.append(area)
            continue
        entry = {
            key: value
            for key, value in cast("dict[str, Any]", area).items()
            if key not in REMOVED_AREA_KEYS
        }
        rules = entry.get("repos")
        if isinstance(rules, list):
            entry["repos"] = [_without_rule_scope(rule) for rule in cast("list[Any]", rules)]
        cleaned.append(entry)
    copied["areas"] = cleaned
    return copied


def _without_rule_scope(rule: Any) -> Any:  # noqa: ANN401
    """Copy a repository rule without its removed `scope` key.

    Args:
        rule: One entry of an area's `repos`, of any shape.

    Returns:
        The rule without `scope`, or the entry unchanged when it is not a mapping.
    """
    if not isinstance(rule, dict):
        return rule
    entries = cast("dict[str, Any]", rule).items()
    return {key: value for key, value in entries if key != REMOVED_RULE_KEY}


def validate(document: Any) -> list[str]:  # noqa: ANN401
    """Check a parsed ownership document against the schema and the cross-area rules.

    Args:
        document: The parsed YAML document, of any shape.

    Returns:
        Every problem found, one line each. Empty if valid.
    """
    if document is None:
        return [f"{SOURCE}: the document is empty"]
    removed = removed_key_problems(document)
    current = _without_removed_keys(document)
    errors: list[ValidationError] = list(_validator().iter_errors(current))  # pyright: ignore[reportUnknownMemberType]
    if errors:
        return [*removed, *sorted(_message(error) for error in errors)]
    return [*removed, *_area_problems(_build(cast("dict[str, Any]", current)))]


def parse_ownership(text: str, manifest: Manifest | None = None) -> OwnershipConfig:
    """Parse and validate ownership config YAML.

    Args:
        text: The YAML text.
        manifest: The scope manifest to check tool profile scopes against, or None to skip.

    Returns:
        The validated config.

    Raises:
        OwnershipError: If the text is not YAML or the config is invalid, with every
            problem found.
    """
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise OwnershipError([f"{SOURCE}: not valid YAML: {error}"]) from None
    problems = validate(document)
    if problems:
        raise OwnershipError(problems)
    config = _build(cast("dict[str, Any]", document))
    if manifest is not None and (missing := manifest_problems(config, manifest)):
        raise OwnershipError(missing)
    return config


def migrate_removed_keys(text: str) -> str | None:
    """Rewrite config text that still holds removed keys into the current, areas-only shape.

    Args:
        text: Stored config YAML, written before the keys were removed or after.

    Returns:
        The YAML without area `scopes`, `default_scope` and rule `scope` when the text held
        any and is valid without them, otherwise None.
    """
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not removed_key_problems(document):
        return None
    current = _without_removed_keys(document)
    if validate(current):
        return None
    return yaml.safe_dump(current, sort_keys=False, allow_unicode=True)  # pyright: ignore[reportUnknownMemberType]


def removed_key_paths(text: str) -> tuple[str, ...]:
    """Name where config text still holds keys the config format removed.

    Args:
        text: Config YAML.

    Returns:
        Each removed key's path, such as `areas[0].scopes`, or nothing for invalid YAML.
    """
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return ()
    return tuple(problem.split(": ", 1)[0] for problem in removed_key_problems(document))
