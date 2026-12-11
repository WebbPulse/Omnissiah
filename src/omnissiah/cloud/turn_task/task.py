"""One Fargate task's work: take the agent's lease, answer its queue, give the lease back."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from opentelemetry.trace import SpanKind

from omnissiah.cloud.router.turns import unavailable
from omnissiah.core.models import TurnOutcome
from omnissiah.core.scheduling import LeaseLostError, coalesce
from omnissiah.observability import SpanName, extract_context, traced, wake_fields

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Sequence

    from omnissiah.cloud.router.turns import SmeLookup
    from omnissiah.cloud.turn_task.inbox import Delivery
    from omnissiah.cloud.turn_task.leases import TurnLease
    from omnissiah.core.interfaces import KillSwitch
    from omnissiah.core.models import AgentId, Lease, TurnResult, Wake

logger = logging.getLogger(__name__)

type TurnRunner = Callable[[Wake, Callable[[], Lease]], Coroutine[object, object, TurnResult]]


class TaskOutcome(StrEnum):
    """How a turn task ended."""

    ANSWERED = "answered"
    BUSY = "busy"
    IDLE = "idle"
    KILLED = "killed"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"


HALTS = frozenset({TaskOutcome.FAILED, TaskOutcome.KILLED, TaskOutcome.UNAVAILABLE})


class Leases(Protocol):
    """The agent's turn lease, as the task takes, renews and gives it up."""

    async def acquire(self, agent_id: AgentId, holder: str) -> TurnLease | None:
        """Take the lease with a new fencing token.

        Args:
            agent_id: The agent.
            holder: Who takes it.

        Returns:
            The lease, or None if another lease on the agent has not lapsed.
        """
        ...

    async def renew(self, lease: TurnLease) -> TurnLease | None:
        """Extend the lease.

        Args:
            lease: The lease.

        Returns:
            The extended lease, or None if it was superseded.
        """
        ...

    async def release(self, lease: TurnLease) -> None:
        """Give the lease up.

        Args:
            lease: The lease.
        """
        ...


class Inbox(Protocol):
    """The agent's own queue, as the task drains and acknowledges it."""

    async def drain(self) -> list[Delivery]:
        """Receive every waiting event.

        Returns:
            The events.
        """
        ...

    def taken(self) -> list[Delivery]:
        """Hand over the events the runtime took during the last turn.

        Returns:
            Them.
        """
        ...

    async def ack(self, deliveries: Sequence[Delivery]) -> None:
        """Delete answered events.

        Args:
            deliveries: The events.
        """
        ...

    async def waiting(self) -> bool:
        """Tell whether events are waiting.

        Returns:
            Whether any are.
        """
        ...


