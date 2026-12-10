"""The agents section's routes: none yet, until the agents and spend screen lands."""

from fastapi import APIRouter

from omnissiah.local.config_service import LocalConfigService


def build_router(service: LocalConfigService) -> APIRouter:
    """Build the agents section's routes over one config service.

    Args:
        service: The service every route calls.

    Returns:
        The section's router, to include in the API router.
    """
    del service
    return APIRouter()
