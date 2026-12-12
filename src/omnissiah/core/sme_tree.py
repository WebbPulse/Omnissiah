"""The SME tree: one root SME a human talks to, with team, initiative and project SMEs below.

The hierarchy comes from tracker state only; the manifest says which scopes exist, never
where they sit. The workspace scope's SME is the root and every other node has exactly one
parent:

- A project scope sits under the initiative scope whose tracker initiative holds its
  project, the first in tracker order when several do; the others are kept as `also_in`.
  Without one it sits under the team scope it was derived from
  (`omnissiah.core.team_scopes`) or whose team its project belongs to, else the team scope
  an initiative holding it maps to, else the root. A tracker project without teams can be
  given the teams of its issues with `with_issue_teams`. Every team scope of the manifest is
  matched, the first in manifest order winning.
- An initiative scope sits under the scope of the nearest initiative above it, so a
  sub-initiative sits under its parent initiative. Without one it sits under the team scope
  of the nearest initiative in its lineage whose lead team, else one of whose projects'
  teams, has a team scope, else the root. Levels without a scope are skipped.
- A team scope sits under the root.

A manifest without a workspace scope gets a stand-in root that no SME serves. Resolution is
pure and depends on no input order but the tracker's order of initiatives.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Final, TypedDict

from omnissiah.core.manifest import TrackerScopeKind

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence

    from omnissiah.core.manifest import Manifest, Scope
    from omnissiah.core.registry import TrackerInitiative, TrackerProject

ROOT_ID: Final = "root:workspace"
ROOT_NAME: Final = "Workspace"


class NodeKind(StrEnum):
    """What a node of the SME tree stands for.

    Attributes:
        ROOT: The workspace hub, which the human talks to.
        TEAM: A tracker team's hub.
        INITIATIVE: A tracker initiative.
        PROJECT: A tracker project.
    """

    ROOT = "root"
    TEAM = "team"
    INITIATIVE = "initiative"
    PROJECT = "project"


class NodeState(StrEnum):
    """Whether a node's SME takes work.

    Attributes:
        ACTIVE: The SME takes work.
        CONSULTANT: The SME's project is completed, so it only advises on what it shipped.
        OPTED_OUT: The scope is opted out of the manifest, so it has no SME at runtime.
        UNCONFIGURED: A stand-in root for a manifest without a workspace scope.
    """

    ACTIVE = "active"
    CONSULTANT = "consultant"
    OPTED_OUT = "opted_out"
    UNCONFIGURED = "unconfigured"


NODE_KINDS: Final = {
    TrackerScopeKind.WORKSPACE: NodeKind.ROOT,
    TrackerScopeKind.TEAM: NodeKind.TEAM,
    TrackerScopeKind.INITIATIVE: NodeKind.INITIATIVE,
    TrackerScopeKind.PROJECT: NodeKind.PROJECT,
}
NODE_LEVELS: Final = {
    NodeKind.ROOT: 0,
    NodeKind.TEAM: 1,
    NodeKind.INITIATIVE: 2,
    NodeKind.PROJECT: 3,
}
ROUTABLE: Final = frozenset({NodeState.ACTIVE})


class SmeTreeError(Exception):
    """The SME tree could not be built: a derived scope's team scope is missing.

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


class SmeNodeView(TypedDict):
    """A node and its subtree as plain JSON-ready data."""

    id: str
    name: str
    kind: str
    state: str
    children: list[SmeNodeView]


@dataclass(frozen=True, slots=True)
class SmeNode:
    """One node of the SME tree.

    Attributes:
        id: The scope id, or `ROOT_ID` for a stand-in root.
        name: The display name: the tracker's name when known, otherwise an identifier.
        kind: What the node stands for.
        state: Whether its SME takes work.
        parent_id: The parent's node id, or None for the root.
        scope_id: The manifest scope its SME serves, or None for a stand-in root.
        children: The child nodes, by level, then name, then id.
        also_in: The other initiative nodes that hold a project node's project, in tracker
            order, for consult fan-out. They are not parents.
    """

    id: str
    name: str
    kind: NodeKind
    state: NodeState
    parent_id: str | None
    scope_id: str | None
    children: tuple[SmeNode, ...] = ()
    also_in: tuple[str, ...] = ()

    def view(self) -> SmeNodeView:
        """Render the node and its subtree as plain data.

        Returns:
            The id, name, kind, state and children, recursively.
        """
        return SmeNodeView(
            id=self.id,
            name=self.name,
            kind=self.kind.value,
            state=self.state.value,
            children=[child.view() for child in self.children],
        )


