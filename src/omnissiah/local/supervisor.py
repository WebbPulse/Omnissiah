"""The local-mode supervisor: pollers, the lock queue and SME turns in one process.

The supervisor is the long-running heart of local mode. It runs every poller on its own
interval, claims wakes from the `LockQueue` one per-SME lease at a time, and runs each
claimed wake through `run_sme_turn` on the runtime it was given, which in local mode is
the Agent SDK on the user's Claude login. It refuses a runtime that authenticates
through Bedrock, so local mode never depends on a cloud account.

At most `SupervisorConfig.max_concurrent_turns` turns run at once, across all SMEs, not
counting turns blocked waiting on another SME's delegated answer. The
queue already guarantees that one SME never runs twice at once. Each turn's lease is
renewed while the turn runs, and a turn whose lease is lost is abandoned, since another
holder may now own the SME's session.

A turn's outcome decides what happens to its lease:

- Completed: the lease is completed. If the account's usage limit no longer accepts new
  work after the turn, no new turns start until the limit resets. If the supervisor was given an
  `OpenWork` check and the SME still has open work, a default re-wake is scheduled.
- Capped: the turn stopped at its per-turn spend or turn limit. It is logged as a
  warning, the `on_capped` hook records it for `omnissiah status`, and the lease is
  completed rather than retried, since a retry would spend the same budget again. A
  default re-wake is scheduled as for a completed turn, so open work resumes later
  within the hourly wake cap.
- Rate limited: the wake is released to retry once the limit resets, and no new turns
  start until then, because the limit belongs to the whole account.
- Auth failed: the wake is released, and no new turns start for `auth_retry`.
- Failed, or the turn loop raised: the wake's events are deferred to retry after
  `failure_retry`, doubling with each failure in a row up to `max_failure_retry`. The
  backoff holds back only those events, so a new request for the same SME, such as an
  operator ask or a delegation, is claimed straight away rather than waiting behind a
  failing wake. After `max_failed_attempts` failures in a row the wake is abandoned: its
  lease is completed and the abandonment logged as an error, so a wake that always fails
  stops spending the account's usage. The count is per event, kept in memory, and
  dropped when a turn that held the event completes. A turn that fails or raises once the
  supervisor is stopping was cut short by the shutdown rather than failing, so its wake
  is released to run again straight away and counts as no failure.
- The SME is paused or retired: the wake is released to retry after `unavailable_retry`.

The global kill switch, when the supervisor is given one, stops every SME at once. It is
read before every claim, so nothing is claimed while it is engaged, and every
`kill_switch_interval` while turns run, so a turn already running is cancelled within
that interval of the switch being engaged and its wake released to run again once the
switch is released. Pollers keep running, so wakes keep queueing. The switch is durable:
a supervisor that starts with it engaged claims nothing. Engage and release it with
`omnissiah kill-switch on` and `off`; the oncall runbooks are the Standupless document
"Omnissiah oncall runbooks" (01M9CVEE2BTJJPTCMA7628WXTM) under the OMNI team.

The daily budgets, when the supervisor is given them, pause SMEs one at a time (Decision,
Tyler, 2026-12-09, replacing the all-or-nothing global budget). After each claim the
supervisor reserves `turn_reservation_micro_usd` for the claimed SME against the global
daily ceiling and against the budget of every manifest scope the SME serves; the ad-hoc
SME serves none and charges the ceiling only. When the reservation is refused, the wake is
released to retry after `budget_retry`, or at the midnight UTC reset if that is sooner, and
the `on_budget_paused` hook is told which cap was hit so it can comment on the wake's
issues. A full scope budget so pauses only its SME while every other SME keeps running; a
full ceiling refuses every SME's wake in turn, so everything pauses, and `budget_exhausted`
says so until a reservation fits again. Unlike the kill switch, running turns finish, and
pollers keep running, so wakes stay queued. Each turn's reservation is settled at what the
turn reports it cost; a turn that raised or was cancelled keeps its whole reservation, since
its spend is unknown. A budget or registry that cannot be read counts as an exhausted
ceiling, without a comment.

`replace_budget` swaps the daily budgets for the next reservation, so a changed ceiling
or scope budget applies without a restart; each running turn still settles against the
budget it reserved from. `request_reload` ends the run for a rebuild: nothing new is
claimed, running turns finish however long they take, since a reload never interrupts a
turn, and then pollers stop and `run` returns with `reload_requested` set, so the caller
can wire a new supervisor from the changed configuration. A stop during that wait falls
back to the graceful shutdown below.

When the supervisor is given turn leases, such as `LeaseInbox`, each running turn's lease
is held there for the turn's length, so events enqueued for its SME meanwhile can be
delivered into the running turn under that lease rather than waiting for the next claim.

`stop`, or SIGINT or SIGTERM under `serve`, shuts down gracefully: pollers stop, nothing
new is claimed, and in-flight turns get `shutdown_grace` to finish. A turn still running
after that is cancelled and its wake released, so it runs again on the next start. The
runtime mirrors each transcript into the `SessionStore` entry by entry as the turn runs,
so a cancelled turn's session is already saved and the next turn resumes it.

Time comes from an injected clock and sleep, so tests drive the supervisor on virtual
time without sleeping for real.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from opentelemetry.trace import SpanKind

from omnissiah.core import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_RATE_LIMIT_BACKOFF,
    DEFAULT_RETRY_MAX_DELAY,
    AgentId,
    AuthMode,
    BudgetRefusal,
    LeaseLostError,
    RetryPolicy,
    TurnFence,
    TurnOutcome,
    default_rewake,
    schedule_rewake,
)
from omnissiah.core.budget import next_budget_reset, usd_to_micro
from omnissiah.core.models import DEFAULT_MAX_BUDGET_USD
from omnissiah.core.turn import SmeUnavailableError, run_sme_turn
from omnissiah.local.holds import Hold, HoldKind, record_hold
from omnissiah.observability import SpanName, extract_context, traced, wake_fields

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from contextlib import AbstractAsyncContextManager, AbstractContextManager

    from omnissiah.core import (
        Budget,
        FencedSessionStore,
        Lease,
        LockQueue,
        OpenWork,
        RateLimit,
        Reservation,
        Runtime,
        SessionStore,
        TurnResult,
        Wake,
    )
    from omnissiah.core.delegation import WaitingTurns
    from omnissiah.core.interfaces import KillSwitch, RegistryStore, StopSignal
    from omnissiah.core.progress import SessionProgress
    from omnissiah.core.registry import KillSwitchState
    from omnissiah.core.turn import ProjectKeyResolver
    from omnissiah.local.holds import HoldRecorder

logger = logging.getLogger(__name__)

SHUTDOWN_SIGNALS = (signal.SIGINT, signal.SIGTERM)

type Sleep = Callable[[timedelta], Awaitable[None]]
type Clock = Callable[[], datetime]
type CappedHook = Callable[[AgentId], Awaitable[None]]
type BudgetPausedHook = Callable[[Wake, BudgetRefusal], Awaitable[None]]
type TurnScope = Callable[[Wake], AbstractAsyncContextManager[None]]


class TurnLeases(Protocol):
    """Where a running turn's lease is held so events can be delivered into the turn."""

    def hold(self, agent_id: AgentId, lease: Callable[[], Lease]) -> AbstractContextManager[None]:
        """Hold a running turn's lease while the block runs.

        Args:
            agent_id: The SME whose turn runs.
            lease: Reads the turn's current lease.

        Returns:
            A context that releases the hold when it exits.
        """
        ...


