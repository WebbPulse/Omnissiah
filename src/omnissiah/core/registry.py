"""The SME registry: one SME for every open tracker project and initiative.

An SME's identity is the tracker project or initiative it stands for, so its agent ID is
derived from that alone. Manifest scopes attach code ownership, autonomy and model to the
SME of the tracker scope they report to; a tracker scope that no manifest scope names
still gets an SME, which runs with the default autonomy and model but starts paused, so
only the scopes the manifest names wake until an operator resumes another. A manifest
scope that is opted out (`enabled: false`) attaches to nothing, exactly as if it were not
listed: its tracker scope's SME is paused by the manifest unless another, opted-in scope
reports to it, so a summons on its issues goes to the ad-hoc SME.

An opted-in manifest scope that reports to the workspace gets the hub SME,
`workspace-<id>`, which the tracker never lists: the manifest alone opens it, and dropping
or opting out the scope retires it.

An opted-in manifest scope that reports to a tracker team likewise gets the team hub SME,
`team-<KEY>`, which the manifest alone opens; it takes summonses on the team's issues that
belong to no project. The team scope also derives a scope for each of the team's projects
that is not canceled, archived or opted out (`omnissiah.core.team_scopes`), so those
project SMEs start dormant with no per-project config. A completed project such a scope
covers stays open here, so its SME is kept rather than retired, whether its scope is
derived or written in the manifest.

Every registry also holds one ad-hoc SME, `ADHOC_AGENT_ID`, which a summons wakes when its
issue sits outside every enabled scope. It stands for no tracker scope, so no manifest
scope attaches to it, the manifest never pauses it and a sync never retires it; its
autonomy and model come from the manifest's `adhoc` block. An operator may still pause it.

`plan_sync` is pure: given what the tracker holds, the manifest and the current registry,
it returns the next registry and the changes that lead to it. `sync_registry` wires it to
a `Tracker` and a `RegistryStore`.

Field ownership keeps a sync from clobbering a running SME. A sync owns an SME's
definition (name, scope ids, children, autonomy, model) and its creation, retirement and
revival. The runner owns the session pointer and last wake, through `record_wake`, and
moves an SME between dormant, running and paused, through `set_status`. A pause carries
its origin: a sync owns a manifest pause, which it sets when an SME is created, revived or
dropped from the manifest and lifts when the manifest names it again; it never touches a
pause or resume an operator set.

The global kill switch, `KillSwitchState`, sits above every SME's own pause: while it is
engaged no SME runs, whatever its status.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from omnissiah.core.manifest import (
    DEFAULT_AUTONOMY,
    Autonomy,
    Model,
    TrackerScope,
    TrackerScopeKind,
)
from omnissiah.core.models import AgentId
from omnissiah.core.team_scopes import (
    ProjectPhase,
    TrackerScopeState,
    covered_projects,
    covered_scopes,
    derive_project_scopes,
    derived_scopes,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence
    from datetime import datetime

    from omnissiah.core.interfaces import RegistryStore, Tracker
    from omnissiah.core.manifest import AdhocSettings, Manifest, Scope
    from omnissiah.core.models import SessionRef

DEFAULT_MODEL = Model.OPUS
AUTONOMY_ORDER = tuple(Autonomy)
MODEL_PREFERENCE = tuple(Model)


@dataclass(frozen=True, slots=True)
class TrackerProject:
    """A project on the tracker.

    Attributes:
        project_id: The tracker's identifier for the project.
        name: The project's display name.
        state: Whether the project is open, closed or archived.
        phase: Whether the project is completed, canceled or neither. Active when the
            tracker does not say.
        team_keys: The keys of the teams the project belongs to.
        labels: The names of the project's labels.
    """

    project_id: str
    name: str
    state: TrackerScopeState = TrackerScopeState.OPEN
    phase: ProjectPhase = ProjectPhase.ACTIVE
    team_keys: frozenset[str] = frozenset()
    labels: frozenset[str] = frozenset()

    @property
    def tracker_scope(self) -> TrackerScope:
        """The project as a manifest tracker scope."""
        return TrackerScope(TrackerScopeKind.PROJECT, self.project_id)


@dataclass(frozen=True, slots=True)
class TrackerInitiative:
    """An initiative on the tracker, which groups projects.

    Attributes:
        initiative_id: The tracker's identifier for the initiative.
        name: The initiative's display name.
        state: Whether the initiative is open, closed or archived.
        project_ids: The projects the initiative contains.
        lead_team_key: The key of the team that leads the initiative, or None when the
            tracker does not say.
        parent_id: The initiative this one is a sub-initiative of, or None for a top-level
            initiative or a tracker without sub-initiatives.
    """

    initiative_id: str
    name: str
    state: TrackerScopeState = TrackerScopeState.OPEN
    project_ids: frozenset[str] = frozenset()
    lead_team_key: str | None = None
    parent_id: str | None = None

    @property
    def tracker_scope(self) -> TrackerScope:
        """The initiative as a manifest tracker scope."""
        return TrackerScope(TrackerScopeKind.INITIATIVE, self.initiative_id)


class PauseOrigin(StrEnum):
    """Why a paused SME is paused.

    Attributes:
        MANIFEST: No manifest scope names its tracker scope. A sync lifts it once one does.
        OPERATOR: An operator paused it. Only an operator resumes it.
    """

    MANIFEST = "manifest"
    OPERATOR = "operator"


@dataclass(frozen=True, slots=True)
class KillSwitchState:
    """The global kill switch, while it is engaged.

    An engaged switch stops every SME at once: no wake is claimed, and turns already
    running are cancelled with their wakes released, so they replay once it is released.
    Pollers keep queueing wakes meanwhile. It outlives a restart, unlike a usage-limit
    pause, and it is separate from every SME's own pause, which it neither sets nor lifts.

    Attributes:
        engaged_at: When it was engaged. Timezone-aware.
        reason: Why, as the operator gave it.
    """

    engaged_at: datetime
    reason: str


class SmeStatus(StrEnum):
    """What an SME is doing.

    Attributes:
        DORMANT: Waiting for a wake.
        RUNNING: Holding a lease and running a turn.
        PAUSED: Held by a human. Wakes queue up but do not run.
        RETIRED: Its project or initiative is closed, archived or gone. A sync revives it
            if the tracker scope reopens, with its session pointer intact.
    """

    DORMANT = "dormant"
    RUNNING = "running"
    PAUSED = "paused"
    RETIRED = "retired"


@dataclass(frozen=True, slots=True)
class Sme:
    """One SME's registry entry.

    Attributes:
        agent_id: The SME's agent ID, derived from its tracker scope by `sme_id`.
        tracker: The tracker project or initiative the SME stands for.
        name: The tracker scope's display name.
        status: What the SME is doing.
        autonomy: How far the SME may act alone.
        model: The model the SME runs on.
        scope_ids: The manifest scopes attached to the SME, sorted.
        children: For an initiative, the SMEs of its open projects, sorted. Empty for a
            project.
        session: The session to resume on the next wake, or None before the first turn.
        last_wake: When the SME last woke, or None if it never has.
        paused_by: Why the SME is paused, or None unless its status is `PAUSED`.
    """

    agent_id: AgentId
    tracker: TrackerScope
    name: str
    status: SmeStatus
    autonomy: Autonomy
    model: Model
    scope_ids: tuple[str, ...] = ()
    children: tuple[AgentId, ...] = ()
    session: SessionRef | None = None
    last_wake: datetime | None = None
    paused_by: PauseOrigin | None = None

    @property
    def listed(self) -> bool:
        """Whether any manifest scope is attached to the SME."""
        return bool(self.scope_ids)

    def same_definition(self, other: Sme) -> bool:
        """Report whether two entries agree on every sync-owned field but status.

        Args:
            other: The entry to compare with.

        Returns:
            True if identity, name, autonomy, model, scope ids and children all match.
        """
        return (
            self.agent_id == other.agent_id
            and self.tracker == other.tracker
            and self.name == other.name
            and self.autonomy == other.autonomy
            and self.model == other.model
            and self.scope_ids == other.scope_ids
            and self.children == other.children
        )


class ChangeKind(StrEnum):
    """How a sync changed one SME.

    Attributes:
        CREATED: A new tracker scope got a new SME, dormant if the manifest names it and
            paused by the manifest otherwise.
        UPDATED: The SME's definition changed. Its status is left alone, except that a
            manifest pause is set or lifted when the SME leaves or joins the manifest.
        RETIRED: The tracker scope closed, was archived or vanished.
        REVIVED: A retired SME's tracker scope is open again, so it is live again, dormant
            or paused as a new SME would be.
    """

    CREATED = "created"
    UPDATED = "updated"
    RETIRED = "retired"
    REVIVED = "revived"


@dataclass(frozen=True, slots=True)
class SmeChange:
    """One change a sync makes to the registry.

    Attributes:
        kind: What kind of change it is.
        after: The SME as the sync leaves it.
        before: The SME as the sync found it, or None when it is created.
    """

    kind: ChangeKind
    after: Sme
    before: Sme | None = None

    @property
    def agent_id(self) -> AgentId:
        """The changed SME's agent ID."""
        return self.after.agent_id


