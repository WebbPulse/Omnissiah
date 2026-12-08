"""Protocols for the services that core depends on, implemented per deployment mode."""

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
    """A source of events that can wake agents."""

    async def poll(self, since: datetime | None) -> Sequence[Event]:
        """Fetch the events that occurred after a point in time.

        Args:
            since: Only return events after this time, or every available event if None.

        Returns:
            The events found.
        """
        ...


class Tracker(Protocol):
    """An issue tracker that agents read from and comment on."""

    async def get_issue(self, key: IssueKey) -> Issue:
        """Fetch a single issue.

        Args:
            key: The key of the issue to fetch.

        Returns:
            The issue.
        """
        ...

    async def list_scope(self, agent_id: AgentId) -> Sequence[Issue]:
        """List the issues in an agent's scope.

        Args:
            agent_id: The agent whose scope to list.

        Returns:
            The issues in the agent's scope.
        """
        ...

    async def comment(self, key: IssueKey, body: str) -> None:
        """Post a comment on an issue.

        Args:
            key: The key of the issue to comment on.
            body: The text of the comment.
        """
        ...


class Forge(Protocol):
    """A code forge that hosts pull requests."""

    async def get_pull_request(self, number: int) -> PullRequest:
        """Fetch a single pull request.

        Args:
            number: The pull request number.

        Returns:
            The pull request.
        """
        ...

    async def comment_on_pull_request(self, number: int, body: str) -> None:
        """Post a comment on a pull request.

        Args:
            number: The pull request number.
            body: The text of the comment.
        """
        ...


class SessionStore(Protocol):
    """Durable storage for each agent's resumable session."""

    async def load(self, agent_id: AgentId) -> SessionRef | None:
        """Load an agent's saved session.

        Args:
            agent_id: The agent whose session to load.

        Returns:
            The saved session, or None if the agent has none.
        """
        ...

    async def save(self, ref: SessionRef) -> None:
        """Save an agent's session.

        Args:
            ref: The session to save, keyed by its agent.
        """
        ...


class Lock(Protocol):
    """A per-agent lock that keeps at most one instance of each agent running."""

    async def acquire(self, agent_id: AgentId, ttl: timedelta) -> bool:
        """Try to take the lock for an agent.

        Args:
            agent_id: The agent to lock.
            ttl: How long the lock is held before it expires.

        Returns:
            True if the lock was taken, False if it is already held.
        """
        ...

    async def release(self, agent_id: AgentId) -> None:
        """Release the lock for an agent.

        Args:
            agent_id: The agent to unlock.
        """
        ...


class Queue(Protocol):
    """A queue of pending wakes."""

    async def enqueue(self, wake: Wake) -> None:
        """Add a wake to the queue.

        Args:
            wake: The wake to add.
        """
        ...

    async def dequeue(self) -> Wake | None:
        """Take the next wake off the queue.

        Returns:
            The next wake, or None if the queue is empty.
        """
        ...


class Runtime(Protocol):
    """The runtime that executes an agent turn."""

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Run one agent turn in response to a wake.

        Args:
            wake: The wake that triggered the turn.
            session: The session to resume, or None to start a new one.

        Returns:
            The outcome of the turn.
        """
        ...


class Budget(Protocol):
    """A spending budget that agent turns reserve against before they run."""

    async def reserve(self, micro_usd: int) -> bool:
        """Try to reserve an amount against the budget.

        Args:
            micro_usd: The amount to reserve, in millionths of a US dollar.

        Returns:
            True if the amount was reserved, False if it would exceed the budget.
        """
        ...

    async def settle(self, reserved_micro_usd: int, spent_micro_usd: int) -> None:
        """Replace a reservation with the amount actually spent.

        Args:
            reserved_micro_usd: The amount that was reserved, in millionths of a US dollar.
            spent_micro_usd: The amount actually spent, in millionths of a US dollar.
        """
        ...
