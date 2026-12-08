from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime, timedelta

    from omnissiah.core.models import (
        AgentId,
        Event,
        Issue,
        IssueKey,
        PullRequest,
        SessionRef,
        TurnResult,
        Wake,
    )


class EventSource(Protocol):
    async def poll(self, since: datetime | None) -> Sequence[Event]: ...


class Tracker(Protocol):
    async def get_issue(self, key: IssueKey) -> Issue: ...

    async def list_scope(self, agent_id: AgentId) -> Sequence[Issue]: ...

    async def comment(self, key: IssueKey, body: str) -> None: ...


class Forge(Protocol):
    async def get_pull_request(self, number: int) -> PullRequest: ...

    async def comment_on_pull_request(self, number: int, body: str) -> None: ...


class SessionStore(Protocol):
    async def load(self, agent_id: AgentId) -> SessionRef | None: ...

    async def save(self, ref: SessionRef) -> None: ...


class Lock(Protocol):
    async def acquire(self, agent_id: AgentId, ttl: timedelta) -> bool: ...

    async def release(self, agent_id: AgentId) -> None: ...


class Queue(Protocol):
    async def enqueue(self, wake: Wake) -> None: ...

    async def dequeue(self) -> Wake | None: ...


class Runtime(Protocol):
    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult: ...


class Budget(Protocol):
    async def reserve(self, micro_usd: int) -> bool: ...

    async def settle(self, reserved_micro_usd: int, spent_micro_usd: int) -> None: ...
