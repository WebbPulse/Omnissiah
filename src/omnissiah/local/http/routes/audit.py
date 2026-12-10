"""The audit section's routes: every agent's per-turn action log, filtered and paged.

Reads go through `AuditReader`, which opens `audit.sqlite3` read-only so paging through the
log never blocks a running `omnissiah up`, and which `omnissiah logs --audit` reads too.
"""

from typing import Annotated

from fastapi import APIRouter, Query

from omnissiah.local.audit_store import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    AuditLatest,
    AuditPage,
    AuditReader,
)
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.http.problems import INVALID, problems


def build_router(service: LocalConfigService) -> APIRouter:
    """Build the audit section's routes over one config service.

    Args:
        service: The service whose config names the data directory read.

    Returns:
        The section's router, to include in the API router.
    """
    router = APIRouter()

    @router.get("/audit", operation_id="listAudit", responses=problems(INVALID))
    async def list_audit(
        agent: Annotated[str | None, Query(description="Only this SME's actions.")] = None,
        issue: Annotated[str | None, Query(description="Only actions naming this issue.")] = None,
        turn: Annotated[str | None, Query(description="Only this turn's actions.")] = None,
        before: Annotated[
            int | None, Query(ge=1, description="Only actions older than this `seq`.")
        ] = None,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    ) -> AuditPage:
        """List recorded actions newest first, filtered by SME, issue and turn."""
        reader = AuditReader(service.load().data_dir)
        return await reader.page(agent=agent, issue=issue, turn=turn, before=before, limit=limit)

    @router.get("/audit/latest", operation_id="latestAudit")
    async def latest_audit() -> AuditLatest:
        """List each SME's most recent recorded action."""
        return await AuditReader(service.load().data_dir).latest()

    return router
