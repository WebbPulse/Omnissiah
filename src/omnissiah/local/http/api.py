"""The local config API: one route per `LocalConfigService` call, one router module per UI section.

Every route answers JSON under `/api`. Request and response bodies are Pydantic models,
so the OpenAPI document at `/api/openapi.json` describes them exactly and the frontend's
types are generated from it. Each UI section's routes live in their own module under
`routes`, so a screen's backend work stays inside that module.
"""

from typing import Literal

from fastapi import APIRouter

from omnissiah.local.chat import ChatService
from omnissiah.local.config_service import LocalConfigService, View
from omnissiah.local.http.problems import Problem
from omnissiah.local.http.routes import (
    agents,
    audit,
    budgets,
    chat,
    constraints,
    merge_halts,
    scopes,
    tree,
)

__all__ = ["Health", "Problem", "build_router"]


class Health(View):
    """The answer to a health check.

    Attributes:
        status: Always `ok` when the server answers.
    """

    status: Literal["ok"]


def build_router(service: LocalConfigService, chat_service: ChatService | None = None) -> APIRouter:
    """Build the API's routes over one config service.

    Args:
        service: The service every route calls.
        chat_service: The chat the chat routes serve; one over `service` if omitted.

    Returns:
        The router, to mount under `/api`.
    """
    router = APIRouter()

    @router.get("/health", operation_id="getHealth")
    async def get_health() -> Health:
        """Report that the server is up."""
        return Health(status="ok")

    for section in (scopes, budgets, agents, audit, constraints, merge_halts):
        router.include_router(section.build_router(service))
    router.include_router(chat.build_router(service, chat_service))
    router.include_router(tree.build_router(service))
    return router
