"""The scopes section's routes: listing scopes, autonomy, opt-in, pause and directives."""

import os
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from omnissiah.core.directive import (
    DirectiveSource,
    EffectiveDirective,
    read_directive,
    resolve_directive,
)
from omnissiah.core.manifest import Autonomy, Manifest, TrackerScope
from omnissiah.core.registry import Sme, SmeStatus
from omnissiah.core.turn import sme_scope
from omnissiah.local.app import open_tracker, tracker_credentials
from omnissiah.local.config import LocalConfig, SystemKeychain, TrackerKind
from omnissiah.local.config_service import (
    AutonomySetting,
    LocalConfigService,
    PauseChange,
    ScopeEnabled,
    ScopeView,
    View,
)
from omnissiah.local.control import UnknownScopeError
from omnissiah.local.http.problems import CONFLICT, INVALID, NOT_FOUND, problems
from omnissiah.local.plan import TRACKER_ERRORS
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.observability import Redactor
from omnissiah.observability.redaction import redact_text

type DirectiveReader = Callable[[LocalConfig, TrackerScope, str], Awaitable[EffectiveDirective]]


class DirectiveUnavailableError(Exception):
    """The tracker could not be read, so the effective directive is unknown.

    Its message is safe to show: every tracker credential is redacted from it.
    """


class ScopeDetail(View):
    """What the manifest says about a scope beyond its controls.

    Attributes:
        scope_id: The manifest scope.
        description: The manifest's description of it; empty when it has none.
        repos: The repositories its SME may touch, in manifest order.
    """

    scope_id: str
    description: str
    repos: tuple[str, ...]


class AdhocView(View):
    """The ad-hoc SME, which a summons outside every enabled scope wakes.

    Attributes:
        autonomy: The autonomy the manifest gives it.
    """

    autonomy: Autonomy


class ScopeList(View):
    """Every manifest scope, in manifest order, and the ad-hoc SME.

    Attributes:
        scopes: One entry per scope.
        details: The manifest details of each scope, in the same order.
        adhoc: The ad-hoc SME's settings.
    """

    scopes: tuple[ScopeView, ...]
    details: tuple[ScopeDetail, ...]
    adhoc: AdhocView


class AutonomyUpdate(View):
    """A requested autonomy override.

    Attributes:
        autonomy: The level the scope's SME runs at from its next turn.
    """

    autonomy: Autonomy


class EnabledUpdate(View):
    """A requested opt-in flag for a scope.

    Attributes:
        enabled: True to opt the scope in, False to opt it out.
    """

    enabled: bool


class DirectiveView(View):
    """The standing directive a scope's SME follows, and what its tracker holds.

    Attributes:
        scope_id: The manifest scope.
        tracker_kind: The tracker the scope reports to, which names the edit link.
        tracker_scope: The tracker project or initiative it is read from, as `kind id`.
        source: Where the followed text comes from: `tracker`, `manifest` or `none`.
        text: The text the SME follows; empty when the source is `none`.
        version: The followed directive's version, or `manifest` or `none`.
        trusted: Whether the tracker's directive is followed as the owner's instructions.
        rejected: Why the tracker's directive is not followed, or an empty string.
        tracker_text: The directive the tracker holds, followed or not, or None if none.
        tracker_version: Its version, or None if the tracker holds none.
        updated_at: When the tracker's description was last edited, or None.
        author_ids: Whose edits made it, or empty if the tracker cannot say.
        edit_url: Where a person edits it in the tracker, or an empty string if unknown.
        error: Why the tracker could not be read, or an empty string. When set, the
            other fields describe the manifest fallback alone.
    """

    scope_id: str
    tracker_kind: TrackerKind
    tracker_scope: str
    source: DirectiveSource
    text: str
    version: str
    trusted: bool
    rejected: str
    tracker_text: str | None
    tracker_version: str | None
    updated_at: datetime | None
    author_ids: tuple[str, ...]
    edit_url: str
    error: str