@dataclass(frozen=True, slots=True)
class SmeTree:
    """The whole SME tree, with every node indexed by id.

    Attributes:
        root: The root node.
        nodes: Every node, root included, by node id.
    """

    root: SmeNode
    nodes: Mapping[str, SmeNode]

    def node(self, node_id: str) -> SmeNode:
        """Look up a node by id.

        Args:
            node_id: A scope id or `ROOT_ID`.

        Returns:
            The node.

        Raises:
            KeyError: If the tree has no such node.
        """
        return self.nodes[node_id]

    def ancestors(self, scope_id: str) -> tuple[SmeNode, ...]:
        """List the nodes above one node, nearest first.

        Args:
            scope_id: The node's id, usually a scope id.

        Returns:
            Its parent, the parent's parent and so on up to the root. Empty for the root.

        Raises:
            KeyError: If the tree has no such node.
        """
        found: list[SmeNode] = []
        parent_id = self.nodes[scope_id].parent_id
        while parent_id is not None:
            parent = self.nodes[parent_id]
            found.append(parent)
            parent_id = parent.parent_id
        return tuple(found)

    def nearest_owner(
        self, scope_ids: Iterable[str], states: Collection[NodeState] = ROUTABLE
    ) -> SmeNode | None:
        """Find the lowest SME that stands over every given node and takes work.

        Args:
            scope_ids: The nodes that own the work, such as the scopes that own a ticket's
                project or the paths it touches. Empty means the root alone.
            states: The states an SME may be in to take the work.

        Returns:
            The deepest node at or above all of them that a scope's SME serves in one of
            the states, or None when there is none, as with a stand-in root.

        Raises:
            KeyError: If the tree has no such node.
        """
        wanted = list(dict.fromkeys(scope_ids))
        chains = [(self.nodes[node_id], *self.ancestors(node_id)) for node_id in wanted]
        shared = chains[0] if chains else (self.root,)
        others = [{node.id for node in chain} for chain in chains[1:]]
        for node in shared:
            if not all(node.id in chain for chain in others):
                continue
            if node.scope_id is not None and node.state in states:
                return node
        return None

    def view(self) -> SmeNodeView:
        """Render the whole tree as plain data.

        Returns:
            The root's view, with every node below it.
        """
        return self.root.view()


@dataclass(frozen=True, slots=True)
class _Draft:
    """A node before its children are attached.

    Attributes:
        id: The node id.
        name: The display name.
        kind: What the node stands for.
        state: Whether its SME takes work.
        parent_id: The parent's node id, or None for the root.
        scope_id: The manifest scope its SME serves, or None.
        also_in: The other initiative nodes holding a project node's project.
    """

    id: str
    name: str
    kind: NodeKind
    state: NodeState
    parent_id: str | None
    scope_id: str | None
    also_in: tuple[str, ...] = ()


def _state(scope: Scope) -> NodeState:
    """Read whether a scope's SME takes work.

    Args:
        scope: The scope.

    Returns:
        Opted out when the scope is, consultant when its project is completed, else active.
    """
    if not scope.enabled:
        return NodeState.OPTED_OUT
    if scope.completed:
        return NodeState.CONSULTANT
    return NodeState.ACTIVE


