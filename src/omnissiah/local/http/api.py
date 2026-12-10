"""The local config API: one route per `LocalConfigService` call.

Every route answers JSON under `/api`. Request and response bodies are Pydantic models,
so the OpenAPI document at `/api/openapi.json` describes them exactly and the frontend's
types are generated from it.
"""

from typing import Literal

from fastapi import APIRouter, HTTPException, status

from omnissiah.core.manifest import Autonomy
from omnissiah.local.config_service import (
    AutonomySetting,
    GlobalCap,
    GlobalCapUpdate,
    LocalConfigService,
    PauseChange,
    ScopeEnabled,
    ScopeView,
    View,
)
from omnissiah.local.control import UnknownScopeError


class Health(View):
    """The answer to a health check.

    Attributes:
        status: Always `ok` when the server answers.
    """

    status: Literal["ok"]


class ScopeList(View):
    """Every manifest scope, in manifest order.

    Attributes:
        scopes: One entry per scope.
    """

    scopes: tuple[ScopeView, ...]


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


class Problem(View):
    """Why a request failed.

    Attributes:
        detail: One line on what went wrong.
        problems: Every specific problem found, one line each; may be empty.
    """

    detail: str
    problems: tuple[str, ...] = ()


type Responses = dict[int | str, dict[str, object]]


def _problems(*codes: int) -> Responses:
    """Declare the failure statuses a route answers with a `Problem` body.

    Args:
        *codes: The HTTP statuses.

    Returns:
        The route's extra OpenAPI responses.
    """
    return {code: {"model": Problem} for code in codes}


INVALID = status.HTTP_422_UNPROCESSABLE_CONTENT
NOT_FOUND = status.HTTP_404_NOT_FOUND
CONFLICT = status.HTTP_409_CONFLICT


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


def build_router(service: LocalConfigService) -> APIRouter:
    """Build the API's routes over one config service.

    Args:
        service: The service every route calls.

    Returns:
        The router, to mount under `/api`.
    """
    router = APIRouter()

    @router.get("/health", operation_id="getHealth")
    async def get_health() -> Health:
        """Report that the server is up."""
        return Health(status="ok")

    @router.get("/scopes", operation_id="listScopes")
    async def list_scopes() -> ScopeList:
        """List every manifest scope with its effective autonomy and pause state."""
        return ScopeList(scopes=tuple(await service.scopes()))

    @router.put(
        "/scopes/{scope_id}/autonomy",
        operation_id="setScopeAutonomy",
        responses=_problems(NOT_FOUND, INVALID),
    )
    async def set_scope_autonomy(scope_id: str, update: AutonomyUpdate) -> AutonomySetting:
        """Override a scope's autonomy from its SME's next turn on."""
        return await service.set_autonomy(scope_id, update.autonomy)

    @router.delete(
        "/scopes/{scope_id}/autonomy",
        operation_id="clearScopeAutonomy",
        responses=_problems(NOT_FOUND, INVALID),
    )
    async def clear_scope_autonomy(scope_id: str) -> AutonomySetting:
        """Clear a scope's autonomy override, going back to the manifest's level."""
        return await service.set_autonomy(scope_id, None)

    @router.put(
        "/scopes/{scope_id}/enabled",
        operation_id="setScopeEnabled",
        responses=_problems(NOT_FOUND, INVALID),
    )
    def set_scope_enabled(scope_id: str, update: EnabledUpdate) -> ScopeEnabled:
        """Opt a scope in or out by writing its `enabled` flag to the manifest."""
        return service.set_scope_enabled(scope_id, enabled=update.enabled)

    @router.post(
        "/scopes/{scope_id}/pause",
        operation_id="pauseScope",
        responses=_problems(NOT_FOUND, CONFLICT, INVALID),
    )
    async def pause_scope(scope_id: str) -> PauseChange:
        """Pause the SME a scope attaches to, which pauses every scope that SME carries."""
        return await _set_scope_paused(service, scope_id, paused=True)

    @router.post(
        "/scopes/{scope_id}/resume",
        operation_id="resumeScope",
        responses=_problems(NOT_FOUND, CONFLICT, INVALID),
    )
    async def resume_scope(scope_id: str) -> PauseChange:
        """Resume the SME a scope attaches to."""
        return await _set_scope_paused(service, scope_id, paused=False)

    @router.get("/global-cap", operation_id="getGlobalCap")
    def get_global_cap() -> GlobalCap:
        """Read the global daily cap in force and where it comes from."""
        return service.global_cap()

    @router.put(
        "/global-cap",
        operation_id="setGlobalCap",
        responses=_problems(INVALID),
    )
    def set_global_cap(update: GlobalCapUpdate) -> GlobalCap:
        """Set or remove the global daily cap in the config file."""
        return service.set_global_cap(update.daily_budget_usd)

    return router