async def read_tracker_directive(
    config: LocalConfig, scope: TrackerScope, fallback: str
) -> EffectiveDirective:
    """Read a scope's directive from the configured tracker, as an SME's turn does.

    Args:
        config: The local configuration.
        scope: The tracker project or initiative.
        fallback: The manifest's description for the scope, or an empty string.

    Returns:
        The effective directive.

    Raises:
        DirectiveUnavailableError: If the tracker cannot be opened or read.
    """
    credentials = tracker_credentials(config, os.environ, SystemKeychain())
    secret = credentials.lookup()
    redactor = Redactor(() if secret is None else (secret.reveal(),))
    try:
        async with AsyncExitStack() as stack:
            tracker, _ = await open_tracker(config, credentials, stack, redactor)
            return await read_directive(tracker, scope, fallback)
    except KeyError:
        msg = f"the tracker has no {scope.kind.value} {scope.id}"
        raise DirectiveUnavailableError(msg) from None
    except TRACKER_ERRORS as error:
        raise DirectiveUnavailableError(redact_text(str(error), redactor)) from None


def directive_reader() -> DirectiveReader:
    """Provide the directive reader the directive route calls; tests override it.

    Returns:
        The reader over the configured tracker.
    """
    return read_tracker_directive


def _carrier(smes: list[Sme], scope_id: str) -> Sme | None:
    """Find the SME a manifest scope attaches to, preferring a live one.

    Args:
        smes: Every SME in the registry.
        scope_id: The manifest scope.

    Returns:
        The SME carrying the scope, or None if none does.
    """
    carrying = [sme for sme in smes if scope_id in sme.scope_ids]
    live = [sme for sme in carrying if sme.status is not SmeStatus.RETIRED]
    return (live or carrying or [None])[0]


async def _directive_target(
    config: LocalConfig, manifest: Manifest, scope_id: str
) -> tuple[TrackerScope, str]:
    """Find what an SME's turn reads the scope's directive from, and its fallback.

    A scope whose SME exists reads what that SME's turn reads. Before `omnissiah up`
    creates the SME, it reads the manifest scope's own tracker and description.

    Args:
        config: The local configuration.
        manifest: The manifest.
        scope_id: The manifest scope.

    Returns:
        The tracker project or initiative, and the manifest fallback text.

    Raises:
        UnknownScopeError: If the manifest has no such scope.
    """
    try:
        scope = manifest.scope(scope_id)
    except KeyError:
        raise UnknownScopeError(scope_id) from None
    store = SqliteRegistryStore(config.data_dir)
    try:
        smes = list(await store.list_smes())
    finally:
        store.close()
    sme = _carrier(smes, scope_id)
    if sme is None:
        return scope.tracker, scope.description
    try:
        return sme.tracker, sme_scope(sme, manifest).description
    except KeyError:
        return sme.tracker, scope.description


def _directive_view(
    scope_id: str,
    config: LocalConfig,
    target: TrackerScope,
    effective: EffectiveDirective,
    error: str = "",
) -> DirectiveView:
    """Describe an effective directive for the Scopes screen.

    Args:
        scope_id: The manifest scope.
        config: The local configuration.
        target: The tracker project or initiative it was read from.
        effective: The effective directive.
        error: Why the tracker could not be read, or an empty string.

    Returns:
        The view.
    """
    held = effective.tracker
    return DirectiveView(
        scope_id=scope_id,
        tracker_kind=config.tracker.kind,
        tracker_scope=f"{target.kind.value} {target.id}",
        source=effective.source,
        text=effective.text,
        version=effective.version,
        trusted=effective.source is DirectiveSource.TRACKER,
        rejected=effective.rejected,
        tracker_text=None if held is None else held.text,
        tracker_version=None if held is None else held.version,
        updated_at=None if held is None else held.updated_at,
        author_ids=() if held is None else held.author_ids,
        edit_url=effective.edit_url,
        error=error,
    )


async def _scope_agent(service: LocalConfigService, scope_id: str) -> str:
    """Find the SME a scope attaches to.

    Args:
        service: The config service.
        scope_id: The manifest scope.

    Returns:
        The SME's agent ID.

    Raises:
        UnknownScopeError: If the manifest has no such scope.
        HTTPException: 409 when the scope has no SME yet.
    """
    for view in await service.scopes():
        if view.scope_id != scope_id:
            continue
        if view.agent_id is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"scope {scope_id} has no SME yet; `omnissiah up` creates it",
            )
        return view.agent_id
    raise UnknownScopeError(scope_id)