@dataclass(slots=True)
class TurnTask:
    """Runs an agent's turns until its queue is empty, holding its lease throughout.

    After giving the lease back the task looks at the queue once more: an event that
    arrived while it held the lease found the agent busy and started no task of its
    own, so this task answers it rather than leaving it until the next one.

    Before each turn the task reads the kill switch and the SME from the registry. An
    engaged kill switch, or an SME that is paused, retired or unregistered, ends the task
    with the agent's events left queued, so no turn starts after either was set.

    Each turn runs under the lease's fencing token, so once the lease is lost the turn's
    session writes are refused and the turn is abandoned with its events left queued.

    Attributes:
        agent_id: The agent.
        holder: Who the lease is held as, such as the task's ID.
        leases: The agent's turn lease.
        inbox: The agent's own queue.
        turn: Runs one SME turn for a wake under the current lease.
        kill_switch: The global kill switch.
        smes: The SME registry.
        renew_every: How often the lease is renewed while a turn runs, in seconds.
    """

    agent_id: AgentId
    holder: str
    leases: Leases
    inbox: Inbox
    turn: TurnRunner
    kill_switch: KillSwitch
    smes: SmeLookup
    renew_every: float = 120.0
    _lease: TurnLease | None = field(default=None, init=False, repr=False)

    async def run(self) -> TaskOutcome:
        """Answer the agent's queue.

        Returns:
            `BUSY` if another turn holds the lease, `KILLED` if the kill switch is
            engaged, `UNAVAILABLE` if the SME may not take turns, `IDLE` if nothing was
            waiting, `FAILED` if a turn did not complete or lost the lease, and
            `ANSWERED` otherwise.
        """
        outcome = TaskOutcome.IDLE
        while True:
            lease = await self.leases.acquire(self.agent_id, self.holder)
            if lease is None:
                return TaskOutcome.BUSY if outcome is TaskOutcome.IDLE else outcome
            self._lease = lease
            try:
                outcome = await self._answer(outcome)
            finally:
                await self.leases.release(self._lease)
                self._lease = None
            if outcome in HALTS or not await self.inbox.waiting():
                return outcome

    async def _answer(self, outcome: TaskOutcome) -> TaskOutcome:
        """Run turns while events are waiting and allowed, renewing the lease under each.

        Args:
            outcome: How the task has done so far.

        Returns:
            How it has done now.
        """
        while True:
            halted = await self._halted()
            if halted is not None:
                return halted
            deliveries = await self.inbox.drain()
            if not deliveries:
                return outcome
            wakes = coalesce(delivery.event for delivery in deliveries)
            wake = next((w for w in wakes if w.agent_id == self.agent_id), None)
            if wake is None:
                await self.inbox.ack(deliveries)
                continue
            try:
                result = await self._traced_turn(wake, deliveries[0])
            except LeaseLostError:
                logger.exception("lost the turn lease; its events return to the queue")
                return TaskOutcome.FAILED
            if result.outcome is not TurnOutcome.COMPLETED:
                logger.warning(
                    "turn did not complete; its events return to the queue",
                    extra={"outcome": result.outcome.value},
                )
                return TaskOutcome.FAILED
            await self.inbox.ack([*deliveries, *self.inbox.taken()])
            outcome = TaskOutcome.ANSWERED

    async def _halted(self) -> TaskOutcome | None:
        """Check whether the kill switch or the SME's status forbids another turn.

        Returns:
            `KILLED` or `UNAVAILABLE` if a turn may not start, or None if it may.
        """
        if await self.kill_switch.kill_switch() is not None:
            logger.warning("kill switch engaged; the agent's events stay queued")
            return TaskOutcome.KILLED
        reason = await unavailable(self.smes, self.agent_id)
        if reason is not None:
            logger.info("SME unavailable; its events stay queued", extra={"status": reason})
            return TaskOutcome.UNAVAILABLE
        return None

    async def _traced_turn(self, wake: Wake, first: Delivery) -> TurnResult:
        """Run one turn inside the trace of the event that started it.

        Args:
            wake: The wake.
            first: The earliest delivery, whose trace the turn continues.

        Returns:
            The turn's result.
        """
        with traced(
            SpanName.DEQUEUE,
            kind=SpanKind.CONSUMER,
            context=extract_context(first.trace_context),
            **wake_fields(wake),
        ):
            return await self._renewing(wake)

    def _current(self) -> TurnLease:
        """Read the lease the task holds.

        Returns:
            The lease.

        Raises:
            LeaseLostError: If the task holds none.
        """
        if self._lease is None:
            raise LeaseLostError(self.agent_id)
        return self._lease

    async def _renewing(self, wake: Wake) -> TurnResult:
        """Run one turn while renewing the lease, cancelling it if the lease is lost.

        Args:
            wake: The wake.

        Returns:
            The turn's result.

        Raises:
            LeaseLostError: If another holder took the lease mid-turn.
        """
        turn = asyncio.create_task(self.turn(wake, lambda: self._current().for_wake(wake)))
        keeper = asyncio.create_task(self._keep(turn))
        try:
            return await turn
        except asyncio.CancelledError:
            if keeper.done() and not keeper.cancelled() and keeper.result():
                raise LeaseLostError(self.agent_id) from None
            raise
        finally:
            keeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await keeper

    async def _keep(self, turn: asyncio.Task[TurnResult]) -> bool:
        """Renew the lease until the turn ends, cancelling the turn if it is lost.

        Args:
            turn: The running turn.

        Returns:
            Whether the lease was lost.
        """
        while not turn.done():
            await asyncio.sleep(self.renew_every)
            renewed = await self.leases.renew(self._current())
            if renewed is None:
                logger.error("lost the turn lease mid-turn; cancelling the turn")
                turn.cancel()
                return True
            self._lease = renewed
        return False
