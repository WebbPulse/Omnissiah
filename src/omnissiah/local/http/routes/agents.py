"""The agents section's routes: every SME's status, today's spend, and wake, pause and resume.

Reads go through `StatusService`, which opens the runtime's stores read-only so polling
never blocks a running `omnissiah up`. Wake, pause and resume go through the same
`LocalConfigService` calls as `omnissiah wake`, `pause` and `resume`.
"""

from datetime import datetime

from fastapi import APIRouter, HTTPException, status

from omnissiah.core.models import AgentId
from omnissiah.local.config_service import LocalConfigService, PauseChange, View
from omnissiah.local.control import ALL, UnknownSmeError
from omnissiah.local.http.problems import CONFLICT, INVALID, NOT_FOUND, problems
from omnissiah.local.status_service import AgentList, SpendSummary, StatusService


class WakeRequest(View):
    """A requested manual wake.

    Attributes:
        note: Why, which the SME sees as the wake's subject; empty for the default.
    """

    note: str = ""


class WakeQueued(View):
    """The manual wake that was queued.

    Attributes:
        agent_id: The SME it wakes.
        event_id: The queued event.
        subject: What the SME sees as the wake's subject.
        occurred_at: When it was asked for.
    """

    agent_id: str
    event_id: str
    subject: str
    occurred_at: datetime


async def _set_paused(service: LocalConfigService, agent_id: str, *, paused: bool) -> PauseChange:
    """Pause or resume one SME as `omnissiah pause` and `resume` do.

    Args:
        service: The config service.
        agent_id: The SME.
        paused: True to pause, False to resume.

    Returns:
        The SMEs whose status changed.

    Raises:
        UnknownSmeError: If `agent_id` names no SME, including `all`, which only the CLI
            takes.
        HTTPException: 409 when the SME is retired.
    """
    if agent_id == ALL:
        raise UnknownSmeError(agent_id)
    try:
        return await service.set_paused(agent_id, paused=paused)
    except ValueError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from None


def build_router(service: LocalConfigService) -> APIRouter:
    """Build the agents section's routes over one config service.

    Args:
        service: The service every route calls.

    Returns:
        The section's router, to include in the API router.
    """
    router = APIRouter()
    reader = StatusService(service)

    @router.get("/agents", operation_id="listAgents")
    async def list_agents() -> AgentList:
        """List every SME as `omnissiah status` shows it, with its spend today."""
        return await reader.agents()

    @router.get("/spend", operation_id="getSpend")
    async def get_spend() -> SpendSummary:
        """Sum today's recorded spend, per SME and in total, against the global daily cap."""
        return await reader.spend()

    @router.post(
        "/agents/{agent_id}/wake",
        operation_id="wakeAgent",
        responses=problems(NOT_FOUND, CONFLICT, INVALID),
    )
    async def wake_agent(agent_id: str, request: WakeRequest) -> WakeQueued:
        """Queue a manual wake for an SME, as `omnissiah wake` does."""
        try:
            event = await service.wake(AgentId(agent_id), request.note)
        except ValueError as error:
            raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from None
        return WakeQueued(
            agent_id=event.agent_id,
            event_id=event.event_id,
            subject=event.subject,
            occurred_at=event.occurred_at,
        )

    @router.post(
        "/agents/{agent_id}/pause",
        operation_id="pauseAgent",
        responses=problems(NOT_FOUND, CONFLICT, INVALID),
    )
    async def pause_agent(agent_id: str) -> PauseChange:
        """Pause an SME, as `omnissiah pause` does."""
        return await _set_paused(service, agent_id, paused=True)

    @router.post(
        "/agents/{agent_id}/resume",
        operation_id="resumeAgent",
        responses=problems(NOT_FOUND, CONFLICT, INVALID),
    )
    async def resume_agent(agent_id: str) -> PauseChange:
        """Resume an SME, as `omnissiah resume` does."""
        return await _set_paused(service, agent_id, paused=False)

    return router