async def _set_scope_paused(
    service: LocalConfigService, scope_id: str, *, paused: bool
) -> PauseChange:
    """Pause or resume the SME a scope attaches to.

    Args:
        service: The config service.
        scope_id: The manifest scope.
        paused: True to pause, False to resume.

    Returns:
        The SMEs whose status changed.

    Raises:
        HTTPException: 409 when the scope has no SME or its SME is retired.
    """
    agent_id = await _scope_agent(service, scope_id)
    try:
        return await service.set_paused(agent_id, paused=paused)
    except ValueError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from None


def _details(manifest: Manifest) -> tuple[ScopeDetail, ...]:
    """Describe each manifest scope's description and repositories.

    Args:
        manifest: The manifest.

    Returns:
        One detail per scope, in manifest order.
    """
    return tuple(
        ScopeDetail(
            scope_id=scope.id,
            description=scope.description,
            repos=tuple(rule.repo for rule in scope.repos),
        )
        for scope in manifest.scopes
    )


def build_router(service: LocalConfigService) -> APIRouter:
    """Build the scopes section's routes over one config service.

    Args:
        service: The service every route calls.

    Returns:
        The section's router, to include in the API router.
    """
    router = APIRouter()

    @router.get("/scopes", operation_id="listScopes")
    async def list_scopes() -> ScopeList:
        """List every manifest scope with its effective autonomy and pause state."""
        views = tuple(await service.scopes())
        manifest = service.manifest()
        return ScopeList(
            scopes=views,
            details=_details(manifest),
            adhoc=AdhocView(autonomy=manifest.adhoc.autonomy),
        )

    @router.put(
        "/scopes/{scope_id}/autonomy",
        operation_id="setScopeAutonomy",
        responses=problems(NOT_FOUND, INVALID),
    )
    async def set_scope_autonomy(scope_id: str, update: AutonomyUpdate) -> AutonomySetting:
        """Override a scope's autonomy from its SME's next turn on."""
        return await service.set_autonomy(scope_id, update.autonomy)

    @router.delete(
        "/scopes/{scope_id}/autonomy",
        operation_id="clearScopeAutonomy",
        responses=problems(NOT_FOUND, INVALID),
    )
    async def clear_scope_autonomy(scope_id: str) -> AutonomySetting:
        """Clear a scope's autonomy override, going back to the manifest's level."""
        return await service.set_autonomy(scope_id, None)

    @router.put(
        "/scopes/{scope_id}/enabled",
        operation_id="setScopeEnabled",
        responses=problems(NOT_FOUND, INVALID),
    )
    def set_scope_enabled(scope_id: str, update: EnabledUpdate) -> ScopeEnabled:
        """Opt a scope in or out by writing its `enabled` flag to the manifest."""
        return service.set_scope_enabled(scope_id, enabled=update.enabled)

    @router.post(
        "/scopes/{scope_id}/pause",
        operation_id="pauseScope",
        responses=problems(NOT_FOUND, CONFLICT, INVALID),
    )
    async def pause_scope(scope_id: str) -> PauseChange:
        """Pause the SME a scope attaches to, which pauses every scope that SME carries."""
        return await _set_scope_paused(service, scope_id, paused=True)

    @router.post(
        "/scopes/{scope_id}/resume",
        operation_id="resumeScope",
        responses=problems(NOT_FOUND, CONFLICT, INVALID),
    )
    async def resume_scope(scope_id: str) -> PauseChange:
        """Resume the SME a scope attaches to."""
        return await _set_scope_paused(service, scope_id, paused=False)

    @router.get(
        "/scopes/{scope_id}/directive",
        operation_id="getScopeDirective",
        responses=problems(NOT_FOUND, INVALID),
    )
    async def get_scope_directive(
        scope_id: str, read: Annotated[DirectiveReader, Depends(directive_reader)]
    ) -> DirectiveView:
        """Read the standing directive a scope's SME follows from its tracker."""
        config = service.load()
        manifest = service.manifest(config)
        target, fallback = await _directive_target(config, manifest, scope_id)
        try:
            effective = await read(config, target, fallback)
        except DirectiveUnavailableError as error:
            effective = resolve_directive(None, fallback)
            return _directive_view(scope_id, config, target, effective, str(error) or "unknown")
        return _directive_view(scope_id, config, target, effective)

    return router