@dataclass(frozen=True, slots=True)
class RegistrySync:
    """The outcome of a sync.

    Attributes:
        smes: Every SME in the next registry, retired ones included, sorted by agent ID.
        changes: The changes from the current registry, sorted by agent ID.
        orphaned_scopes: Opted-in manifest scopes whose tracker scope is not open on the
            tracker, sorted. They attach to no SME until it is.
        derived: The project scopes the manifest's team scopes derived from the tracker,
            in manifest order.
        covered: The derived scopes and the manifest's own scopes marked completed because
            a team scope covers their completed project, in manifest order.
    """

    smes: tuple[Sme, ...]
    changes: tuple[SmeChange, ...]
    orphaned_scopes: tuple[str, ...] = field(default=())
    derived: tuple[Scope, ...] = field(default=())
    covered: tuple[Scope, ...] = field(default=())

    def sme(self, agent_id: AgentId) -> Sme:
        """Look up an SME in the next registry.

        Args:
            agent_id: The SME's agent ID.

        Returns:
            The SME.

        Raises:
            KeyError: If the registry has no such SME.
        """
        for sme in self.smes:
            if sme.agent_id == agent_id:
                return sme
        raise KeyError(agent_id)


def sme_id(tracker: TrackerScope) -> AgentId:
    """Derive the agent ID of the SME for a tracker scope.

    Args:
        tracker: The tracker project or initiative.

    Returns:
        `<kind>-<id>`, such as `project-OMNI`, which is unique per tracker scope.
    """
    return AgentId(f"{tracker.kind.value}-{tracker.id}")