@dataclass(frozen=True, slots=True)
class _Context:
    """What parent resolution reads besides the scope itself.

    Attributes:
        root_id: The root's node id.
        teams: The team scopes, in manifest order.
        projects: The tracker projects, by id.
        initiatives: The tracker initiatives, by id.
        holders: The initiative scope ids holding each project, in tracker order, by
            project id.
        initiative_scopes: The first initiative scope id, by sorted id, serving each tracker
            initiative, by initiative id.
    """

    root_id: str
    teams: tuple[Scope, ...]
    projects: Mapping[str, TrackerProject]
    initiatives: Mapping[str, TrackerInitiative]
    holders: Mapping[str, tuple[str, ...]]
    initiative_scopes: Mapping[str, str]

    def holders_of(self, scope: Scope) -> tuple[str, ...]:
        """List the initiative scopes that hold a project scope's project.

        Args:
            scope: The scope.

        Returns:
            Their ids in tracker order. Empty for a scope of another kind.
        """
        if scope.tracker.kind is not TrackerScopeKind.PROJECT:
            return ()
        return self.holders.get(scope.tracker.id, ())

    def team_of(self, keys: Iterable[str]) -> str | None:
        """Find the team scope whose team is among some tracker team keys.

        Args:
            keys: The team keys.

        Returns:
            The id of the first team scope in manifest order whose team is listed, or None
            when there is none.
        """
        wanted = {key.casefold() for key in keys}
        return next((team.id for team in self.teams if team.tracker.id.casefold() in wanted), None)

    def lineage(self, initiative_id: str) -> tuple[TrackerInitiative, ...]:
        """List an initiative and the initiatives above it, nearest first.

        Args:
            initiative_id: The tracker initiative's id.

        Returns:
            The initiative, its parent, the parent's parent and so on, stopping at an
            initiative the tracker did not list or one already seen. Empty when the
            initiative itself is not listed.
        """
        found: list[TrackerInitiative] = []
        seen: set[str] = set()
        current = self.initiatives.get(initiative_id)
        while current is not None and current.initiative_id not in seen:
            found.append(current)
            seen.add(current.initiative_id)
            parent_id = current.parent_id
            current = None if parent_id is None else self.initiatives.get(parent_id)
        return tuple(found)

    def initiative_team(self, initiative: TrackerInitiative) -> str | None:
        """Find the team scope an initiative maps back to.

        Args:
            initiative: The tracker initiative.

        Returns:
            The team scope of its lead team, else of a team owning one of its projects,
            or None when neither has a team scope.
        """
        lead = initiative.lead_team_key
        held = (self.projects.get(project_id) for project_id in sorted(initiative.project_ids))
        keys = [key for project in held if project is not None for key in sorted(project.team_keys)]
        return self.team_of(() if lead is None else (lead,)) or self.team_of(keys)

    def _initiative_parent(self, initiative_id: str) -> str:
        """Resolve an initiative scope's parent.

        Args:
            initiative_id: The tracker initiative's id.

        Returns:
            The nearest initiative above it that a scope serves, unless its lineage loops,
            else the team scope of the nearest initiative in its lineage that maps to one,
            else the root.
        """
        lineage = self.lineage(initiative_id)
        seen = {item.initiative_id for item in lineage}
        looped = bool(lineage) and lineage[-1].parent_id in seen
        for ancestor in () if looped else lineage[1:]:
            held = self.initiative_scopes.get(ancestor.initiative_id)
            if held is not None:
                return held
        teams = (self.initiative_team(item) for item in lineage)
        return next((team for team in teams if team is not None), self.root_id)

    def _project_team(self, project_id: str) -> str | None:
        """Find the team scope a project maps back to.

        Args:
            project_id: The tracker project's id.

        Returns:
            The team scope of one of its teams, else of the team an initiative holding it
            maps to, or None.
        """
        project = self.projects.get(project_id)
        own = self.team_of(() if project is None else project.team_keys)
        if own is not None:
            return own
        holding = (
            self.initiative_team(item)
            for initiative in self.initiatives.values()
            if project_id in initiative.project_ids
            for item in self.lineage(initiative.initiative_id)
        )
        return next((team for team in holding if team is not None), None)

    def parent_of(self, scope: Scope) -> str:
        """Resolve a scope's parent by the module's rules.

        Args:
            scope: A scope that is not the workspace scope.

        Returns:
            The parent's node id.
        """
        kind = scope.tracker.kind
        if kind is TrackerScopeKind.INITIATIVE:
            return self._initiative_parent(scope.tracker.id)
        if kind is not TrackerScopeKind.PROJECT:
            return self.root_id
        found = (
            next(iter(self.holders_of(scope)), None),
            scope.derived_from,
            self._project_team(scope.tracker.id),
        )
        return next((parent for parent in found if parent is not None), self.root_id)


def _scope_name(scope: Scope, context: _Context) -> str:
    """Pick a scope node's display name.

    Args:
        scope: The scope.
        context: The tracker's projects and initiatives.

    Returns:
        The tracker project's or initiative's name when known, the team key or workspace
        name for a team or workspace scope, and otherwise the scope id.
    """
    kind = scope.tracker.kind
    tracker_id = scope.tracker.id
    if kind in {TrackerScopeKind.WORKSPACE, TrackerScopeKind.TEAM}:
        return tracker_id
    project = context.projects.get(tracker_id)
    if kind is TrackerScopeKind.PROJECT and project is not None:
        return project.name
    initiative = context.initiatives.get(tracker_id)
    if kind is TrackerScopeKind.INITIATIVE and initiative is not None:
        return initiative.name
    return scope.id


def _context(
    scopes: Sequence[Scope],
    root_id: str,
    projects: Iterable[TrackerProject],
    initiatives: Sequence[TrackerInitiative],
) -> _Context:
    """Index what parent resolution reads.

    Args:
        scopes: The scopes that become nodes.
        root_id: The root's node id.
        projects: The tracker projects.
        initiatives: The tracker initiatives, in tracker order.

    Returns:
        The indexes.
    """
    by_tracker_id: dict[str, list[str]] = {}
    for scope in scopes:
        if scope.tracker.kind is TrackerScopeKind.INITIATIVE:
            by_tracker_id.setdefault(scope.tracker.id, []).append(scope.id)
    holders: dict[str, list[str]] = {}
    for initiative in initiatives:
        for scope_id in sorted(by_tracker_id.get(initiative.initiative_id, ())):
            for project_id in initiative.project_ids:
                holders.setdefault(project_id, []).append(scope_id)
    return _Context(
        root_id=root_id,
        teams=tuple(s for s in scopes if s.tracker.kind is TrackerScopeKind.TEAM),
        projects={project.project_id: project for project in projects},
        initiatives={initiative.initiative_id: initiative for initiative in initiatives},
        holders={project_id: tuple(dict.fromkeys(ids)) for project_id, ids in holders.items()},
        initiative_scopes={key: min(ids) for key, ids in by_tracker_id.items()},
    )


