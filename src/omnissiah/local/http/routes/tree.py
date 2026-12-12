"""The SME tree route: the root SME the chat talks to and every SME below it.

The tree is built by `omnissiah.core.sme_tree.build_sme_tree` from the manifest and the
tracker's projects and initiatives, as `omnissiah up` builds it to route delegations. Each
node's state says whether its SME can take turns now: the kill switch, a pause, an opt-out
or a missing SME stop it. The tracker is read at most once per `TRACKER_TTL`; when it cannot
be read, the tree is built from the manifest alone and the response says why.
"""

import os
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Depends, HTTPException, status

from omnissiah.core.interfaces import Tracker
from omnissiah.core.manifest import Manifest, TrackerScopeKind
from omnissiah.core.models import Scope
from omnissiah.core.registry import (
    KillSwitchState,
    PauseOrigin,
    Sme,
    SmeStatus,
    TrackerInitiative,
    TrackerProject,
)
from omnissiah.core.sme_tree import (
    NodeKind,
    NodeState,
    SmeNode,
    SmeTreeError,
    build_sme_tree,
    with_issue_teams,
)
from omnissiah.core.team_scopes import derive_project_scopes
from omnissiah.local.app import open_tracker, tracker_credentials
from omnissiah.local.config import LocalConfig, SystemKeychain
from omnissiah.local.config_service import LocalConfigService, View
from omnissiah.local.plan import TRACKER_ERRORS
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.observability import Redactor
from omnissiah.observability.redaction import redact_text

TRACKER_TTL: Final = timedelta(minutes=5)
KILLED_REASON: Final = "The kill switch is engaged: {reason}"
UNCONFIGURED_REASON: Final = "The manifest has no workspace scope, so no SME serves the root"
OPTED_OUT_REASON: Final = "Opted out in the manifest"
UNREGISTERED_REASON: Final = "No SME is registered for this scope yet"
RETIRED_REASON: Final = "Retired: its tracker scope is closed or gone"
CONSULTANT_REASON: Final = "Its project is completed, so it only advises"
PAUSED_REASONS: Final = {
    PauseOrigin.OPERATOR: "Paused by an operator",
    PauseOrigin.MANIFEST: "Paused: no manifest scope names its tracker scope",
}
PAUSED_REASON: Final = "Paused"

type TreeNodeState = Literal["active", "paused", "killed"]


@dataclass(frozen=True, slots=True)
class TrackerState:
    """What the tree reads from the tracker.

    Attributes:
        projects: The tracker projects, teamless ones given the teams of their issues.
        initiatives: The tracker initiatives, in tracker order.
    """

    projects: tuple[TrackerProject, ...] = ()
    initiatives: tuple[TrackerInitiative, ...] = ()


type TrackerReader = Callable[[LocalConfig, Manifest], Awaitable[TrackerState]]


class TreeUnavailableError(Exception):
    """The tracker could not be read, so the tree has only the manifest's shape.

    Its message is safe to show: every tracker credential is redacted from it.
    """


class SmeTreeNode(View):
    """One SME in the tree, with every SME below it.

    Attributes:
        id: The scope id, or `root:workspace` for a stand-in root no SME serves.
        name: The tracker's name for the scope when known, otherwise an identifier.
        kind: What the node stands for.
        state: `active` when its SME can take turns, `paused` when it cannot, and
            `killed` while the kill switch is engaged.
        state_reason: Why the SME is not plainly active, or None when it is.
        agent_id: The SME serving the node, or None when none is registered.
        children: The nodes below it, by level, then name, then id.
    """

    id: str
    name: str
    kind: NodeKind
    state: TreeNodeState
    state_reason: str | None
    agent_id: str | None
    children: tuple["SmeTreeNode", ...]


class SmeTreeView(View):
    """The SME tree the chat's root SME stands over.

    Attributes:
        root: The root node.
        error: Why the tracker could not be read, or an empty string. When set, the tree
            holds the manifest's scopes without the tracker's names and hierarchy.
    """

    root: SmeTreeNode
    error: str


async def _teams_of_issues(
    tracker: Tracker, tracker_projects: Sequence[TrackerProject], manifest: Manifest
) -> dict[str, set[str]]:
    """Read the teams of each manifest project's issues, for projects the tracker gives none.

    Args:
        tracker: The tracker.
        tracker_projects: The tracker projects.
        manifest: The manifest, whose project scopes are the ones looked at.

    Returns:
        The team keys of each teamless manifest project's issues, by project id.
    """
    scoped = {
        scope.tracker.id
        for scope in manifest.scopes
        if scope.tracker.kind is TrackerScopeKind.PROJECT
    }
    teams: dict[str, set[str]] = {}
    for project in tracker_projects:
        if project.team_keys or project.project_id not in scoped:
            continue
        issues = await tracker.list_scope(Scope(project_ids=frozenset({project.project_id})))
        teams[project.project_id] = {issue.team_key for issue in issues}
    return teams


async def read_tracker_state(config: LocalConfig, manifest: Manifest) -> TrackerState:
    """Read the tracker's projects and initiatives, as `omnissiah up` reads them for the tree.

    Args:
        config: The local configuration.
        manifest: The manifest, whose teamless project scopes take their issues' teams.

    Returns:
        The projects and initiatives.

    Raises:
        TreeUnavailableError: If the tracker cannot be opened or read.
    """
    credentials = tracker_credentials(config, os.environ, SystemKeychain())
    secret = credentials.lookup()
    redactor = Redactor(() if secret is None else (secret.reveal(),))
    try:
        async with AsyncExitStack() as stack:
            tracker, _ = await open_tracker(config, credentials, stack, redactor)
            projects = await tracker.list_projects()
            initiatives = await tracker.list_initiatives()
            teams = await _teams_of_issues(tracker, projects, manifest)
    except TRACKER_ERRORS as error:
        raise TreeUnavailableError(redact_text(str(error), redactor)) from None
    return TrackerState(tuple(with_issue_teams(projects, teams)), tuple(initiatives))