ADHOC_TRACKER = TrackerScope(TrackerScopeKind.ADHOC, "summons")
ADHOC_AGENT_ID = sme_id(ADHOC_TRACKER)
ADHOC_NAME = "Ad-hoc summons"
WORKSPACE_NAME = "Workspace hub"
TEAM_NAME_PREFIX = "Team hub"


def adhoc_sme(settings: AdhocSettings) -> Sme:
    """Build the fresh ad-hoc SME a sync wants.

    Args:
        settings: The manifest's `adhoc` settings.

    Returns:
        The ad-hoc SME with no session, dormant, never paused by the manifest.
    """
    return Sme(
        agent_id=ADHOC_AGENT_ID,
        tracker=ADHOC_TRACKER,
        name=ADHOC_NAME,
        status=SmeStatus.DORMANT,
        autonomy=settings.autonomy,
        model=settings.model,
    )


def sme_tracker(agent_id: AgentId) -> TrackerScope | None:
    """Recover the tracker scope an SME's agent ID was derived from, inverting `sme_id`.

    Args:
        agent_id: The agent ID.

    Returns:
        The tracker project or initiative, or None if the ID was not made by `sme_id`.
    """
    kind, _, tracker_id = agent_id.partition("-")
    if not tracker_id or kind not in {member.value for member in TrackerScopeKind}:
        return None
    return TrackerScope(TrackerScopeKind(kind), tracker_id)


def combined_autonomy(
    scopes: Iterable[Scope], overrides: Mapping[str, Autonomy] | None = None
) -> Autonomy:
    """Pick the autonomy for an SME that several manifest scopes attach to.

    Args:
        scopes: The attached scopes.
        overrides: Runtime levels by scope id, each replacing that scope's manifest level,
            whether higher or lower.

    Returns:
        The least autonomy any of them grants, or `DEFAULT_AUTONOMY` if there are none.
    """
    replaced = overrides or {}
    levels = [AUTONOMY_ORDER.index(replaced.get(scope.id, scope.autonomy)) for scope in scopes]
    return AUTONOMY_ORDER[min(levels)] if levels else DEFAULT_AUTONOMY