def _drafts(scopes: Sequence[Scope], context: _Context) -> list[_Draft]:
    """Resolve every node and its parent, before children are attached.

    Args:
        scopes: The scopes that become nodes.
        context: The indexes parent resolution reads.

    Returns:
        The nodes.
    """
    drafts: list[_Draft] = []
    if context.root_id == ROOT_ID:
        drafts.append(_Draft(ROOT_ID, ROOT_NAME, NodeKind.ROOT, NodeState.UNCONFIGURED, None, None))
    for scope in scopes:
        kind = NODE_KINDS[scope.tracker.kind]
        drafts.append(
            _Draft(
                id=scope.id,
                name=_scope_name(scope, context),
                kind=kind,
                state=_state(scope),
                parent_id=None if kind is NodeKind.ROOT else context.parent_of(scope),
                scope_id=scope.id,
                also_in=context.holders_of(scope)[1:],
            )
        )
    return drafts


def _assemble(
    draft: _Draft, children: Mapping[str, list[_Draft]], into: dict[str, SmeNode]
) -> SmeNode:
    """Build a node with its subtree, and index every node built.

    Args:
        draft: The node.
        children: The drafts under each node id.
        into: The index to add every built node to.

    Returns:
        The node, its children ordered by level, then name, then id.
    """
    ordered = sorted(
        children.get(draft.id, []),
        key=lambda child: (NODE_LEVELS[child.kind], child.name.casefold(), child.id),
    )
    node = SmeNode(
        id=draft.id,
        name=draft.name,
        kind=draft.kind,
        state=draft.state,
        parent_id=draft.parent_id,
        scope_id=draft.scope_id,
        children=tuple(_assemble(child, children, into) for child in ordered),
        also_in=draft.also_in,
    )
    into[node.id] = node
    return node


def with_issue_teams(
    projects: Iterable[TrackerProject], issue_teams: Mapping[str, Collection[str]]
) -> list[TrackerProject]:
    """Give each project without teams the teams of its issues.

    Args:
        projects: The tracker projects.
        issue_teams: The team keys of each project's issues, by project id.

    Returns:
        The projects in the same order, a project without teams carrying the teams its
        issues belong to, and every other project unchanged.
    """
    filled: list[TrackerProject] = []
    for project in projects:
        teams = frozenset(issue_teams.get(project.project_id, ()))
        teamless = bool(teams) and not project.team_keys
        filled.append(replace(project, team_keys=teams) if teamless else project)
    return filled


def build_sme_tree(
    manifest: Manifest,
    projects: Iterable[TrackerProject] = (),
    initiatives: Iterable[TrackerInitiative] = (),
) -> SmeTree:
    """Build the SME tree from the manifest's scopes and the tracker's state.

    Args:
        manifest: The full manifest, derived scopes included. Opted-out scopes stay in
            the tree as opted out; ad-hoc scopes are left out.
        projects: The tracker projects, for names and teams.
        initiatives: The tracker initiatives in tracker order, for names, lead teams and
            the projects they hold.

    Returns:
        The tree.

    Raises:
        SmeTreeError: If a derived scope names a team scope that is not in the manifest.
    """
    scopes = [scope for scope in manifest.scopes if scope.tracker.kind in NODE_KINDS]
    hub = next((s for s in scopes if s.tracker.kind is TrackerScopeKind.WORKSPACE), None)
    root_id = ROOT_ID if hub is None else hub.id
    context = _context(scopes, root_id, projects, tuple(initiatives))
    drafts = _drafts(scopes, context)
    by_id = {draft.id: draft for draft in drafts}
    problems = [
        f"{draft.id}: parent '{draft.parent_id}' is not a scope"
        for draft in drafts
        if draft.parent_id is not None and draft.parent_id not in by_id
    ]
    if problems:
        raise SmeTreeError(problems)
    children: dict[str, list[_Draft]] = {}
    for draft in drafts:
        if draft.parent_id is not None:
            children.setdefault(draft.parent_id, []).append(draft)
    nodes: dict[str, SmeNode] = {}
    root = _assemble(by_id[context.root_id], children, nodes)
    return SmeTree(root=root, nodes=nodes)
