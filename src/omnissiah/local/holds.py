"""Why an SME's pending wake is held back, for `omnissiah status` and `omnissiah wake --now`.

The lock queue keeps only when an agent's pending wake may next be claimed. The
supervisor knows why it pushed a wake back, such as a failure backoff and its attempt
count, a usage limit or an auth retry, and records that reason through a `HoldRecorder`
next to the time it set. A hold nobody recorded is described from the wake itself: a
wake of nothing but timed re-wakes is a scheduled re-wake, anything else is deferred.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from datetime import datetime

    from omnissiah.core import AgentId

logger = logging.getLogger(__name__)


class HoldKind(StrEnum):
    """Why a pending wake may not be claimed yet.

    Attributes:
        FAILURE_BACKOFF: The last turn failed and the wake retries after a backoff.
        RATE_LIMIT: The model's usage limit was reached.
        AUTH_RETRY: The runtime's authentication failed.
        BUDGET: A daily budget refused the turn.
        UNAVAILABLE: The SME could not take the turn, such as while it was paused.
        REWAKE: The wake holds nothing but timed re-wakes, due later.
        DEFERRED: The wake was pushed back for a reason nobody recorded, such as traffic
            shaping.
    """

    FAILURE_BACKOFF = "failure_backoff"
    RATE_LIMIT = "rate_limit"
    AUTH_RETRY = "auth_retry"
    BUDGET = "budget"
    UNAVAILABLE = "unavailable"
    REWAKE = "rewake"
    DEFERRED = "deferred"


LABELS: dict[HoldKind, str] = {
    HoldKind.FAILURE_BACKOFF: "failure backoff",
    HoldKind.RATE_LIMIT: "rate limit",
    HoldKind.AUTH_RETRY: "auth retry",
    HoldKind.BUDGET: "budget",
    HoldKind.UNAVAILABLE: "unavailable",
    HoldKind.REWAKE: "scheduled re-wake",
    HoldKind.DEFERRED: "deferred",
}


@dataclass(frozen=True, slots=True)
class Hold:
    """Why a wake was pushed back.

    Attributes:
        kind: The reason.
        attempt: The failed attempt the backoff follows, for a failure backoff.
        detail: More about the reason, or an empty string.
    """

    kind: HoldKind
    attempt: int | None = None
    detail: str = ""

    def describe(self) -> str:
        """Describe the hold in a few words.

        Returns:
            Such as `failure backoff (attempt 3)` or `budget: scope daily budget`.
        """
        text = LABELS[self.kind]
        if self.attempt is not None:
            text = f"{text} (attempt {self.attempt})"
        return f"{text}: {self.detail}" if self.detail else text


@dataclass(frozen=True, slots=True)
class HeldWake:
    """An agent's pending wake that may not be claimed yet.

    Attributes:
        agent_id: The agent.
        not_before: When the wake may be claimed.
        pending_events: The events waiting in it.
        hold: Why it is held.
    """

    agent_id: AgentId
    not_before: datetime
    pending_events: int
    hold: Hold


class HoldRecorder(Protocol):
    """Records why an agent's wake was pushed back, next to the time it was pushed to."""

    async def record_hold(self, agent_id: AgentId, until: datetime, hold: Hold) -> None:
        """Record a hold.

        Args:
            agent_id: The agent whose wake was released.
            until: The `retry_at` the wake was released with.
            hold: Why.
        """
        ...


async def record_hold(
    recorder: HoldRecorder | None, agent_id: AgentId, until: datetime | None, hold: Hold | None
) -> None:
    """Record a hold if there is one and somewhere to record it, logging any failure.

    Args:
        recorder: Where holds are kept, or None to keep none.
        agent_id: The agent whose wake was released.
        until: The `retry_at` the wake was released with, or None if it was not held.
        hold: Why, or None if no reason is known.
    """
    if recorder is None or until is None or hold is None:
        return
    try:
        await recorder.record_hold(agent_id, until, hold)
    except Exception:
        logger.exception("could not record why a wake is held")