def tracker_reader() -> TrackerReader:
    """Provide the tracker reader the tree route calls; tests override it.

    Returns:
        The reader over the configured tracker.
    """
    return read_tracker_state


def _carriers(smes: Sequence[Sme]) -> dict[str, Sme]:
    """Index the SME each manifest scope attaches to, preferring a live one.

    Args:
        smes: Every SME in the registry.

    Returns:
        The SME carrying each scope id.
    """
    found: dict[str, Sme] = {}
    for sme in smes:
        for scope_id in sme.scope_ids:
            held = found.get(scope_id)
            if held is None or (
                held.status is SmeStatus.RETIRED and sme.status is not SmeStatus.RETIRED
            ):
                found[scope_id] = sme
    return found


def _state(
    node: SmeNode, sme: Sme | None, killed: KillSwitchState | None
) -> tuple[TreeNodeState, str | None]:
    """Say whether a node's SME can take turns now, and why not.

    Args:
        node: The tree node.
        sme: The SME serving it, or None when none is registered.
        killed: The kill switch's state if it is engaged, or None.

    Returns:
        The state and its reason.
    """
    if killed is not None:
        return "killed", KILLED_REASON.format(reason=killed.reason)
    paused = _paused_reason(node, sme)
    if paused is not None:
        return "paused", paused
    if node.state is NodeState.CONSULTANT:
        return "active", CONSULTANT_REASON
    return "active", None


def _paused_reason(node: SmeNode, sme: Sme | None) -> str | None:
    """Say why a node's SME cannot take turns, if it cannot.

    Args:
        node: The tree node.
        sme: The SME serving it, or None when none is registered.

    Returns:
        The reason it is paused, or None when it can take turns.
    """
    if node.state is NodeState.UNCONFIGURED:
        return UNCONFIGURED_REASON
    if node.state is NodeState.OPTED_OUT:
        return OPTED_OUT_REASON
    if sme is None:
        return UNREGISTERED_REASON
    if sme.status is SmeStatus.RETIRED:
        return RETIRED_REASON
    if sme.status is SmeStatus.PAUSED:
        reason = None if sme.paused_by is None else PAUSED_REASONS.get(sme.paused_by)
        return reason or PAUSED_REASON
    return None


def _view(node: SmeNode, carriers: dict[str, Sme], killed: KillSwitchState | None) -> SmeTreeNode:
    """Render a node and its subtree with each SME's state.

    Args:
        node: The tree node.
        carriers: The SME carrying each scope id.
        killed: The kill switch's state if it is engaged, or None.

    Returns:
        The rendered node.
    """
    sme = None if node.scope_id is None else carriers.get(node.scope_id)
    state, reason = _state(node, sme, killed)
    return SmeTreeNode(
        id=node.id,
        name=node.name,
        kind=node.kind,
        state=state,
        state_reason=reason,
        agent_id=None if sme is None else sme.agent_id,
        children=tuple(_view(child, carriers, killed) for child in node.children),
    )


async def _registry(config: LocalConfig) -> tuple[list[Sme], KillSwitchState | None]:
    """Read every SME and the kill switch from the registry.

    Args:
        config: The local configuration.

    Returns:
        The SMEs and the kill switch's state if it is engaged.
    """
    store = SqliteRegistryStore(config.data_dir)
    try:
        return await store.list_smes(), await store.kill_switch()
    finally:
        store.close()


@dataclass(slots=True)
class _Cache:
    """The last tracker read, kept for `TRACKER_TTL`.

    Attributes:
        read_at: When it was read, or None before the first read.
        state: What was read.
    """

    read_at: datetime | None = None
    state: TrackerState = field(default_factory=TrackerState)


def build_router(service: LocalConfigService) -> APIRouter:
    """Build the SME tree route over one config service.

    Args:
        service: The service whose config names the manifest, tracker and data directory.

    Returns:
        The router, to include in the API router.
    """
    router = APIRouter()
    cache = _Cache()

    async def tracker_state(
        config: LocalConfig, manifest: Manifest, read: TrackerReader
    ) -> tuple[TrackerState, str]:
        """Read the tracker, from the cache while it is fresh.

        Args:
            config: The local configuration.
            manifest: The manifest.
            read: The tracker reader.

        Returns:
            What the tracker holds, and why it could not be read or an empty string.
        """
        now = service.clock()
        if cache.read_at is not None and now - cache.read_at < TRACKER_TTL:
            return cache.state, ""
        try:
            state = await read(config, manifest)
        except TreeUnavailableError as error:
            return TrackerState(), str(error) or "unknown"
        cache.read_at, cache.state = now, state
        return state, ""

    @router.get("/chat/tree", operation_id="getSmeTree")
    async def get_tree(read: Annotated[TrackerReader, Depends(tracker_reader)]) -> SmeTreeView:
        """Read the SME tree under the root SME, with whether each SME can take turns."""
        config = service.load()
        manifest = service.manifest(config)
        state, error = await tracker_state(config, manifest, read)
        smes, killed = await _registry(config)
        try:
            tree = build_sme_tree(
                derive_project_scopes(manifest, state.projects), state.projects, state.initiatives
            )
        except SmeTreeError as failure:
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(failure)) from None
        return SmeTreeView(root=_view(tree.root, _carriers(smes), killed), error=error)

    return router
