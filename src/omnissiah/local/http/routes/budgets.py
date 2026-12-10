"""The budgets section's routes: the global daily cap."""

from fastapi import APIRouter

from omnissiah.local.config_service import GlobalCap, GlobalCapUpdate, LocalConfigService
from omnissiah.local.http.problems import INVALID, problems


def build_router(service: LocalConfigService) -> APIRouter:
    """Build the budgets section's routes over one config service.

    Args:
        service: The service every route calls.

    Returns:
        The section's router, to include in the API router.
    """
    router = APIRouter()

    @router.get("/global-cap", operation_id="getGlobalCap")
    def get_global_cap() -> GlobalCap:
        """Read the global daily cap in force and where it comes from."""
        return service.global_cap()

    @router.put(
        "/global-cap",
        operation_id="setGlobalCap",
        responses=problems(INVALID),
    )
    def set_global_cap(update: GlobalCapUpdate) -> GlobalCap:
        """Set or remove the global daily cap in the config file."""
        return service.set_global_cap(update.daily_budget_usd)

    return router
