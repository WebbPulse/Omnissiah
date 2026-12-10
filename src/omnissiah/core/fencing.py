"""Lease fencing for session writes, so a superseded lease holder cannot touch a transcript.

The runtime writes transcripts through a `SessionStore` it was given once, and the Agent
SDK calls `append` with no room for a lease. `LeaseFencedSessionStore` closes that gap: it
wraps a `FencedSessionStore` and, while a `TurnFence` is held, turns every write into a
fenced write carrying the turn's lease token. The binding lives in a context variable, so
it follows the turn into every task the runtime starts and no interface has to carry it.

Two checks guard each write. The wrapper refuses a write whose lease has already expired
on the local clock, and the store refuses one whose token is below the project's fence,
which the successor raised before its turn started. Outside a held fence the wrapper writes
unfenced, so callers that hold no lease keep working.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnissiah.core.scheduling import LeaseLostError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable
    from datetime import datetime

    from omnissiah.core.interfaces import FencedSessionStore
    from omnissiah.core.models import (
        Lease,
        SessionKey,
        SessionListSubkeysKey,
        SessionStoreEntry,
        SessionStoreListEntry,
    )

_held_lease: ContextVar[Callable[[], Lease] | None] = ContextVar(
    "omnissiah_held_lease", default=None
)


def lease_fence(lease: Lease) -> int:
    """Read a lease's fencing token as an integer.

    Args:
        lease: The lease.

    Returns:
        The token, which is larger for every later lease on the same agent.

    Raises:
        ValueError: If the token is not a decimal integer, so it cannot fence.
    """
    if not lease.token.isdecimal():
        msg = f"lease token {lease.token!r} is not a fencing token"
        raise ValueError(msg)
    return int(lease.token)


@dataclass(frozen=True, slots=True)
class TurnFence:
    """The lease a turn runs under, and the store its session writes are fenced in.

    Attributes:
        store: The fenced store the turn's transcripts live in.
        lease: Returns the turn's current lease, which renewals may replace.
    """

    store: FencedSessionStore
    lease: Callable[[], Lease]

    @asynccontextmanager
    async def held(self, project_key: str) -> AsyncGenerator[None]:
        """Raise the project's fence to the lease, then fence every write made inside.

        Raising the fence first refuses any earlier holder's later writes, even ones to
        transcripts this turn never touches.

        Args:
            project_key: The store scope the agent's sessions live under.

        Yields:
            Nothing; session writes inside the block carry the lease's token.

        Raises:
            LeaseLostError: If a later lease already raised the fence.
        """
        await self.store.fence(project_key, lease_fence(self.lease()))
        reset = _held_lease.set(self.lease)
        try:
            yield
        finally:
            _held_lease.reset(reset)


class LeaseFencedSessionStore:
    """A `SessionStore` whose writes carry the held `TurnFence`'s lease token."""

    def __init__(self, store: FencedSessionStore, clock: Callable[[], datetime]) -> None:
        """Wrap a fenced store.

        Args:
            store: The store to read from and write to.
            clock: Returns the current, timezone-aware time, to spot an expired lease.
        """
        self.store = store
        self._clock = clock

    def _token(self) -> int | None:
        """Find the token to fence a write with.

        Returns:
            The held lease's token, or None when no fence is held.

        Raises:
            LeaseLostError: If the held lease has expired.
        """
        source = _held_lease.get()
        if source is None:
            return None
        lease = source()
        if lease.is_expired(self._clock()):
            msg = f"lease {lease.token} on {lease.agent_id} expired at {lease.expires_at}"
            raise LeaseLostError(msg)
        return lease_fence(lease)

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        """Append entries, fenced by the held lease when there is one.

        Args:
            key: The transcript to append to.
            entries: The entries, in order.

        Raises:
            LeaseLostError: If the held lease expired or was superseded. Nothing was
                stored.
        """
        if not entries:
            return
        token = self._token()
        if token is None:
            await self.store.append(key, entries)
        else:
            await self.store.append_fenced(key, entries, token)

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        """Load a whole transcript.

        Args:
            key: The transcript to load.

        Returns:
            The stored entries, or None if nothing was stored.
        """
        return await self.store.load(key)

    async def list_sessions(self, project_key: str) -> list[SessionStoreListEntry]:
        """List the main sessions under a project key.

        Args:
            project_key: The project key to list.

        Returns:
            Each session's ID and last write time.
        """
        return await self.store.list_sessions(project_key)

    async def delete(self, key: SessionKey) -> None:
        """Delete a transcript, fenced by the held lease when there is one.

        Args:
            key: The transcript to delete.

        Raises:
            LeaseLostError: If the held lease expired or was superseded. Nothing was
                deleted.
        """
        token = self._token()
        if token is None:
            await self.store.delete(key)
        else:
            await self.store.delete_fenced(key, token)

    async def list_subkeys(self, key: SessionListSubkeysKey) -> list[str]:
        """List the subagent transcripts under a session.

        Args:
            key: The main session.

        Returns:
            Each subagent transcript's subpath.
        """
        return await self.store.list_subkeys(key)