class Poller(Protocol):
    """Anything the supervisor polls on an interval, such as a tracker or forge poller.

    A poller turns upstream changes into wakes on the lock queue. The supervisor calls
    `poll_once`, waits `interval`, and repeats until it stops. A poll that raises is
    logged and retried on the next interval.
    """

    @property
    def interval(self) -> timedelta:
        """How long to wait after one poll before the next."""
        ...

    async def poll_once(self) -> None:
        """Poll upstream once and enqueue any wakes it finds."""
        ...


class CloudRuntimeError(Exception):
    """The runtime authenticates through a cloud provider, which local mode refuses."""


async def system_sleep(delay: timedelta) -> None:
    """Sleep on the event loop's clock.

    Args:
        delay: How long to sleep. A negative delay returns at once.
    """
    await asyncio.sleep(max(delay.total_seconds(), 0.0))


def system_clock() -> datetime:
    """Read the system clock.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


def default_holder() -> str:
    """Name this process as a lease holder.

    Returns:
        The host name and process ID, such as "laptop:4242".
    """
    return f"{socket.gethostname()}:{os.getpid()}"


@dataclass(frozen=True, slots=True)
class SupervisorConfig:
    """How the supervisor schedules turns.

    Attributes:
        max_concurrent_turns: The most SME turns that run at once, across all SMEs.
        lease_ttl: How long each lease lasts unless renewed.
        renew_interval: How often a running turn's lease is renewed. Must be shorter than
            `lease_ttl`.
        idle_interval: How long to wait before claiming again when nothing is claimable.
        shutdown_grace: How long in-flight turns may run after a stop is requested.
        failure_retry: How long a failed turn's wake waits before its second attempt.
        max_failure_retry: The longest a failed turn's wake waits as the backoff doubles.
        max_failed_attempts: How many attempts in a row may fail before the wake is
            abandoned, counting the first.
        unavailable_retry: How long a paused or retired SME's wake waits before retrying.
        auth_retry: How long claims pause after the runtime fails to authenticate.
        rate_limit_jitter: Added to every usage-limit reset time before claims resume.
        kill_switch_interval: How often the kill switch is read while turns run, which
            bounds how long a running turn outlives the switch being engaged.
        turn_reservation_micro_usd: What each turn reserves against the daily budgets
            once its wake is claimed, in millionths of a US dollar. Defaults to the
            default per-turn spend cap.
        budget_retry: How long a wake refused by a full daily budget waits before it is
            tried again, unless the budget resets sooner.
        holder: The name this process claims leases under.
    """

    max_concurrent_turns: int = 2
    lease_ttl: timedelta = timedelta(minutes=10)
    renew_interval: timedelta = timedelta(minutes=3)
    idle_interval: timedelta = timedelta(seconds=5)
    shutdown_grace: timedelta = timedelta(minutes=2)
    failure_retry: timedelta = timedelta(minutes=5)
    max_failure_retry: timedelta = DEFAULT_RETRY_MAX_DELAY
    max_failed_attempts: int = DEFAULT_MAX_ATTEMPTS
    unavailable_retry: timedelta = timedelta(minutes=15)
    auth_retry: timedelta = timedelta(minutes=15)
    rate_limit_jitter: timedelta = timedelta(seconds=30)
    kill_switch_interval: timedelta = timedelta(seconds=2)
    turn_reservation_micro_usd: int = usd_to_micro(DEFAULT_MAX_BUDGET_USD)
    budget_retry: timedelta = timedelta(minutes=15)
    holder: str = field(default_factory=default_holder)

    def __post_init__(self) -> None:
        """Validate the configuration.

        Raises:
            ValueError: If the concurrency limit or attempt cap is below one, a duration
                is not positive, the failure backoff's ceiling is below its start, leases
                would expire before they are renewed, or the turn reservation is negative.
        """
        if self.max_concurrent_turns < 1:
            msg = "max_concurrent_turns must be at least 1"
            raise ValueError(msg)
        if self.max_failed_attempts < 1:
            msg = "max_failed_attempts must be at least 1"
            raise ValueError(msg)
        durations = {
            "lease_ttl": self.lease_ttl,
            "renew_interval": self.renew_interval,
            "idle_interval": self.idle_interval,
            "shutdown_grace": self.shutdown_grace,
            "failure_retry": self.failure_retry,
            "unavailable_retry": self.unavailable_retry,
            "auth_retry": self.auth_retry,
            "kill_switch_interval": self.kill_switch_interval,
            "budget_retry": self.budget_retry,
        }
        for name, duration in durations.items():
            if duration <= timedelta(0):
                msg = f"{name} must be positive"
                raise ValueError(msg)
        if self.rate_limit_jitter < timedelta(0):
            msg = "rate_limit_jitter must not be negative"
            raise ValueError(msg)
        if self.renew_interval >= self.lease_ttl:
            msg = "renew_interval must be shorter than lease_ttl"
            raise ValueError(msg)
        if self.max_failure_retry < self.failure_retry:
            msg = "max_failure_retry must not be shorter than failure_retry"
            raise ValueError(msg)
        if self.turn_reservation_micro_usd < 0:
            msg = "turn_reservation_micro_usd must not be negative"
            raise ValueError(msg)

    @property
    def retry_policy(self) -> RetryPolicy:
        """The backoff and attempt cap for wakes whose turns fail."""
        return RetryPolicy(
            max_attempts=self.max_failed_attempts,
            base_delay=self.failure_retry,
            max_delay=self.max_failure_retry,
        )


@dataclass(slots=True)
class _Held:
    """A lease the supervisor holds for one running turn.

    Attributes:
        lease: The latest renewal of the lease.
        lost: Whether the lease expired or was reclaimed while the turn ran.
    """

    lease: Lease
    lost: bool = False


@dataclass(frozen=True, slots=True)
class _Funding:
    """What a turn about to be claimed holds against the daily budget.

    Attributes:
        reservation: The turn's reservation, or None when there is no budget.
        budget: The budget the reservation was made against, which settles it.
    """

    reservation: Reservation | None
    budget: Budget | None = None


async def _first(*awaitables: Awaitable[object]) -> None:
    """Wait until any one of several awaitables finishes, then cancel the rest.

    Args:
        *awaitables: The awaitables to race.
    """
    tasks = [asyncio.ensure_future(awaitable) for awaitable in awaitables]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class Supervisor:
    """Runs pollers and SME turns from the lock queue until stopped."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        queue: LockQueue,
        registry: RegistryStore,
        sessions: SessionStore,
        runtime: Runtime,
        project_key: ProjectKeyResolver,
        fenced: FencedSessionStore | None = None,
        pollers: Sequence[Poller] = (),
        config: SupervisorConfig | None = None,
        open_work: OpenWork | None = None,
        on_capped: CappedHook | None = None,
        kill_switch: KillSwitch | None = None,
        budget: Budget | None = None,
        on_budget_paused: BudgetPausedHook | None = None,
        stop: StopSignal | None = None,
        progress: SessionProgress | None = None,
        turn_scope: TurnScope | None = None,
        turn_leases: TurnLeases | None = None,
        waiting: WaitingTurns | None = None,
        holds: HoldRecorder | None = None,
        clock: Clock = system_clock,
        sleep: Sleep = system_sleep,
    ) -> None:
        """Create the supervisor.

        Args:
            queue: The queue of pending wakes, such as `SqliteLockQueue`.
            registry: The SME registry.
            sessions: The store the runtime persists transcripts into.
            runtime: The runtime that runs each turn, such as `AgentSdkRuntime`.
            project_key: Maps an agent to the store scope its sessions live under.
            fenced: The fenced store behind `sessions` and the runtime's store, whose
                fence each turn raises to its lease so a superseded holder cannot write,
                or None to write sessions unfenced.
            pollers: The pollers to run.
            config: The scheduling configuration. Defaults to `SupervisorConfig()`.
            open_work: Reports whether an SME still has open work after a completed
                turn, which earns it a default re-wake. None schedules no default
                re-wakes.
            on_capped: Records that an SME's turn stopped at its per-turn limits, or
                None to only log it.
            kill_switch: The global kill switch, read before every claim and while
                turns run, or None to run without one.
            budget: The daily budgets each turn reserves against once its wake is
                claimed, or None to run without them.
            on_budget_paused: Told each wake a full daily budget refused, with the cap
                it hit, such as to comment on its issues, or None to only log.
            stop: Where a human's stop reaches a running turn, which it cancels, or None
                to stop only between turns.
            progress: Reports each turn into the tracker's agent session, or None to
                report nothing.
            turn_scope: Opens a scope around each turn for its wake, such as
                `TrackerAuditMirror.turn`, or None for no scope.
            turn_leases: Holds each running turn's lease so events can be delivered
                into the turn, or None to leave every event for the next claim.
            waiting: Counts turns blocked on a delegated answer, which hold no slot of
                the concurrency cap, or None to count every running turn.
            holds: Records why a released wake is held back, for `omnissiah status`, or
                None to record nothing.
            clock: Returns the current, timezone-aware time.
            sleep: Waits for a duration. Tests pass a virtual-time sleep.
        """
        self._queue = queue
        self._registry = registry
        self._sessions = sessions
        self._runtime = runtime
        self._project_key = project_key
        self._fenced = fenced
        self._pollers = tuple(pollers)
        self._config = SupervisorConfig() if config is None else config
        self._retry = self._config.retry_policy
        self._open_work = open_work
        self._on_capped = on_capped
        self._kill_switch = kill_switch
        self._killed: KillSwitchState | None = None
        self._budget = budget
        self._on_budget_paused = on_budget_paused
        self._budget_exhausted = False
        self._stop = stop
        self._progress = progress
        self._turn_scope = turn_scope
        self._turn_leases = turn_leases
        self._waiting = waiting
        self._holds = holds
        self._clock = clock
        self._sleep = sleep
        self._stopping = asyncio.Event()
        self._halting = asyncio.Event()
        self._reloading = False
        self._stop_requested = False
        self._turns: set[asyncio.Task[None]] = set()
        self._paused_until: datetime | None = None
        self._failures: dict[str, int] = {}

    @property
    def paused_until(self) -> datetime | None:
        """When claims resume after a usage limit or auth failure, or None if not paused."""
        return self._paused_until

    @property
    def killed(self) -> KillSwitchState | None:
        """The kill switch as last read, if it was engaged, or None."""
        return self._killed

    @property
    def budget_exhausted(self) -> bool:
        """Whether the global daily ceiling had no room for a turn when last tried."""
        return self._budget_exhausted

    @property
    def reload_requested(self) -> bool:
        """Whether the run ended, or is ending, for `request_reload` rather than a stop."""
        return self._reloading and not self._stop_requested

    def stop(self) -> None:
        """Ask the supervisor to shut down gracefully. Safe to call more than once."""
        if not self._stopping.is_set():
            logger.info("supervisor stopping")
        self._stop_requested = True
        self._stopping.set()
        self._halting.set()

    def request_reload(self) -> None:
        """End the run for a rebuild once every running turn finishes.

        Nothing new is claimed from now on. Running turns are never cancelled for a
        reload; once they finish, pollers stop and `run` returns. Safe to call more than
        once.
        """
        if not self._reloading:
            logger.info("supervisor reloading once running turns finish")
        self._reloading = True
        self._halting.set()

    def replace_budget(
        self, budget: Budget | None, on_budget_paused: BudgetPausedHook | None = None
    ) -> None:
        """Reserve the next turns against different daily budgets.

        Turns already running settle against the budget they reserved from.

        Args:
            budget: The daily budgets, or None to run without them.
            on_budget_paused: Told each wake the new budgets refuse, or None to only log.
        """
        self._budget = budget
        self._on_budget_paused = on_budget_paused
        if budget is None:
            self._budget_exhausted = False

    async def serve(self) -> None:
        """Run until SIGINT or SIGTERM, or until `stop` is called.

        Raises:
            CloudRuntimeError: If the runtime authenticates through Bedrock.
        """
        signals = ShutdownSignals()
        signals.install()
        try:
            await signals.serve(self)
        finally:
            signals.remove()

    async def run(self) -> None:
        """Run pollers and turns until `stop` is called, then shut down gracefully.

        Raises:
            CloudRuntimeError: If the runtime authenticates through Bedrock. Nothing was
                polled or claimed.
        """
        status = await self._runtime.preflight()
        if status.auth_mode is AuthMode.BEDROCK:
            msg = "local mode runs on the Claude login, not Bedrock"
            raise CloudRuntimeError(msg)
        logger.info(
            "supervisor started",
            extra={
                "holder": self._config.holder,
                "max_concurrent_turns": self._config.max_concurrent_turns,
                "pollers": len(self._pollers),
            },
        )
        pollers = [asyncio.create_task(self._poll_forever(poller)) for poller in self._pollers]
        if self._kill_switch is not None:
            pollers.append(asyncio.create_task(self._watch_kill_switch()))
        try:
            await self._dispatch()
            if self.reload_requested:
                await self._finish_turns()
        finally:
            self._stopping.set()
            await self._drain(pollers)
        logger.info(
            "supervisor paused for a reload" if self.reload_requested else "supervisor stopped"
        )

    async def _finish_turns(self) -> None:
        """Wait for every running turn to finish, or until a stop is requested."""
        if self._turns:
            await _first(asyncio.wait(set(self._turns)), self._stopping.wait())

    async def _pause(self, delay: timedelta, until: asyncio.Event | None = None) -> None:
        """Wait for a duration, or until a stop is requested.

        Args:
            delay: How long to wait.
            until: Ends the wait early when set; defaults to the stop request.
        """
        event = self._stopping if until is None else until
        await _first(self._sleep(delay), event.wait())

    async def _poll_forever(self, poller: Poller) -> None:
        """Poll one poller on its interval until a stop is requested.

        Args:
            poller: The poller.
        """
        name = type(poller).__name__
        while not self._stopping.is_set():
            try:
                await poller.poll_once()
            except Exception:
                logger.exception("poll failed", extra={"poller": name})
            await self._pause(poller.interval)

    async def _dispatch(self) -> None:
        """Claim wakes and start turns until a stop or a reload is requested."""
        while not self._halting.is_set():
            now = self._clock()
            if self._paused_until is not None:
                if now < self._paused_until:
                    await self._pause(self._paused_until - now, self._halting)
                    continue
                logger.info("claims resumed")
                self._paused_until = None
            if await self._read_kill_switch() is not None:
                await self._pause(self._config.kill_switch_interval, self._halting)
                continue
            waiting = 0 if self._waiting is None else self._waiting.count
            if len(self._turns) - waiting >= self._config.max_concurrent_turns:
                running = asyncio.wait(set(self._turns), return_when=asyncio.FIRST_COMPLETED)
                races: list[Awaitable[object]] = [running, self._halting.wait()]
                if self._waiting is not None:
                    races.append(self._waiting.changed(self._waiting.generation))
                await _first(*races)
                continue
            lease = await self._claim()
            if lease is None:
                await self._pause(self._config.idle_interval, self._halting)
                continue
            funding = await self._fund(lease)
            if funding is None:
                continue
            task = asyncio.create_task(self._handle(lease, funding), name=f"turn:{lease.agent_id}")
            self._turns.add(task)
            task.add_done_callback(self._turns.discard)

    async def _watch_kill_switch(self) -> None:
        """Read the kill switch on its interval until a stop is requested."""
        while not self._stopping.is_set():
            await self._read_kill_switch()
            await self._pause(self._config.kill_switch_interval)

    async def _read_kill_switch(self) -> KillSwitchState | None:
        """Read the kill switch, and cancel every running turn while it is engaged.

        A failed read is logged and the last state read is kept.

        Returns:
            The switch's state if it is engaged, or None.
        """
        if self._kill_switch is None:
            return None
        try:
            state = await self._kill_switch.kill_switch()
        except Exception:
            logger.exception("reading the kill switch failed")
            return self._killed
        if state is not None and self._killed is None:
            logger.warning(
                "kill switch engaged; claiming nothing and cancelling running turns",
                extra={"reason": state.reason, "engaged_at": state.engaged_at.isoformat()},
            )
        elif state is None and self._killed is not None:
            logger.info("kill switch released; claims resumed")
        self._killed = state
        if state is not None:
            for task in self._turns:
                if not task.cancelling():
                    task.cancel()
        return state

    async def _fund(self, lease: Lease) -> _Funding | None:
        """Reserve a claimed wake's turn against the daily budgets, or release the wake.

        A budget or registry that fails to answer is logged and counts as an exhausted
        global ceiling.

        Args:
            lease: The lease on the claimed wake.

        Returns:
            The funding to run the turn with, or None if a budget refused it and its wake
            was released.
        """
        budget = self._budget
        if budget is None:
            return _Funding(None)
        agent_id = lease.agent_id
        amount = self._config.turn_reservation_micro_usd
        try:
            sme = await self._registry.get(agent_id)
            outcome = await budget.reserve(agent_id, amount, sme.scope_ids)
        except Exception:
            logger.exception("reserving against the daily budget failed")
            outcome = BudgetRefusal(scope_id=None, resets_at=next_budget_reset(self._clock()))
            failed = True
        else:
            failed = False
        if isinstance(outcome, BudgetRefusal):
            await self._refuse(lease, outcome, notify=not failed)
            return None
        if self._budget_exhausted:
            logger.info("daily budget has room; claims resumed")
        self._budget_exhausted = False
        return _Funding(outcome, budget)

    async def _refuse(self, lease: Lease, refusal: BudgetRefusal, *, notify: bool) -> None:
        """Pause a claimed wake that a full daily budget refused.

        Args:
            lease: The lease on the refused wake.
            refusal: The cap it hit and when that resets.
            notify: Whether to pass it to the `on_budget_paused` hook, which a failed
                budget read does not.
        """
        now = self._clock()
        retry_at = min(now + self._config.budget_retry, refusal.resets_at)
        fields = {
            "reservation_micro_usd": self._config.turn_reservation_micro_usd,
            "resets_at": refusal.resets_at.isoformat(),
        }
        if refusal.scope_id is None:
            if not self._budget_exhausted:
                logger.warning(
                    "daily budget exhausted; pausing every SME until it frees or resets",
                    extra=fields,
                )
            self._budget_exhausted = True
        else:
            logger.info(
                "scope daily budget reached; pausing its SME until it frees or resets",
                extra={**fields, "scope_id": refusal.scope_id},
            )
        scope = "daily budget" if refusal.scope_id is None else f"{refusal.scope_id} daily budget"
        await self._release(_Held(lease), retry_at, Hold(HoldKind.BUDGET, detail=scope))
        if not notify or self._on_budget_paused is None:
            return
        try:
            await self._on_budget_paused(lease.wake, refusal)
        except Exception:
            logger.exception("reporting a budget pause failed")

    async def _refund(self, funding: _Funding, spent_micro_usd: int | None) -> None:
        """Settle a turn's reservation, logging rather than raising if the budget fails.

        Args:
            funding: The turn's funding.
            spent_micro_usd: What the turn cost, or None to keep the whole reservation.
        """
        reservation, budget = funding.reservation, funding.budget
        if reservation is None or budget is None:
            return
        spent = reservation.micro_usd if spent_micro_usd is None else spent_micro_usd
        try:
            await budget.settle(reservation, spent)
        except Exception:
            logger.exception("settling against the daily budget failed")

    async def _claim(self) -> Lease | None:
        """Claim the next wake, treating a queue failure as nothing claimable.

        Returns:
            The lease, or None if nothing is claimable or the queue failed.
        """
        try:
            return await self._queue.claim(self._config.holder, self._config.lease_ttl)
        except Exception:
            logger.exception("claim failed")
            return None

    async def _drain(self, pollers: list[asyncio.Task[None]]) -> None:
        """Let pollers and in-flight turns finish within the grace period, then cancel them.

        Args:
            pollers: The poller tasks.
        """
        tasks = {*pollers, *self._turns}
        if not tasks:
            return
        await _first(asyncio.wait(tasks), self._sleep(self._config.shutdown_grace))
        unfinished = [task for task in tasks if not task.done()]
        if unfinished:
            logger.warning(
                "cancelling tasks after the shutdown grace", extra={"tasks": len(unfinished)}
            )
        for task in unfinished:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _handle(self, lease: Lease, funding: _Funding) -> None:
        """Run one claimed wake's turn, settle its funding, and end its lease by the outcome.

        Args:
            lease: The lease on the wake.
            funding: What the turn holds against the daily budget.

        Raises:
            asyncio.CancelledError: If the supervisor cancelled the turn at shutdown or
                for the kill switch. The lease was released and the funding settled first.
        """
        spent: int | None = None
        try:
            spent = await self._run(lease)
        finally:
            await self._refund(funding, spent)

    async def _run(self, lease: Lease) -> int | None:
        """Run one claimed wake's turn and end its lease by the outcome.

        Args:
            lease: The lease on the wake.

        Returns:
            What the turn cost, in millionths of a US dollar, or None if it is unknown
            because the turn raised.

        Raises:
            asyncio.CancelledError: If the supervisor cancelled the turn at shutdown or
                for the kill switch. The lease was released first.
        """
        held = _Held(lease)
        with traced(
            SpanName.DEQUEUE,
            kind=SpanKind.CONSUMER,
            context=extract_context(lease.trace_context),
            **wake_fields(lease.wake),
        ):
            turn = asyncio.create_task(self._turn(held))
            keeper = asyncio.create_task(self._keep_alive(held, turn))
            try:
                result = await turn
            except asyncio.CancelledError:
                if held.lost:
                    return None
                await asyncio.wait({turn})
                cause = "the kill switch" if self._killed is not None else "shutdown"
                logger.warning("turn cancelled; releasing its wake", extra={"cause": cause})
                await self._release(held, None)
                raise
            except LeaseLostError:
                logger.warning("lease superseded; abandoning the turn")
                held.lost = True
                return None
            except SmeUnavailableError as error:
                logger.info("SME unavailable", extra={"status": error.sme.status.value})
                await self._release(
                    held,
                    self._clock() + self._config.unavailable_retry,
                    Hold(HoldKind.UNAVAILABLE, detail=error.sme.status.value),
                )
                return 0
            except Exception:
                logger.exception("turn raised")
                await self._fail(held)
                return None
            finally:
                keeper.cancel()
                await asyncio.gather(keeper, return_exceptions=True)
            await self._settle(held, result)
            return result.cost_micro_usd

    async def _turn(self, held: _Held) -> TurnResult:
        """Run one wake's turn inside its turn scope and a TURN span with a fresh turn id.

        With a fenced store, the turn's session writes are fenced by the held lease,
        read afresh on each write so renewals are seen.

        Args:
            held: The lease on the claimed wake.

        Returns:
            The turn's result.
        """
        wake = held.lease.wake
        fence = None if self._fenced is None else TurnFence(self._fenced, lambda: held.lease)
        scope = nullcontext() if self._turn_scope is None else self._turn_scope(wake)
        leases = (
            nullcontext()
            if self._turn_leases is None
            else self._turn_leases.hold(wake.agent_id, lambda: held.lease)
        )
        fields = wake_fields(wake)
        fields["turn_id"] = uuid4().hex
        with traced(SpanName.TURN, **fields), leases:
            async with scope:
                return await run_sme_turn(
                    wake,
                    registry=self._registry,
                    sessions=self._sessions,
                    runtime=self._runtime,
                    project_key=self._project_key,
                    clock=self._clock,
                    stop=self._stop,
                    progress=self._progress,
                    fence=fence,
                )

    async def _keep_alive(self, held: _Held, turn: asyncio.Task[TurnResult]) -> None:
        """Renew a running turn's lease, and cancel the turn if the lease is lost.

        Args:
            held: The lease being renewed.
            turn: The turn the lease covers.
        """
        while True:
            await self._sleep(self._config.renew_interval)
            try:
                held.lease = await self._queue.renew(held.lease, self._config.lease_ttl)
            except LeaseLostError:
                logger.warning("lease lost; abandoning the turn")
                held.lost = True
                turn.cancel()
                return
            except Exception:
                logger.exception("lease renewal failed")

    def _resume_time(self, rate_limit: RateLimit | None, now: datetime) -> datetime:
        """Decide when work may resume after the account's usage limit warned or rejected.

        Args:
            rate_limit: The usage-limit state the turn reported, if any.
            now: The current time.

        Returns:
            The limit's reset time plus jitter, or now plus the default backoff and jitter
            if the reset time is unknown or already past.
        """
        jitter = self._config.rate_limit_jitter
        resets_at = None if rate_limit is None else rate_limit.resets_at
        if resets_at is not None and resets_at > now:
            return resets_at + jitter
        return now + DEFAULT_RATE_LIMIT_BACKOFF + jitter

    def _pause_claims(self, until: datetime, reason: str) -> None:
        """Stop claiming new wakes until a time, keeping any later pause in force.

        Args:
            until: When claims may resume.
            reason: Why claims pause, for the log.
        """
        if self._paused_until is None or until > self._paused_until:
            self._paused_until = until
        logger.warning(
            "claims paused", extra={"reason": reason, "until": self._paused_until.isoformat()}
        )

    async def _settle(self, held: _Held, result: TurnResult) -> None:
        """End a finished turn's lease by its outcome.

        Args:
            held: The turn's lease.
            result: What the turn returned.
        """
        now = self._clock()
        rate_limit = result.rate_limit
        match result.outcome:
            case TurnOutcome.COMPLETED:
                self._forget_failures(held.lease.wake)
                await self._complete(held)
                if rate_limit is not None and not rate_limit.accepts_new_work:
                    self._pause_claims(
                        self._resume_time(rate_limit, now),
                        f"usage limit {rate_limit.status} on window {rate_limit.window} "
                        f"at utilization {rate_limit.utilization}",
                    )
                await self._schedule_default_rewake(held.lease.agent_id)
            case TurnOutcome.CAPPED:
                agent_id = held.lease.agent_id
                logger.warning("turn capped", extra={"notes": list(result.notes)})
                self._forget_failures(held.lease.wake)
                await self._complete(held)
                await self._record_capped(agent_id)
                await self._schedule_default_rewake(agent_id)
            case TurnOutcome.RATE_LIMITED:
                resume = self._resume_time(rate_limit, now)
                await self._release(held, resume, Hold(HoldKind.RATE_LIMIT))
                self._pause_claims(resume, "usage limit reached")
            case TurnOutcome.AUTH_FAILED:
                resume = now + self._config.auth_retry
                await self._release(held, resume, Hold(HoldKind.AUTH_RETRY))
                self._pause_claims(resume, "authentication failed")
            case TurnOutcome.FAILED:
                logger.warning("turn failed", extra={"notes": list(result.notes)})
                await self._fail(held)

    async def _fail(self, held: _Held) -> None:
        """Retry a failed turn's events after the backoff, or abandon them past the cap.

        The wake's failure count is the most any of its events has failed, plus this
        failure. Only the wake's own events back off, so the SME's other events stay
        claimable. A turn that failed while the supervisor is stopping was cut short by
        the shutdown, so its wake is released to run again now and counts as no failure.

        Args:
            held: The failed turn's lease.
        """
        wake = held.lease.wake
        if self._stopping.is_set():
            logger.warning("turn ended by shutdown; releasing its wake")
            await self._release(held, None)
            return
        event_ids = [event.event_id for event in wake.events]
        failures = max((self._failures.get(event_id, 0) for event_id in event_ids), default=0) + 1
        delay = self._retry.retry_delay(failures)
        if delay is None:
            self._forget_failures(wake)
            logger.error(
                "wake abandoned after repeated failures",
                extra={"failures": failures, "event_ids": event_ids},
            )
            await self._complete(held)
            return
        for event_id in event_ids:
            self._failures[event_id] = failures
        retry_at = self._clock() + delay
        try:
            await self._queue.defer(held.lease, retry_at=retry_at)
        except LeaseLostError:
            logger.warning("lease lost before the turn could defer it")
            return
        await record_hold(
            self._holds,
            held.lease.agent_id,
            retry_at,
            Hold(HoldKind.FAILURE_BACKOFF, attempt=failures),
        )

    def _forget_failures(self, wake: Wake) -> None:
        """Drop the failure counts of a wake's events once its turn has ended for good.

        Args:
            wake: The wake whose turn completed or was abandoned.
        """
        for event in wake.events:
            self._failures.pop(event.event_id, None)

    async def _record_capped(self, agent_id: AgentId) -> None:
        """Record a capped turn through the hook, logging rather than raising if it fails.

        Args:
            agent_id: The SME whose turn was capped.
        """
        if self._on_capped is None:
            return
        try:
            await self._on_capped(agent_id)
        except Exception:
            logger.exception("recording a capped turn failed")

    async def _schedule_default_rewake(self, agent_id: AgentId) -> None:
        """Schedule a default re-wake for an SME whose completed turn left open work.

        A failing open-work check or queue is logged, since the turn itself completed.

        Args:
            agent_id: The SME whose turn completed.
        """
        if self._open_work is None:
            return
        try:
            rewake = default_rewake(
                agent_id, now=self._clock(), open_work=await self._open_work(agent_id)
            )
            if rewake is not None:
                await schedule_rewake(self._queue, rewake)
        except Exception:
            logger.exception("default re-wake failed")

    async def _complete(self, held: _Held) -> None:
        """Complete a lease, logging rather than raising if it was lost.

        Args:
            held: The lease.
        """
        try:
            await self._queue.complete(held.lease)
        except LeaseLostError:
            logger.warning("lease lost before the turn could complete it")

    async def _release(
        self, held: _Held, retry_at: datetime | None, hold: Hold | None = None
    ) -> None:
        """Release a lease's wake back to the queue, logging rather than raising if lost.

        Args:
            held: The lease.
            retry_at: The earliest time the wake may run again, or None for now.
            hold: Why the wake is held until `retry_at`, recorded for `omnissiah status`,
                or None if no reason is known.
        """
        try:
            await self._queue.release(held.lease, retry_at=retry_at)
        except LeaseLostError:
            logger.warning("lease lost before the turn could release it")
            return
        await record_hold(self._holds, held.lease.agent_id, retry_at, hold)