def effective_autonomy(sme: Sme, manifest: Manifest, overrides: Mapping[str, Autonomy]) -> Autonomy:
    """Work out the autonomy an SME's tools enforce for a turn.

    Read this at the start of every turn, so a runtime override takes effect on the next
    turn without a sync, restart or redeploy.

    Args:
        sme: The SME.
        manifest: The current scope manifest.
        overrides: Runtime levels by scope id, from an `AutonomyOverrides` store.

    Returns:
        The combined level of the SME's scopes still in the manifest, overrides applied,
        or the SME's synced autonomy if none of its scopes is.
    """
    known = {scope.id: scope for scope in manifest.scopes}
    scopes = [known[scope_id] for scope_id in sme.scope_ids if scope_id in known]
    return combined_autonomy(scopes, overrides) if scopes else sme.autonomy


def combined_model(scopes: Iterable[Scope]) -> Model:
    """Pick the model for an SME that several manifest scopes attach to.

    Args:
        scopes: The attached scopes.

    Returns:
        The model earliest in `MODEL_PREFERENCE` that any of them names, or
        `DEFAULT_MODEL` if there are none.
    """
    ranks = [MODEL_PREFERENCE.index(scope.model) for scope in scopes]
    return MODEL_PREFERENCE[min(ranks)] if ranks else DEFAULT_MODEL


def _open_scopes(
    projects: Iterable[TrackerProject],
    initiatives: Iterable[TrackerInitiative],
    covered: Collection[TrackerScope] = frozenset(),
) -> tuple[dict[TrackerScope, str], dict[TrackerScope, tuple[AgentId, ...]]]:
    """Collect the open tracker scopes and each open initiative's open projects.

    Args:
        projects: Every project the tracker listed.
        initiatives: Every initiative the tracker listed.
        covered: The projects a team scope covers, which count as open even when closed.

    Returns:
        The display name of each open tracker scope, and the sorted child SME IDs of
        each open initiative.
    """
    names: dict[TrackerScope, str] = {}
    open_projects: set[str] = set()
    for project in projects:
        if project.state is TrackerScopeState.OPEN or project.tracker_scope in covered:
            names[project.tracker_scope] = project.name
            open_projects.add(project.project_id)
    children: dict[TrackerScope, tuple[AgentId, ...]] = {}
    for initiative in initiatives:
        if initiative.state is TrackerScopeState.OPEN:
            names[initiative.tracker_scope] = initiative.name
            children[initiative.tracker_scope] = tuple(
                sorted(
                    sme_id(TrackerScope(TrackerScopeKind.PROJECT, project_id))
                    for project_id in initiative.project_ids & open_projects
                )
            )
    return names, children


def _workspace_scopes(manifest: Manifest) -> dict[TrackerScope, str]:
    """Collect the workspace and team tracker scopes that opted-in hub scopes configure.

    The tracker never lists the workspace or a team as a scope, so the manifest alone opens
    their hub SMEs.

    Args:
        manifest: The scope manifest.

    Returns:
        Each hub SME's display name by its tracker scope, or nothing when no opted-in
        manifest scope reports to the workspace or a team.
    """
    names: dict[TrackerScope, str] = {}
    for scope in manifest.opted_in().scopes:
        if scope.tracker.kind is TrackerScopeKind.WORKSPACE:
            names[scope.tracker] = WORKSPACE_NAME
        elif scope.tracker.kind is TrackerScopeKind.TEAM:
            names[scope.tracker] = f"{TEAM_NAME_PREFIX} {scope.tracker.id}"
    return names


def _desired(
    tracker: TrackerScope,
    name: str,
    scopes: Sequence[Scope],
    children: tuple[AgentId, ...],
) -> Sme:
    """Build the fresh SME a sync wants for one open tracker scope.

    Args:
        tracker: The tracker scope.
        name: Its display name.
        scopes: The manifest scopes that report to it.
        children: Its child project SMEs, for an initiative.

    Returns:
        The SME with no session: dormant if any manifest scope reports to it, and paused
        by the manifest if none does.
    """
    return Sme(
        agent_id=sme_id(tracker),
        tracker=tracker,
        name=name,
        status=SmeStatus.DORMANT if scopes else SmeStatus.PAUSED,
        autonomy=combined_autonomy(scopes),
        model=combined_model(scopes),
        scope_ids=tuple(sorted(scope.id for scope in scopes)),
        children=children,
        paused_by=None if scopes else PauseOrigin.MANIFEST,
    )


