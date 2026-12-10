"""The scopes section's routes: listing scopes, autonomy, opt-in and pause."""

from fastapi import APIRouter, HTTPException, status

from omnissiah.core.manifest import Autonomy, Manifest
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

    return router
