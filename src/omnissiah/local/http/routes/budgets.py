"""The budgets section's routes: today's budgets, the global daily cap and scope budgets."""

from fastapi import APIRouter

from omnissiah.local.config_service import (
    BudgetsView,
    GlobalCap,
    GlobalCapUpdate,
    LocalConfigService,
    ScopeBudgetSetting,
    ScopeBudgetUpdate,
)
from omnissiah.local.http.problems import INVALID, NOT_FOUND, problems


def build_router(service: LocalConfigService) -> APIRouter:
    """Build the budgets section's routes over one config service.

    Args:
        service: The service every route calls.

    Returns:
        The section's router, to include in the API router.
    """
    router = APIRouter()

    @router.get("/budgets", operation_id="getBudgets")
    async def get_budgets() -> BudgetsView:
        """Read the global ceiling, every scope's budget, today's use of each and warnings."""
        return await service.budgets()

    @router.put(
        "/budgets/scopes/{scope_id}",
        operation_id="setScopeBudget",
        responses=problems(NOT_FOUND, INVALID),
    )
    def set_scope_budget(scope_id: str, update: ScopeBudgetUpdate) -> ScopeBudgetSetting:
        """Set a scope's daily budget in the manifest, or remove it with null."""
        return service.set_scope_budget(scope_id, update.daily_budget_usd)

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