def _kept_status(desired: Sme, existing: Sme) -> tuple[SmeStatus, PauseOrigin | None]:
    """Work out the status a definition update leaves a live SME in.

    Args:
        desired: The fresh SME the sync wants.
        existing: The SME in the current registry, which is not retired.

    Returns:
        The existing status and pause origin, with a manifest pause set when a dormant
        SME leaves the manifest and lifted when a manifest-paused SME joins it.
    """
    if existing.listed and not desired.listed and existing.status is SmeStatus.DORMANT:
        return SmeStatus.PAUSED, PauseOrigin.MANIFEST
    if desired.listed and existing.paused_by is PauseOrigin.MANIFEST:
        return SmeStatus.DORMANT, None
    return existing.status, existing.paused_by


def _reconcile(desired: Sme, existing: Sme | None) -> SmeChange | None:
    """Work out how one open tracker scope's SME changes.

    Args:
        desired: The fresh SME the sync wants, with no session.
        existing: The SME in the current registry, if any.

    Returns:
        The change, or None if the SME is already as wanted.
    """
    if existing is None:
        return SmeChange(ChangeKind.CREATED, desired)
    runtime = replace(desired, session=existing.session, last_wake=existing.last_wake)
    if existing.status is SmeStatus.RETIRED:
        return SmeChange(ChangeKind.REVIVED, runtime, existing)
    if existing.same_definition(desired):
        return None
    status, paused_by = _kept_status(desired, existing)
    updated = replace(runtime, status=status, paused_by=paused_by)
    return SmeChange(ChangeKind.UPDATED, updated, existing)


def plan_sync(
    projects: Iterable[TrackerProject],
    initiatives: Iterable[TrackerInitiative],
    manifest: Manifest,
    current: Iterable[Sme],
) -> RegistrySync:
    """Derive the next registry from the tracker, the manifest and the current registry.

    Every open project and initiative has exactly one SME, and the registry always holds
    the ad-hoc SME, which starts dormant and is never paused by the manifest or retired.
    A new project or initiative SME starts dormant if an opted-in manifest scope reports
    to it, and paused by the manifest if none does; an opted-out scope counts as
    unlisted. One that is closed, archived or no longer listed is retired, keeping its
    session pointer so that reopening it revives the same SME. A definition change leaves
    the SME's session and last wake alone, and its status too, except that a dormant SME
    dropped from the manifest is paused by it and a manifest-paused SME the manifest names
    is resumed. A pause or resume an operator set is never changed. Team scopes first
    derive a scope for each project they cover, which keeps a covered completed project's
    SME open, also when the manifest lists its scope itself; a covered project that is
    labelled out is paused by the manifest, and one that is canceled, archived or no
    longer listed is retired.

    Args:
        projects: Every project the tracker holds. Archived ones may be left out.
        initiatives: Every initiative the tracker holds. Archived ones may be left out.
        manifest: The scope manifest.
        current: The current registry, retired SMEs included.

    Returns:
        The next registry, the changes that lead to it, the opted-in manifest scopes that
        attach to no SME, and the project scopes team scopes derived.
    """
    projects = tuple(projects)
    manifest = derive_project_scopes(manifest, projects)
    covered = covered_projects(manifest, projects)
    names, children = _open_scopes(projects, initiatives, covered)
    names.update(_workspace_scopes(manifest))
    attached: dict[TrackerScope, list[Scope]] = {}
    orphaned: list[str] = []
    for scope in manifest.opted_in().scopes:
        if scope.tracker in names:
            attached.setdefault(scope.tracker, []).append(scope)
        else:
            orphaned.append(scope.id)
    existing = {sme.agent_id: sme for sme in current}
    next_registry = dict(existing)
    changes: list[SmeChange] = []
    live: set[AgentId] = set()
    wanted = [
        _desired(tracker, name, attached.get(tracker, []), children.get(tracker, ()))
        for tracker, name in names.items()
    ]
    for desired in (*wanted, adhoc_sme(manifest.adhoc)):
        live.add(desired.agent_id)
        change = _reconcile(desired, existing.get(desired.agent_id))
        if change is not None:
            changes.append(change)
            next_registry[change.agent_id] = change.after
    for agent_id, sme in existing.items():
        if agent_id not in live and sme.status is not SmeStatus.RETIRED:
            retired = replace(sme, status=SmeStatus.RETIRED)
            changes.append(SmeChange(ChangeKind.RETIRED, retired, sme))
            next_registry[agent_id] = retired
    return RegistrySync(
        smes=tuple(next_registry[agent_id] for agent_id in sorted(next_registry)),
        changes=tuple(sorted(changes, key=lambda change: change.agent_id)),
        orphaned_scopes=tuple(sorted(orphaned)),
        derived=derived_scopes(manifest),
        covered=covered_scopes(manifest),
    )


