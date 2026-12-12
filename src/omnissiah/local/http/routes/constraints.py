"""The constraints section's routes: read, add and lift the hub's cross-area constraints.

The UI acts as the person running `omnissiah ui`, its OS user, so only the owner or a
designated writer of the ownership config may add or lift a constraint from it.
"""

import getpass

from fastapi import APIRouter, HTTPException, status

from omnissiah.core.ownership import Principal, PrincipalKind
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.constraint_service import (
    ConstraintRefusedError,
    ConstraintService,
    ConstraintsView,
    ConstraintView,
    NewConstraint,
)
from omnissiah.local.http.problems import FORBIDDEN, INVALID, NOT_FOUND, problems


def _constraints(service: LocalConfigService) -> ConstraintService:
    """Open the constraint service as the OS user, over the configured data directory.

    Args:
        service: The config service, for the data directory and clock.

    Returns:
        The constraint service.
    """
    principal = Principal(getpass.getuser(), PrincipalKind.PERSON)
    return ConstraintService(service.load().data_dir, principal, service.clock)


def build_router(service: LocalConfigService) -> APIRouter:
    """Build the constraints section's routes over one config service.

    Args:
        service: The service every route reads its config through.

    Returns:
        The section's router, to include in the API router.
    """
    router = APIRouter()

    @router.get("/constraints", operation_id="listConstraints")
    async def list_constraints() -> ConstraintsView:
        """Read every constraint, lifted ones included, and whether you may change them."""
        return await _constraints(service).constraints()

    @router.post(
        "/constraints",
        operation_id="addConstraint",
        status_code=status.HTTP_201_CREATED,
        responses=problems(FORBIDDEN, INVALID),
    )
    async def add_constraint(new: NewConstraint) -> ConstraintView:
        """Record a release freeze or a same-release tie, as the owner or a writer."""
        try:
            return await _constraints(service).add(new)
        except ConstraintRefusedError as error:
            raise HTTPException(FORBIDDEN, str(error)) from error
        except ValueError as error:
            raise HTTPException(INVALID, str(error)) from error

    @router.post(
        "/constraints/{constraint_id}/lift",
        operation_id="liftConstraint",
        responses=problems(FORBIDDEN, NOT_FOUND),
    )
    async def lift_constraint(constraint_id: str) -> ConstraintView:
        """Lift a standing constraint, as the owner or a writer."""
        try:
            return await _constraints(service).lift(constraint_id)
        except ConstraintRefusedError as error:
            raise HTTPException(FORBIDDEN, str(error)) from error
        except KeyError as error:
            detail = f"there is no constraint {constraint_id}"
            raise HTTPException(NOT_FOUND, detail) from error

    return router