class ShutdownSignals:
    """Routes SIGINT and SIGTERM to the supervisor running now, for as long as installed.

    Installed once for a run that wires several supervisors in turn, a signal that lands
    between two of them stops the next one instead of killing the process.
    """

    def __init__(self) -> None:
        """Create the router, with no signal received and no supervisor running."""
        self._received = False
        self._running: Supervisor | None = None

    @property
    def received(self) -> bool:
        """Whether SIGINT or SIGTERM arrived since `install`."""
        return self._received

    def install(self) -> None:
        """Handle SIGINT and SIGTERM on the running event loop."""
        loop = asyncio.get_running_loop()
        for signum in SHUTDOWN_SIGNALS:
            loop.add_signal_handler(signum, self._receive)

    def remove(self) -> None:
        """Give SIGINT and SIGTERM back their default handling."""
        loop = asyncio.get_running_loop()
        for signum in SHUTDOWN_SIGNALS:
            loop.remove_signal_handler(signum)

    async def serve(self, supervisor: Supervisor) -> None:
        """Run a supervisor, stopping it for a signal received before or while it runs.

        Args:
            supervisor: The supervisor to run.
        """
        self._running = supervisor
        if self._received:
            supervisor.stop()
        try:
            await supervisor.run()
        finally:
            self._running = None

    def _receive(self) -> None:
        """Record the signal and stop the supervisor running now, if any."""
        self._received = True
        if self._running is not None:
            self._running.stop()