def merge_change(stored: Sme | None, change: SmeChange) -> Sme:
    """Work out what a store holds after applying one sync change.

    The sync's view of the session pointer and last wake may be stale by the time it is
    applied, so the stored ones always win. A definition update also keeps the stored
    status, which the runner or an operator may have moved since the sync read it, unless
    it still matches what the sync read, in which case a manifest pause the update sets
    or lifts takes effect.

    Args:
        stored: The SME the store holds now, if any.
        change: The change to apply.

    Returns:
        The SME to store.
    """
    if stored is None:
        return change.after
    status, paused_by = change.after.status, change.after.paused_by
    before = change.before
    if change.kind is ChangeKind.UPDATED and (
        before is None or (stored.status, stored.paused_by) != (before.status, before.paused_by)
    ):
        status, paused_by = stored.status, stored.paused_by
    return replace(
        change.after,
        status=status,
        paused_by=paused_by,
        session=stored.session,
        last_wake=stored.last_wake,
    )


def with_status(sme: Sme, status: SmeStatus) -> Sme:
    """Move a live SME between dormant, running and paused.

    This is how the runner and an operator move an SME, so a pause it sets is the
    operator's, and moving off paused clears the pause's origin.

    Args:
        sme: The SME.
        status: The status to move it to.

    Returns:
        The SME with its new status.

    Raises:
        ValueError: If the SME is retired, or `status` is `RETIRED`, since only a sync
            retires or revives an SME.
    """
    if status is SmeStatus.RETIRED:
        msg = "only a registry sync retires an SME"
        raise ValueError(msg)
    if sme.status is SmeStatus.RETIRED:
        msg = f"SME {sme.agent_id} is retired; only a registry sync revives it"
        raise ValueError(msg)
    paused_by = PauseOrigin.OPERATOR if status is SmeStatus.PAUSED else None
    return replace(sme, status=status, paused_by=paused_by)


def with_wake(sme: Sme, at: datetime, session: SessionRef | None) -> Sme:
    """Record that an SME woke, and the session it should resume next.

    Args:
        sme: The SME.
        at: When it woke. Must be timezone-aware.
        session: The session to resume next time, or None to keep the current pointer.

    Returns:
        The SME with its last wake and session pointer updated.

    Raises:
        ValueError: If `at` is naive, or `session` belongs to another agent.
    """
    if at.tzinfo is None:
        msg = "the wake time must be timezone-aware"
        raise ValueError(msg)
    if session is not None and session.agent_id != sme.agent_id:
        msg = f"session belongs to {session.agent_id}, not {sme.agent_id}"
        raise ValueError(msg)
    return replace(sme, last_wake=at, session=session or sme.session)


async def sync_registry(tracker: Tracker, store: RegistryStore, manifest: Manifest) -> RegistrySync:
    """Sync the stored registry with the tracker and the manifest.

    Args:
        tracker: The tracker to list projects and initiatives from.
        store: The registry to read and update.
        manifest: The scope manifest.

    Returns:
        The sync's outcome, after its changes are applied to the store.
    """
    projects = await tracker.list_projects()
    initiatives = await tracker.list_initiatives()
    current = await store.list_smes()
    result = plan_sync(projects, initiatives, manifest, current)
    await store.apply(result.changes)
    return result
