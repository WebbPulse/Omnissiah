"""Tests for the local supervisor, driven on virtual time against the in-memory fakes."""

from __future__ import annotations

import ast
import asyncio
import heapq
import inspect
import itertools
import logging
import os
import signal
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.core import (
    DEFAULT_REWAKE_DELAY,
    DEFAULT_REWAKE_SOURCE,
    AgentId,
    AuthMode,
    BudgetRefusal,
    Event,
    LeaseLostError,
    RateLimit,
    RateLimitStatus,
    Reservation,
    RuntimeStatus,
    TurnOutcome,
    TurnResult,
    Wake,
    WakeReason,
)
from omnissiah.core.manifest import Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import (
    ActivityKind,
    Actor,
    ActorKind,
    Issue,
    IssueKey,
    Status,
    StatusCategory,
)
from omnissiah.core.progress import (
    ACKNOWLEDGEMENT,
    STOPPED_RESPONSE,
    LiveSessions,
    SessionProgress,
)
from omnissiah.core.registry import DEFAULT_AUTONOMY, Sme, SmeStatus
from omnissiah.core.stop import StopBoard
from omnissiah.local import supervisor as supervisor_module
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.supervisor import (
    CloudRuntimeError,
    ShutdownSignals,
    Supervisor,
    SupervisorConfig,
    default_holder,
    system_clock,
    system_sleep,
)
from tests.fakes import (
    EPOCH,
    InMemoryBudget,
    InMemoryKillSwitch,
    InMemoryLockQueue,
    InMemoryRegistryStore,
    InMemorySessionStore,
    InMemoryTracker,
    ManualClock,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator, Sequence
    from datetime import datetime
    from pathlib import Path

    from omnissiah.core import Lease, LockQueue, OpenWork, SessionRef
    from omnissiah.core.registry import KillSwitchState
    from omnissiah.local.supervisor import BudgetPausedHook, CappedHook, TurnLeases, TurnScope

pytestmark = [pytest.mark.anyio, pytest.mark.functional]

ALPHA = AgentId("alpha")
BETA = AgentId("beta")
GAMMA = AgentId("gamma")
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
ISSUE = IssueKey("OMNI-1")
CONFIG = SupervisorConfig(
    max_concurrent_turns=2,
    lease_ttl=timedelta(seconds=60),
    renew_interval=timedelta(seconds=20),
    idle_interval=timedelta(seconds=5),
    shutdown_grace=timedelta(seconds=30),
    failure_retry=timedelta(minutes=5),
    unavailable_retry=timedelta(minutes=15),
    auth_retry=timedelta(minutes=10),
    rate_limit_jitter=timedelta(seconds=7),
    kill_switch_interval=timedelta(seconds=2),
    holder="test",
)
MINUTE = timedelta(minutes=1)
MINUTE_POLLS = replace(CONFIG, idle_interval=MINUTE, kill_switch_interval=MINUTE)


class VirtualTime:
    """A sleep that waits on a manual clock, which the test advances."""

    def __init__(self, clock: ManualClock) -> None:
        """Create the timer.

        Args:
            clock: The clock to advance.
        """
        self.clock = clock
        self._timers: list[tuple[datetime, int, asyncio.Future[None]]] = []
        self._order = itertools.count()

    async def sleep(self, delay: timedelta) -> None:
        """Wait until the clock reaches now plus a delay.

        Args:
            delay: How long to wait.
        """
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._timers, (self.clock.now + delay, next(self._order), future))
        await future

    async def advance(self, delta: timedelta) -> None:
        """Move the clock forward, firing every timer due on the way.

        Args:
            delta: How far to move.
        """
        target = self.clock.now + delta
        await settle()
        while self._timers and self._timers[0][0] <= target:
            deadline, _, future = heapq.heappop(self._timers)
            self.clock.now = max(self.clock.now, deadline)
            if not future.done():
                future.set_result(None)
            await settle()
        self.clock.now = target
        await settle()


async def settle() -> None:
    """Let every ready task run until the loop goes quiet."""
    for _ in range(200):
        await asyncio.sleep(0)


@dataclass(slots=True)
class GatedRuntime:
    """A runtime whose turns wait until the test opens their gate.

    Attributes:
        auth_mode: The auth mode preflight reports.
        outcomes: The result each agent's next turn returns, by agent.
        gated: Whether turns wait for their gate.
        started: The agents whose turns started, in order.
        cancelled: The agents whose turns were cancelled.
        gates: Each running agent's gate.
        raises: Agents whose turns raise.
        failing: Agents whose turns always fail.
        turn_started: Set when any turn starts.
    """

    auth_mode: AuthMode = AuthMode.SUBSCRIPTION
    outcomes: dict[AgentId, TurnResult] = field(default_factory=dict[AgentId, TurnResult])
    gated: bool = False
    started: list[AgentId] = field(default_factory=list[AgentId])
    cancelled: list[AgentId] = field(default_factory=list[AgentId])
    gates: dict[AgentId, asyncio.Event] = field(default_factory=dict[AgentId, asyncio.Event])
    raises: set[AgentId] = field(default_factory=set[AgentId])
    failing: set[AgentId] = field(default_factory=set[AgentId])
    turn_started: asyncio.Event = field(default_factory=asyncio.Event)

    async def preflight(self) -> RuntimeStatus:
        """Report the configured auth mode.

        Returns:
            The runtime status.
        """
        return RuntimeStatus(auth_mode=self.auth_mode, autocompact_threshold_tokens=185_000)

    def open(self, agent_id: AgentId) -> None:
        """Let an agent's running turn finish.

        Args:
            agent_id: The agent.
        """
        self.gates[agent_id].set()

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Wait for the gate if gated, then return the scripted or a completed result.

        Args:
            wake: The wake.
            session: The session to resume.

        Returns:
            The result.

        Raises:
            RuntimeError: If the agent is set to raise.
        """
        agent_id = wake.agent_id
        self.started.append(agent_id)
        self.turn_started.set()
        if self.gated:
            gate = self.gates[agent_id] = asyncio.Event()
            try:
                await gate.wait()
            except asyncio.CancelledError:
                self.cancelled.append(agent_id)
                raise
        if agent_id in self.raises:
            msg = "runtime crashed"
            raise RuntimeError(msg)
        if agent_id in self.failing:
            return TurnResult(agent_id, TurnOutcome.FAILED, session, cost_micro_usd=0)
        default = TurnResult(agent_id, TurnOutcome.COMPLETED, session, cost_micro_usd=0)
        return self.outcomes.pop(agent_id, default)


@dataclass(slots=True)
class CountingPoller:
    """A poller that counts its polls and can enqueue a wake or fail.

    Attributes:
        interval: How long between polls.
        queue: Where to enqueue `wake` on the first poll, if set.
        wake: The wake to enqueue.
        fail: Whether every poll raises.
        polls: How many polls ran.
    """

    interval: timedelta
    queue: LockQueue | None = None
    wake: Wake | None = None
    fail: bool = False
    polls: int = 0

    async def poll_once(self) -> None:
        """Count the poll, enqueue the wake once, and raise if told to.

        Raises:
            RuntimeError: If the poller is set to fail.
        """
        self.polls += 1
        if self.queue is not None and self.wake is not None:
            await self.queue.enqueue(self.wake)
            self.wake = None
        if self.fail:
            msg = "upstream down"
            raise RuntimeError(msg)


class FlakyQueue(InMemoryLockQueue):
    """An in-memory queue whose operations can be made to fail."""

    def __init__(self, clock: ManualClock) -> None:
        """Create the queue.

        Args:
            clock: The queue's clock.
        """
        super().__init__(clock)
        self.claim_failures = 0
        self.renew_failures = 0
        self.lose_on_complete = False
        self.lose_on_release = False

    async def claim(self, holder: str, ttl: timedelta) -> Lease | None:
        """Fail while failures remain, then claim.

        Args:
            holder: Who is claiming.
            ttl: How long the lease lasts.

        Returns:
            The lease, or None.

        Raises:
            OSError: While claim failures remain.
        """
        if self.claim_failures:
            self.claim_failures -= 1
            msg = "database is locked"
            raise OSError(msg)
        return await super().claim(holder, ttl)

    async def renew(self, lease: Lease, ttl: timedelta) -> Lease:
        """Fail while failures remain, then renew.

        Args:
            lease: The lease.
            ttl: How long it lasts from now.

        Returns:
            The renewed lease.

        Raises:
            OSError: While renew failures remain.
        """
        if self.renew_failures:
            self.renew_failures -= 1
            msg = "database is locked"
            raise OSError(msg)
        return await super().renew(lease, ttl)

    async def complete(self, lease: Lease) -> None:
        """Complete, or report the lease lost if told to.

        Args:
            lease: The lease.

        Raises:
            LeaseLostError: If set to lose it.
        """
        if self.lose_on_complete:
            msg = "lost"
            raise LeaseLostError(msg)
        await super().complete(lease)

    async def release(self, lease: Lease, *, retry_at: datetime | None = None) -> None:
        """Release, or report the lease lost if told to.

        Args:
            lease: The lease.
            retry_at: When the wake may run again.

        Raises:
            LeaseLostError: If set to lose it.
        """
        if self.lose_on_release:
            msg = "lost"
            raise LeaseLostError(msg)
        await super().release(lease, retry_at=retry_at)

    async def defer(self, lease: Lease, *, retry_at: datetime) -> None:
        """Defer, or report the lease lost if told to release it as lost.

        Args:
            lease: The lease.
            retry_at: When the lease's events may run again.

        Raises:
            LeaseLostError: If set to lose it on release.
        """
        if self.lose_on_release:
            msg = "lost"
            raise LeaseLostError(msg)
        await super().defer(lease, retry_at=retry_at)


def sme(agent_id: AgentId, status: SmeStatus = SmeStatus.DORMANT) -> Sme:
    """Build an SME.

    Args:
        agent_id: Its agent ID.
        status: Its status.

    Returns:
        The SME.
    """
    return Sme(
        agent_id=agent_id,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
        name=agent_id,
        status=status,
        autonomy=DEFAULT_AUTONOMY,
        model=Model.FABLE,
        scope_ids=(),
    )


def wake(agent_id: AgentId, event_id: str = "e1") -> Wake:
    """Build a one-event wake.

    Args:
        agent_id: The agent to wake.
        event_id: The event's ID.

    Returns:
        The wake.
    """
    event = Event(
        event_id=event_id,
        agent_id=agent_id,
        reason=WakeReason.COMMENT,
        occurred_at=EPOCH,
        subject="OMNI-1",
    )
    return Wake(agent_id=agent_id, events=(event,))


@dataclass(slots=True)
class Harness:
    """A supervisor wired to fakes on virtual time.

    Attributes:
        clock: The shared clock.
        time: The virtual sleep.
        queue: The lock queue.
        registry: The SME registry.
        runtime: The runtime.
        supervisor: The supervisor under test.
        task: The running supervisor, once started.
    """

    clock: ManualClock
    time: VirtualTime
    queue: FlakyQueue
    registry: InMemoryRegistryStore
    runtime: GatedRuntime
    supervisor: Supervisor
    task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start the supervisor and let it reach its first wait."""
        self.task = asyncio.create_task(self.supervisor.run())
        await settle()

    async def shutdown(self) -> None:
        """Stop the supervisor and wait for it to finish."""
        assert self.task is not None
        self.supervisor.stop()
        await self.time.advance(CONFIG.shutdown_grace)
        await self.task


def harness(  # noqa: PLR0913
    *agents: AgentId,
    runtime: GatedRuntime | None = None,
    pollers: tuple[CountingPoller, ...] = (),
    config: SupervisorConfig = CONFIG,
    open_work: OpenWork | None = None,
    on_capped: CappedHook | None = None,
    kill_switch: InMemoryKillSwitch | None = None,
    budget: InMemoryBudget | None = None,
    stop: StopBoard | None = None,
    progress: SessionProgress | None = None,
    turn_scope: TurnScope | None = None,
    fenced: InMemorySessionStore | None = None,
    on_budget_paused: BudgetPausedHook | None = None,
    turn_leases: TurnLeases | None = None,
) -> Harness:
    """Wire a supervisor to fakes, with the given SMEs registered.

    Args:
        agents: The SMEs to register.
        runtime: The runtime, or a default completing one.
        pollers: The pollers.
        config: The supervisor configuration.
        open_work: The open-work check, if any.
        on_capped: Records a capped turn, if anything should.
        kill_switch: The kill switch, or None to run without one.
        budget: The daily budget, or None to run without one.
        stop: Where stops arrive, or None to never stop mid-turn.
        progress: Reports each turn into its agent session, or None to report nothing.
        turn_scope: Wraps each turn, or None to run turns bare.
        fenced: The fenced session store, or None to run turns unfenced.
        on_budget_paused: Reports a wake paused at a daily budget, or None for nothing.
        turn_leases: Holds each running turn's lease, or None to hold none.

    Returns:
        The harness.
    """
    clock = ManualClock()
    time = VirtualTime(clock)
    queue = FlakyQueue(clock)
    registry = InMemoryRegistryStore()
    for agent_id in agents:
        registry.smes[agent_id] = sme(agent_id)
    runtime = GatedRuntime() if runtime is None else runtime
    supervisor = Supervisor(
        queue=queue,
        registry=registry,
        sessions=InMemorySessionStore(clock) if fenced is None else fenced,
        runtime=runtime,
        project_key=lambda agent_id: f"work-{agent_id}",
        pollers=pollers,
        config=config,
        open_work=open_work,
        on_capped=on_capped,
        kill_switch=kill_switch,
        budget=budget,
        stop=stop,
        progress=progress,
        turn_scope=turn_scope,
        fenced=fenced,
        on_budget_paused=on_budget_paused,
        turn_leases=turn_leases,
        clock=clock,
        sleep=time.sleep,
    )
    return Harness(clock, time, queue, registry, runtime, supervisor)


@dataclass
class RecordingLeases:
    """Records each running turn's held lease, as `LeaseInbox` would hold it.

    Attributes:
        held: Reads the current lease of each turn holding one.
        released: The SMEs whose turns let their lease go, in order.
    """

    held: dict[AgentId, Callable[[], Lease]] = field(
        default_factory=dict[AgentId, "Callable[[], Lease]"]
    )
    released: list[AgentId] = field(default_factory=list[AgentId])

    @contextmanager
    def hold(self, agent_id: AgentId, lease: Callable[[], Lease]) -> Generator[None]:
        """Record the hold for as long as the block runs.

        Args:
            agent_id: The SME whose turn runs.
            lease: Reads the turn's current lease.

        Yields:
            Nothing; the turn runs inside.
        """
        self.held[agent_id] = lease
        try:
            yield
        finally:
            del self.held[agent_id]
            self.released.append(agent_id)


async def test_runs_a_queued_wake_and_completes_its_lease() -> None:
    """A claimed wake runs one turn, records the wake and completes the lease."""
    h = harness(ALPHA)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.runtime.started == [ALPHA]
    assert not h.queue.leases
    assert not h.queue.pending
    assert h.registry.smes[ALPHA].status is SmeStatus.DORMANT
    assert h.registry.smes[ALPHA].last_wake == EPOCH
    await h.shutdown()


async def test_a_stop_cancels_the_running_turn_inside_its_scope_and_reports_it() -> None:
    """A noticed stop cancels the running turn, closes its session as stopped, ends scope."""
    tracker = InMemoryTracker(BOT)
    tracker.add_issue(Issue(ISSUE, "t", Status("Todo", StatusCategory.UNSTARTED)))
    board = StopBoard()
    scoped: list[str] = []

    @asynccontextmanager
    async def scope(turn_wake: Wake) -> AsyncGenerator[None]:
        """Record entering and leaving the turn's scope.

        Args:
            turn_wake: The wake the turn handles.

        Yields:
            Nothing; the turn runs inside.
        """
        scoped.append(f"enter {turn_wake.agent_id}")
        try:
            yield
        finally:
            scoped.append(f"exit {turn_wake.agent_id}")

    h = harness(
        ALPHA,
        runtime=GatedRuntime(gated=True),
        stop=board,
        progress=SessionProgress(tracker, LiveSessions()),
        turn_scope=scope,
    )
    (event,) = wake(ALPHA).events
    await h.queue.enqueue(Wake(ALPHA, (replace(event, issue=ISSUE),)))
    await h.start()
    stopping = replace(event, event_id="e2", reason=WakeReason.STOP, issue=ISSUE)
    assert board.notice([stopping]) == [ALPHA]
    await settle()
    assert h.runtime.cancelled == [ALPHA]
    session = tracker.sessions[ISSUE]
    assert [(a.kind, a.body) for a in tracker.activities[session.session_id]] == [
        (ActivityKind.THOUGHT, ACKNOWLEDGEMENT),
        (ActivityKind.RESPONSE, STOPPED_RESPONSE),
    ]
    assert scoped == [f"enter {ALPHA}", f"exit {ALPHA}"]
    assert not h.queue.leases
    await h.shutdown()


async def test_a_running_turn_holds_its_lease_until_it_ends() -> None:
    """The turn's live lease is held while it runs, so events can reach it, then let go."""
    leases = RecordingLeases()
    h = harness(ALPHA, runtime=GatedRuntime(gated=True), turn_leases=leases)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert list(leases.held) == [ALPHA]
    assert leases.held[ALPHA]().agent_id == ALPHA
    h.runtime.open(ALPHA)
    await settle()
    assert leases.held == {}
    assert leases.released == [ALPHA]
    await h.shutdown()


async def test_claims_wakes_that_arrive_while_idle() -> None:
    """An idle supervisor picks up a new wake on its next claim."""
    h = harness(ALPHA)
    await h.start()
    await h.queue.enqueue(wake(ALPHA))
    assert h.runtime.started == []
    await h.time.advance(CONFIG.idle_interval)
    assert h.runtime.started == [ALPHA]
    await h.shutdown()


async def test_limits_concurrent_turns_across_smes() -> None:
    """No more than the configured number of turns run at once."""
    h = harness(ALPHA, BETA, GAMMA, runtime=GatedRuntime(gated=True))
    for agent_id in (ALPHA, BETA, GAMMA):
        await h.queue.enqueue(wake(agent_id))
    await h.start()
    await h.time.advance(CONFIG.idle_interval * 3)
    assert h.runtime.started == [ALPHA, BETA]
    h.runtime.open(ALPHA)
    await settle()
    assert h.runtime.started == [ALPHA, BETA, GAMMA]
    h.runtime.open(BETA)
    h.runtime.open(GAMMA)
    await settle()
    assert not h.queue.leases
    await h.shutdown()


async def test_runs_pollers_on_their_intervals_and_survives_failures() -> None:
    """Each poller runs every interval, and one that raises keeps being polled."""
    steady = CountingPoller(interval=timedelta(seconds=10))
    broken = CountingPoller(interval=timedelta(seconds=30), fail=True)
    h = harness(pollers=(steady, broken), config=replace(CONFIG, idle_interval=steady.interval))
    await h.start()
    await h.time.advance(timedelta(seconds=65))
    assert steady.polls == 7
    assert broken.polls == 3
    await h.shutdown()
    await h.time.advance(timedelta(minutes=5))
    assert steady.polls == 7


async def test_runs_and_completes_wakes_on_the_sqlite_queue(tmp_path: Path) -> None:
    """A wake on the SQLite queue runs as a turn and its lease is completed."""
    clock = ManualClock()
    queue = SqliteLockQueue(tmp_path, clock=clock)
    await queue.enqueue(wake(ALPHA))
    registry = InMemoryRegistryStore()
    registry.smes[ALPHA] = sme(ALPHA)
    runtime = GatedRuntime()
    supervisor = Supervisor(
        queue=queue,
        registry=registry,
        sessions=InMemorySessionStore(clock),
        runtime=runtime,
        project_key=lambda agent_id: f"work-{agent_id}",
        config=CONFIG,
        clock=clock,
        sleep=VirtualTime(clock).sleep,
    )
    task = asyncio.create_task(supervisor.run())
    await asyncio.wait_for(runtime.turn_started.wait(), timeout=5)
    assert runtime.started == [ALPHA]
    supervisor.stop()
    await asyncio.wait_for(task, timeout=5)
    assert await queue.claim("other", CONFIG.lease_ttl) is None
    assert registry.smes[ALPHA].last_wake == EPOCH
    queue.close()


async def test_renews_the_lease_of_a_long_turn() -> None:
    """A turn that outlives the lease TTL keeps its lease."""
    config = replace(CONFIG, idle_interval=CONFIG.renew_interval)
    h = harness(ALPHA, runtime=GatedRuntime(gated=True), config=config)
    h.queue.renew_failures = 1
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    await h.time.advance(CONFIG.lease_ttl * 3)
    lease = h.queue.leases[ALPHA]
    assert lease.expires_at > h.clock.now
    h.runtime.open(ALPHA)
    await settle()
    assert not h.queue.leases
    await h.shutdown()


async def test_abandons_a_turn_whose_lease_is_lost() -> None:
    """A turn whose lease was reclaimed is cancelled and its lease left alone."""
    h = harness(ALPHA, runtime=GatedRuntime(gated=True))
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    del h.queue.leases[ALPHA]
    await h.time.advance(CONFIG.renew_interval)
    assert h.runtime.cancelled == [ALPHA]
    assert not h.queue.pending
    assert h.registry.smes[ALPHA].status is SmeStatus.DORMANT
    await h.shutdown()


async def test_a_fenced_out_turn_is_abandoned_without_running() -> None:
    """A turn whose lease a successor already fenced out never runs and leaves its lease."""
    fenced = InMemorySessionStore()
    fenced.fences[f"work-{ALPHA}"] = 10**6
    h = harness(ALPHA, fenced=fenced)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.runtime.started == []
    assert ALPHA in h.queue.leases
    assert h.registry.smes[ALPHA].status is SmeStatus.DORMANT
    await h.shutdown()


async def test_a_fenced_turn_raises_the_fence_to_its_lease() -> None:
    """A fenced turn raises the SME's fence to its lease token and completes."""
    fenced = InMemorySessionStore()
    h = harness(ALPHA, fenced=fenced)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.runtime.started == [ALPHA]
    assert fenced.fences[f"work-{ALPHA}"] >= 1
    assert not h.queue.leases
    await h.shutdown()


async def test_parks_every_sme_when_the_usage_limit_is_reached() -> None:
    """A rate-limited turn retries at the reset, and no SME is claimed until then."""
    resets_at = EPOCH + timedelta(hours=1)
    limit = RateLimit(RateLimitStatus.REJECTED, window="five_hour", resets_at=resets_at)
    runtime = GatedRuntime(
        outcomes={ALPHA: TurnResult(ALPHA, TurnOutcome.RATE_LIMITED, None, 0, limit)}
    )
    h = harness(ALPHA, BETA, runtime=runtime, config=CONFIG)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    resume = resets_at + CONFIG.rate_limit_jitter
    assert h.supervisor.paused_until == resume
    assert h.queue.pending[ALPHA].not_before == resume
    await h.queue.enqueue(wake(BETA))
    await h.time.advance(timedelta(minutes=59))
    assert h.runtime.started == [ALPHA]
    await h.time.advance(timedelta(minutes=2))
    assert h.supervisor.paused_until is None
    assert sorted(h.runtime.started) == [ALPHA, ALPHA, BETA]
    await h.shutdown()


async def test_a_rate_limit_without_a_reset_time_backs_off_by_default() -> None:
    """A rate-limited turn with no reset time parks for the default backoff."""
    runtime = GatedRuntime(outcomes={ALPHA: TurnResult(ALPHA, TurnOutcome.RATE_LIMITED, None, 0)})
    h = harness(ALPHA, runtime=runtime)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.supervisor.paused_until == EPOCH + timedelta(minutes=5) + CONFIG.rate_limit_jitter
    await h.shutdown()


async def test_a_usage_warning_completes_the_turn_and_pauses_new_claims() -> None:
    """A turn that saw the limit warn near the limit completes; new turns wait for reset."""
    resets_at = EPOCH + timedelta(hours=2)
    limit = RateLimit(RateLimitStatus.ALLOWED_WARNING, "seven_day", resets_at, 0.95)
    runtime = GatedRuntime(
        outcomes={ALPHA: TurnResult(ALPHA, TurnOutcome.COMPLETED, None, 0, limit)}
    )
    h = harness(ALPHA, runtime=runtime)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert not h.queue.leases
    assert not h.queue.pending
    assert h.supervisor.paused_until == resets_at + CONFIG.rate_limit_jitter
    await h.shutdown()


async def test_a_usage_warning_at_low_utilization_keeps_claiming() -> None:
    """A warning far below the limit completes the turn without pausing new claims."""
    limit = RateLimit(RateLimitStatus.ALLOWED_WARNING, "seven_day", EPOCH + timedelta(days=6), 0.38)
    runtime = GatedRuntime(
        outcomes={ALPHA: TurnResult(ALPHA, TurnOutcome.COMPLETED, None, 0, limit)}
    )
    h = harness(ALPHA, runtime=runtime)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert not h.queue.leases
    assert h.supervisor.paused_until is None
    await h.shutdown()


async def test_a_past_reset_time_backs_off_by_default() -> None:
    """A warning whose reset time already passed pauses for the default backoff."""
    limit = RateLimit(
        RateLimitStatus.ALLOWED_WARNING, resets_at=EPOCH - timedelta(hours=1), utilization=0.95
    )
    runtime = GatedRuntime(
        outcomes={ALPHA: TurnResult(ALPHA, TurnOutcome.COMPLETED, None, 0, limit)}
    )
    h = harness(ALPHA, runtime=runtime)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.supervisor.paused_until == EPOCH + timedelta(minutes=5) + CONFIG.rate_limit_jitter
    await h.shutdown()


async def test_an_auth_failure_releases_the_wake_and_pauses_claims() -> None:
    """A turn that failed to authenticate retries after the auth backoff."""
    runtime = GatedRuntime(outcomes={ALPHA: TurnResult(ALPHA, TurnOutcome.AUTH_FAILED, None, 0)})
    h = harness(ALPHA, runtime=runtime)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    resume = EPOCH + CONFIG.auth_retry
    assert h.queue.pending[ALPHA].not_before == resume
    assert h.supervisor.paused_until == resume
    await h.shutdown()


async def test_a_later_pause_is_not_shortened_by_an_earlier_one() -> None:
    """Claims stay paused until the latest of two pauses."""
    limit = RateLimit(RateLimitStatus.REJECTED, resets_at=EPOCH + timedelta(hours=3))
    runtime = GatedRuntime(
        gated=True,
        outcomes={
            ALPHA: TurnResult(ALPHA, TurnOutcome.RATE_LIMITED, None, 0, limit),
            BETA: TurnResult(BETA, TurnOutcome.AUTH_FAILED, None, 0),
        },
    )
    h = harness(ALPHA, BETA, runtime=runtime)
    await h.queue.enqueue(wake(ALPHA))
    await h.queue.enqueue(wake(BETA))
    await h.start()
    h.runtime.open(ALPHA)
    await settle()
    h.runtime.open(BETA)
    await settle()
    assert h.supervisor.paused_until == EPOCH + timedelta(hours=3) + CONFIG.rate_limit_jitter
    await h.shutdown()


async def test_a_failed_turn_retries_after_the_failure_backoff() -> None:
    """A failed turn's wake waits out the failure backoff, then runs again."""
    runtime = GatedRuntime(
        outcomes={ALPHA: TurnResult(ALPHA, TurnOutcome.FAILED, None, 0, notes=("sdk error",))}
    )
    config = replace(CONFIG, idle_interval=CONFIG.failure_retry)
    h = harness(ALPHA, runtime=runtime, config=config)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.queue.deferred[ALPHA].not_before == EPOCH + CONFIG.failure_retry
    assert ALPHA not in h.queue.pending
    assert h.supervisor.paused_until is None
    await h.time.advance(CONFIG.failure_retry)
    assert h.runtime.started == [ALPHA, ALPHA]
    await h.shutdown()


async def test_a_runtime_crash_releases_the_wake_and_keeps_running() -> None:
    """A turn that raises is released for retry, and other SMEs still run."""
    runtime = GatedRuntime(raises={ALPHA})
    h = harness(ALPHA, BETA, runtime=runtime)
    await h.queue.enqueue(wake(ALPHA))
    await h.queue.enqueue(wake(BETA))
    await h.start()
    assert h.queue.deferred[ALPHA].not_before == EPOCH + CONFIG.failure_retry
    assert BETA in h.runtime.started
    assert h.registry.smes[ALPHA].status is SmeStatus.DORMANT
    await h.shutdown()


async def test_a_wake_that_always_fails_backs_off_and_is_abandoned_at_the_cap() -> None:
    """Each failure doubles the wait, and the capped attempt's failure drops the wake."""
    config = replace(CONFIG, idle_interval=CONFIG.failure_retry)
    h = harness(ALPHA, runtime=GatedRuntime(failing={ALPHA}), config=config)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    waits = [CONFIG.failure_retry * 2**n for n in range(CONFIG.max_failed_attempts - 1)]
    for attempt, wait in enumerate(waits, start=1):
        assert len(h.runtime.started) == attempt
        assert h.queue.deferred[ALPHA].not_before == h.clock.now + wait
        await h.time.advance(wait)
    assert len(h.runtime.started) == CONFIG.max_failed_attempts
    assert ALPHA not in h.queue.pending
    assert ALPHA not in h.queue.deferred
    assert not h.queue.leases
    await h.time.advance(config.max_failure_retry)
    assert len(h.runtime.started) == CONFIG.max_failed_attempts
    await h.shutdown()


async def test_the_failure_backoff_stops_doubling_at_its_ceiling() -> None:
    """The wait between attempts never exceeds max_failure_retry."""
    config = replace(
        CONFIG,
        max_failed_attempts=10,
        max_failure_retry=CONFIG.failure_retry * 3,
        idle_interval=CONFIG.failure_retry,
    )
    h = harness(ALPHA, runtime=GatedRuntime(raises={ALPHA}), config=config)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    for wait in (config.failure_retry, config.failure_retry * 2, config.max_failure_retry):
        assert h.queue.deferred[ALPHA].not_before == h.clock.now + wait
        await h.time.advance(wait)
    assert h.queue.deferred[ALPHA].not_before == h.clock.now + config.max_failure_retry
    await h.shutdown()


async def test_a_completed_turn_resets_the_failure_count() -> None:
    """After a turn completes, the SME's next failure starts the backoff afresh."""
    config = replace(CONFIG, max_failed_attempts=2, idle_interval=CONFIG.failure_retry)
    runtime = GatedRuntime(raises={ALPHA})
    h = harness(ALPHA, runtime=runtime, config=config)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    runtime.raises.clear()
    await h.time.advance(CONFIG.failure_retry)
    assert len(runtime.started) == 2
    assert ALPHA not in h.queue.pending
    assert ALPHA not in h.queue.deferred
    runtime.raises.add(ALPHA)
    await h.queue.enqueue(wake(ALPHA, "e2"))
    await h.time.advance(config.idle_interval)
    assert len(runtime.started) == 3
    assert h.queue.deferred[ALPHA].not_before == h.clock.now + CONFIG.failure_retry
    await h.shutdown()


async def test_a_new_event_after_a_failed_turn_runs_without_waiting_out_the_backoff() -> None:
    """Only the failed wake's events back off, so a new request for the SME runs at once."""
    runtime = GatedRuntime(outcomes={ALPHA: TurnResult(ALPHA, TurnOutcome.FAILED, None, 0)})
    h = harness(ALPHA, runtime=runtime)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.runtime.started == [ALPHA]
    await h.queue.enqueue(wake(ALPHA, "ask"))
    await h.time.advance(CONFIG.idle_interval)
    assert h.runtime.started == [ALPHA, ALPHA]
    deferred = h.queue.deferred[ALPHA]
    assert [event.event_id for event in deferred.wake.events] == ["e1"]
    assert deferred.not_before == EPOCH + CONFIG.failure_retry
    assert ALPHA not in h.queue.pending
    await h.shutdown()


async def test_a_retried_event_that_fails_again_keeps_doubling_beside_new_events() -> None:
    """A failed event's count survives a retry merged with a new event, and both back off."""
    config = replace(CONFIG, idle_interval=CONFIG.failure_retry)
    h = harness(ALPHA, runtime=GatedRuntime(failing={ALPHA}), config=config)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.queue.deferred[ALPHA].not_before == EPOCH + CONFIG.failure_retry
    await h.time.advance(CONFIG.failure_retry - timedelta(seconds=1))
    await h.queue.enqueue(wake(ALPHA, "e2"))
    await h.time.advance(timedelta(seconds=1))
    assert len(h.runtime.started) == 2
    deferred = h.queue.deferred[ALPHA]
    assert sorted(event.event_id for event in deferred.wake.events) == ["e1", "e2"]
    assert deferred.not_before == h.clock.now + CONFIG.failure_retry * 2
    await h.shutdown()


@pytest.mark.parametrize("ending", ["failed", "raised"])
async def test_a_turn_cut_short_by_shutdown_is_released_without_backoff(ending: str) -> None:
    """A turn that fails or raises once the supervisor is stopping retries at once."""
    runtime = GatedRuntime(gated=True)
    (runtime.failing if ending == "failed" else runtime.raises).add(ALPHA)
    h = harness(ALPHA, runtime=runtime)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.task is not None
    h.supervisor.stop()
    runtime.open(ALPHA)
    await settle()
    await h.time.advance(CONFIG.shutdown_grace)
    await h.task
    assert not h.queue.leases
    assert ALPHA not in h.queue.deferred
    assert h.queue.pending[ALPHA].not_before == EPOCH


async def test_a_turn_that_leaves_open_work_gets_a_default_rewake() -> None:
    """A completed turn with open work queues a default re-wake an hour out."""
    checked: list[AgentId] = []

    async def open_work(agent_id: AgentId) -> bool:
        """Report open work for every SME."""
        checked.append(agent_id)
        return True

    h = harness(ALPHA, open_work=open_work)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert checked == [ALPHA]
    pending = h.queue.pending[ALPHA]
    assert pending.not_before == EPOCH + DEFAULT_REWAKE_DELAY
    assert pending.wake.sources == frozenset({DEFAULT_REWAKE_SOURCE})
    await h.shutdown()


@pytest.mark.parametrize("subtype", ["error_max_budget_usd", "error_max_turns"])
async def test_a_capped_turn_is_recorded_completed_and_not_retried(
    subtype: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A turn stopped at its limits is audited, recorded, and completed rather than retried."""
    capped: list[AgentId] = []

    async def record(agent_id: AgentId) -> None:
        """Record the capped SME."""
        capped.append(agent_id)

    async def open_work(agent_id: AgentId) -> bool:
        """Report open work for every SME."""
        del agent_id
        return True

    notes = (f"result: {subtype}", "sdk error: ResultError")
    runtime = GatedRuntime(
        outcomes={ALPHA: TurnResult(ALPHA, TurnOutcome.FAILED, None, 0, notes=notes)}
    )
    config = replace(CONFIG, idle_interval=CONFIG.failure_retry)
    h = harness(ALPHA, runtime=runtime, open_work=open_work, on_capped=record, config=config)
    await h.queue.enqueue(wake(ALPHA))
    with caplog.at_level(logging.WARNING):
        await h.start()
    assert capped == [ALPHA]
    assert ALPHA not in h.queue.leases
    pending = h.queue.pending[ALPHA]
    assert pending.not_before == EPOCH + DEFAULT_REWAKE_DELAY
    assert pending.wake.sources == frozenset({DEFAULT_REWAKE_SOURCE})
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        "turn capped"
    ]
    await h.time.advance(CONFIG.failure_retry)
    assert h.runtime.started == [ALPHA]
    await h.shutdown()


async def test_a_failing_capped_hook_is_logged_not_raised() -> None:
    """A capped turn whose record fails still completes its lease."""

    async def broken(agent_id: AgentId) -> None:
        """Fail to record."""
        raise RuntimeError(agent_id)

    notes = ("result: error_max_turns",)
    runtime = GatedRuntime(
        outcomes={ALPHA: TurnResult(ALPHA, TurnOutcome.FAILED, None, 0, notes=notes)}
    )
    h = harness(ALPHA, runtime=runtime, on_capped=broken)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert ALPHA not in h.queue.leases
    assert ALPHA not in h.queue.pending
    await h.shutdown()


async def test_a_turn_without_open_work_gets_no_default_rewake() -> None:
    """A completed turn with no open work, or no open-work check, queues nothing."""

    async def no_open_work(agent_id: AgentId) -> bool:
        """Report no open work."""
        del agent_id
        return False

    for open_work in (no_open_work, None):
        h = harness(ALPHA, open_work=open_work)
        await h.queue.enqueue(wake(ALPHA))
        await h.start()
        assert ALPHA not in h.queue.pending
        await h.shutdown()


async def test_a_failing_open_work_check_is_logged_not_raised() -> None:
    """An open-work check that raises leaves the supervisor running."""

    async def broken(agent_id: AgentId) -> bool:
        """Fail the check.

        Raises:
            RuntimeError: Always.
        """
        msg = f"tracker down for {agent_id}"
        raise RuntimeError(msg)

    h = harness(ALPHA, BETA, open_work=broken)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    await h.queue.enqueue(wake(BETA))
    await h.time.advance(CONFIG.idle_interval)
    assert h.runtime.started == [ALPHA, BETA]
    assert not h.queue.pending
    await h.shutdown()


async def test_a_paused_sme_is_released_without_running() -> None:
    """A paused SME's wake goes back on the queue and no turn runs."""
    h = harness(ALPHA)
    h.registry.smes[ALPHA] = sme(ALPHA, SmeStatus.PAUSED)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.runtime.started == []
    assert h.queue.pending[ALPHA].not_before == EPOCH + CONFIG.unavailable_retry
    await h.shutdown()


async def test_an_engaged_kill_switch_claims_nothing_until_released() -> None:
    """A supervisor that starts with the switch engaged claims nothing, but keeps polling."""
    switch = InMemoryKillSwitch()
    await switch.engage_kill_switch("incident", EPOCH)
    poller = CountingPoller(interval=MINUTE, wake=wake(ALPHA))
    h = harness(ALPHA, pollers=(poller,), config=MINUTE_POLLS, kill_switch=switch)
    poller.queue = h.queue
    await h.start()
    await h.time.advance(timedelta(minutes=5))
    assert h.runtime.started == []
    assert poller.polls > 1
    assert ALPHA in h.queue.pending
    assert h.supervisor.killed == switch.state
    await switch.release_kill_switch()
    await h.time.advance(MINUTE_POLLS.kill_switch_interval)
    assert h.runtime.started == [ALPHA]
    assert h.supervisor.killed is None
    await h.shutdown()


async def test_engaging_the_kill_switch_cancels_running_turns_and_requeues_them(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Running turns are cancelled within the switch's interval and replay on release."""
    switch = InMemoryKillSwitch()
    runtime = GatedRuntime(gated=True)
    h = harness(ALPHA, BETA, runtime=runtime, config=MINUTE_POLLS, kill_switch=switch)
    await h.queue.enqueue(wake(ALPHA))
    await h.queue.enqueue(wake(BETA))
    await h.start()
    assert h.runtime.started == [ALPHA, BETA]
    caplog.set_level(logging.WARNING, logger=supervisor_module.__name__)
    await switch.engage_kill_switch("runaway", h.clock.now)
    await h.time.advance(MINUTE_POLLS.kill_switch_interval)
    assert sorted(h.runtime.cancelled) == [ALPHA, BETA]
    assert not h.queue.leases
    assert h.queue.pending[ALPHA].not_before <= h.clock.now
    assert h.registry.smes[ALPHA].status is SmeStatus.DORMANT
    assert "kill switch engaged" in caplog.text
    await h.time.advance(timedelta(minutes=5))
    assert h.runtime.started == [ALPHA, BETA]
    await switch.release_kill_switch()
    await h.time.advance(MINUTE_POLLS.kill_switch_interval)
    assert h.runtime.started == [ALPHA, BETA, ALPHA, BETA]
    h.runtime.open(ALPHA)
    h.runtime.open(BETA)
    await settle()
    assert not h.queue.leases
    assert not h.queue.pending
    await h.shutdown()


async def test_the_kill_switch_does_not_touch_an_sme_pause() -> None:
    """Releasing the switch leaves an operator-paused SME paused."""
    switch = InMemoryKillSwitch()
    await switch.engage_kill_switch("incident", EPOCH)
    h = harness(ALPHA, kill_switch=switch)
    h.registry.smes[ALPHA] = sme(ALPHA, SmeStatus.PAUSED)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    await switch.release_kill_switch()
    await h.time.advance(CONFIG.kill_switch_interval)
    assert h.runtime.started == []
    assert h.registry.smes[ALPHA].status is SmeStatus.PAUSED
    await h.shutdown()


class BrokenKillSwitch(InMemoryKillSwitch):
    """A kill switch whose reads can be made to fail."""

    def __init__(self) -> None:
        """Start released and readable."""
        super().__init__()
        self.broken = False

    async def kill_switch(self) -> KillSwitchState | None:
        """Read the switch, or fail if broken.

        Returns:
            The state if it is engaged, or None.

        Raises:
            OSError: If broken.
        """
        if self.broken:
            msg = "database is locked"
            raise OSError(msg)
        return await super().kill_switch()


async def test_a_failed_kill_switch_read_keeps_the_last_state() -> None:
    """A read that fails is logged and the switch stays as last read."""
    switch = BrokenKillSwitch()
    await switch.engage_kill_switch("incident", EPOCH)
    h = harness(ALPHA, kill_switch=switch)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    switch.broken = True
    await switch.release_kill_switch()
    await h.time.advance(CONFIG.kill_switch_interval * 3)
    assert h.runtime.started == []
    switch.broken = False
    await h.time.advance(CONFIG.kill_switch_interval)
    assert h.runtime.started == [ALPHA]
    await h.shutdown()


TURN = 100
BUDGETED = replace(CONFIG, turn_reservation_micro_usd=TURN)


class BrokenBudget(InMemoryBudget):
    """A budget whose reservations can be made to fail."""

    def __init__(self, cap_micro_usd: int) -> None:
        """Start working.

        Args:
            cap_micro_usd: The daily cap.
        """
        super().__init__(cap_micro_usd)
        self.broken = False

    async def reserve(
        self, agent_id: AgentId, micro_usd: int, scope_ids: Sequence[str] = ()
    ) -> Reservation | BudgetRefusal:
        """Reserve, or fail if broken.

        Args:
            agent_id: The agent.
            micro_usd: The amount.
            scope_ids: The scopes charged too.

        Returns:
            The reservation, or the refusal naming the cap.

        Raises:
            OSError: If broken.
        """
        if self.broken:
            msg = "database is locked"
            raise OSError(msg)
        return await super().reserve(agent_id, micro_usd, scope_ids)


async def test_an_exhausted_budget_claims_nothing_until_it_frees(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With no room for a turn nothing is claimed, polls go on, and wakes stay queued."""
    budget = InMemoryBudget(TURN)
    held = await budget.reserve(ALPHA, TURN)
    assert isinstance(held, Reservation)
    config = replace(BUDGETED, idle_interval=MINUTE, budget_retry=MINUTE)
    poller = CountingPoller(interval=MINUTE, wake=wake(ALPHA))
    h = harness(ALPHA, pollers=(poller,), config=config, budget=budget)
    poller.queue = h.queue
    caplog.set_level(logging.INFO, logger=supervisor_module.__name__)
    await h.start()
    await h.time.advance(timedelta(minutes=5))
    assert h.runtime.started == []
    assert poller.polls > 1
    assert ALPHA in h.queue.pending
    assert h.supervisor.budget_exhausted
    assert caplog.text.count("daily budget exhausted") == 1
    await budget.settle(held, 0)
    await h.time.advance(config.budget_retry + config.idle_interval)
    assert h.runtime.started == [ALPHA]
    assert "daily budget has room; claims resumed" in caplog.text
    await h.shutdown()


async def test_running_turns_finish_when_the_budget_runs_out() -> None:
    """A turn already running is never cancelled; the next waits for room."""
    runtime = GatedRuntime(gated=True)
    runtime.outcomes[ALPHA] = TurnResult(ALPHA, TurnOutcome.COMPLETED, None, cost_micro_usd=40)
    budget = InMemoryBudget(TURN)
    h = harness(ALPHA, BETA, runtime=runtime, config=BUDGETED, budget=budget)
    await h.queue.enqueue(wake(ALPHA))
    await h.queue.enqueue(wake(BETA))
    await h.start()
    assert h.runtime.started == [ALPHA]
    assert h.supervisor.budget_exhausted
    await h.time.advance(timedelta(minutes=1))
    h.runtime.open(ALPHA)
    await h.time.advance(BUDGETED.idle_interval)
    assert h.runtime.cancelled == []
    assert ALPHA not in h.queue.pending
    assert budget.ledger.committed_micro_usd == 40
    assert h.runtime.started == [ALPHA]
    assert BETA in h.queue.pending
    await h.shutdown()


async def test_a_turn_settles_at_its_reported_cost_and_frees_the_rest() -> None:
    """The unspent part of a reservation lets the next turn start."""
    runtime = GatedRuntime()
    runtime.outcomes[ALPHA] = TurnResult(ALPHA, TurnOutcome.COMPLETED, None, cost_micro_usd=30)
    budget = InMemoryBudget(TURN * 2)
    h = harness(
        ALPHA,
        BETA,
        runtime=runtime,
        config=replace(BUDGETED, max_concurrent_turns=1),
        budget=budget,
    )
    await h.queue.enqueue(wake(ALPHA))
    await h.queue.enqueue(wake(BETA))
    await h.start()
    await h.time.advance(BUDGETED.idle_interval)
    assert h.runtime.started == [ALPHA, BETA]
    assert budget.ledger.committed_micro_usd == 30
    await h.shutdown()


async def test_a_turn_that_raises_keeps_its_whole_reservation() -> None:
    """A turn whose spend is unknown is charged its full reservation."""
    budget = InMemoryBudget(TURN * 5)
    h = harness(ALPHA, runtime=GatedRuntime(raises={ALPHA}), config=BUDGETED, budget=budget)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.runtime.started == [ALPHA]
    assert budget.ledger.committed_micro_usd == TURN
    await h.shutdown()


async def test_a_turn_cancelled_by_the_kill_switch_keeps_its_whole_reservation() -> None:
    """Cancelling a turn mid-flight charges its full reservation."""
    switch = InMemoryKillSwitch()
    budget = InMemoryBudget(TURN * 5)
    h = harness(
        ALPHA, runtime=GatedRuntime(gated=True), config=BUDGETED, kill_switch=switch, budget=budget
    )
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    await switch.engage_kill_switch("runaway", h.clock.now)
    await h.time.advance(BUDGETED.kill_switch_interval)
    assert h.runtime.cancelled == [ALPHA]
    assert budget.ledger.committed_micro_usd == TURN
    await h.shutdown()


async def test_an_unused_reservation_is_returned_when_nothing_is_claimable() -> None:
    """Reserving for an empty queue holds nothing once the claim comes back empty."""
    budget = InMemoryBudget(TURN)
    h = harness(ALPHA, config=BUDGETED, budget=budget)
    await h.start()
    await h.time.advance(BUDGETED.idle_interval * 3)
    assert budget.ledger.committed_micro_usd == 0
    assert not h.supervisor.budget_exhausted
    await h.shutdown()


async def test_a_budget_that_fails_counts_as_exhausted() -> None:
    """A failing reservation claims nothing, and claims resume once it answers again."""
    budget = BrokenBudget(TURN)
    budget.broken = True
    h = harness(ALPHA, config=BUDGETED, budget=budget)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    await h.time.advance(BUDGETED.idle_interval * 3)
    assert h.runtime.started == []
    assert h.supervisor.budget_exhausted
    budget.broken = False
    await h.time.advance(BUDGETED.budget_retry)
    assert h.runtime.started == [ALPHA]
    await h.shutdown()


ADHOC = AgentId("adhoc")


def scoped(agent_id: AgentId, *scope_ids: str) -> Sme:
    """Build an SME attached to manifest scopes.

    Args:
        agent_id: Its agent ID.
        scope_ids: Its manifest scopes.

    Returns:
        The SME.
    """
    return replace(sme(agent_id), scope_ids=scope_ids)


class PauseLog:
    """Records every wake paused at a daily budget."""

    def __init__(self) -> None:
        """Start empty."""
        self.paused: list[tuple[AgentId, BudgetRefusal]] = []

    async def __call__(self, wake: Wake, refusal: BudgetRefusal) -> None:
        """Record a paused wake.

        Args:
            wake: The wake that was paused.
            refusal: The cap that paused it.
        """
        self.paused.append((wake.agent_id, refusal))


async def test_a_scope_at_its_cap_pauses_its_sme_while_others_run() -> None:
    """A scope's SME waits at the scope budget; another scope's SME and the ceiling go on."""
    budget = InMemoryBudget(TURN * 10, {"alpha-scope": TURN, "beta-scope": TURN})
    spent = await budget.reserve(AgentId("earlier"), TURN, ("alpha-scope",))
    assert isinstance(spent, Reservation)
    log = PauseLog()
    h = harness(ALPHA, BETA, config=BUDGETED, budget=budget, on_budget_paused=log)
    h.registry.smes[ALPHA] = scoped(ALPHA, "alpha-scope")
    h.registry.smes[BETA] = scoped(BETA, "beta-scope")
    await h.queue.enqueue(wake(ALPHA))
    await h.queue.enqueue(wake(BETA))
    await h.start()
    await h.time.advance(BUDGETED.idle_interval)
    assert h.runtime.started == [BETA]
    assert ALPHA in h.queue.pending
    assert log.paused == [
        (ALPHA, BudgetRefusal(scope_id="alpha-scope", resets_at=budget.resets_at))
    ]
    assert not h.supervisor.budget_exhausted
    assert (BETA, ("beta-scope",)) in budget.reserved
    await h.shutdown()


async def test_the_global_ceiling_pauses_every_sme_including_the_ad_hoc_one() -> None:
    """At the ceiling neither a scoped SME nor the ad-hoc SME runs, and each is reported."""
    budget = InMemoryBudget(TURN, {"alpha-scope": TURN * 10})
    spent = await budget.reserve(AgentId("earlier"), TURN)
    assert isinstance(spent, Reservation)
    log = PauseLog()
    h = harness(ALPHA, ADHOC, config=BUDGETED, budget=budget, on_budget_paused=log)
    h.registry.smes[ALPHA] = scoped(ALPHA, "alpha-scope")
    await h.queue.enqueue(wake(ALPHA))
    await h.queue.enqueue(wake(ADHOC))
    await h.start()
    assert h.runtime.started == []
    assert h.supervisor.budget_exhausted
    global_cap = BudgetRefusal(scope_id=None, resets_at=budget.resets_at)
    assert sorted(log.paused) == [(ADHOC, global_cap), (ALPHA, global_cap)]
    await h.shutdown()


async def test_the_ad_hoc_sme_charges_only_the_global_ceiling() -> None:
    """An SME with no manifest scope reserves against the ceiling alone and runs."""
    budget = InMemoryBudget(TURN * 10, {"alpha-scope": TURN})
    h = harness(ADHOC, config=BUDGETED, budget=budget)
    await h.queue.enqueue(wake(ADHOC))
    await h.start()
    assert h.runtime.started == [ADHOC]
    assert budget.reserved == [(ADHOC, ())]
    assert budget.scopes["alpha-scope"].committed_micro_usd == 0
    await h.shutdown()


async def test_a_paused_wake_waits_for_the_reset_when_it_comes_before_the_retry() -> None:
    """A refused wake is parked until the reset, and runs once the reset passes."""
    budget = InMemoryBudget(TURN, {"alpha-scope": TURN}, resets_at=EPOCH + 2 * MINUTE)
    spent = await budget.reserve(AgentId("earlier"), TURN, ("alpha-scope",))
    assert isinstance(spent, Reservation)
    config = replace(BUDGETED, idle_interval=MINUTE, budget_retry=timedelta(hours=1))
    h = harness(ALPHA, config=config, budget=budget)
    h.registry.smes[ALPHA] = scoped(ALPHA, "alpha-scope")
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    await budget.settle(spent, 0)
    await h.time.advance(MINUTE)
    assert h.runtime.started == []
    await h.time.advance(2 * MINUTE)
    assert h.runtime.started == [ALPHA]
    await h.shutdown()


async def test_a_failing_pause_report_is_logged_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A pause hook that raises does not stop the supervisor."""

    async def broken(wake: Wake, refusal: BudgetRefusal) -> None:
        """Fail to report.

        Args:
            wake: The paused wake.
            refusal: The cap.

        Raises:
            OSError: Always.
        """
        del wake, refusal
        msg = "tracker down"
        raise OSError(msg)

    budget = InMemoryBudget(TURN, {"alpha-scope": TURN})
    spent = await budget.reserve(AgentId("earlier"), TURN)
    assert isinstance(spent, Reservation)
    h = harness(ALPHA, config=BUDGETED, budget=budget, on_budget_paused=broken)
    caplog.set_level(logging.INFO, logger=supervisor_module.__name__)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert "reporting a budget pause failed" in caplog.text
    await budget.settle(spent, 0)
    await h.time.advance(BUDGETED.budget_retry)
    assert h.runtime.started == [ALPHA]
    await h.shutdown()


async def test_a_lease_lost_at_the_end_of_a_turn_is_logged_not_raised() -> None:
    """Completing or releasing a lost lease does not crash the supervisor."""
    runtime = GatedRuntime(outcomes={BETA: TurnResult(BETA, TurnOutcome.FAILED, None, 0)})
    h = harness(ALPHA, BETA, runtime=runtime)
    h.queue.lose_on_complete = True
    h.queue.lose_on_release = True
    await h.queue.enqueue(wake(ALPHA))
    await h.queue.enqueue(wake(BETA))
    await h.start()
    assert sorted(h.runtime.started) == [ALPHA, BETA]
    assert h.supervisor.paused_until is None
    await h.shutdown()


async def test_a_failing_claim_is_retried() -> None:
    """A queue error on claim waits an idle interval and claims again."""
    h = harness(ALPHA)
    h.queue.claim_failures = 1
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.runtime.started == []
    await h.time.advance(CONFIG.idle_interval)
    assert h.runtime.started == [ALPHA]
    await h.shutdown()


async def test_a_reload_lets_running_turns_finish_and_claims_nothing_new() -> None:
    """A reload never cancels a turn, starts no new one, and ends the run once turns end."""
    poller = CountingPoller(interval=MINUTE)
    h = harness(ALPHA, BETA, runtime=GatedRuntime(gated=True), pollers=(poller,))
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.task is not None
    h.supervisor.request_reload()
    h.supervisor.request_reload()
    await h.queue.enqueue(wake(BETA))
    await h.time.advance(CONFIG.shutdown_grace * 4)
    assert not h.task.done()
    assert h.runtime.cancelled == []
    assert h.supervisor.reload_requested
    h.runtime.open(ALPHA)
    await settle()
    assert h.task.done()
    await h.task
    assert h.runtime.started == [ALPHA]
    assert BETA in h.queue.pending
    assert not h.queue.leases
    assert h.supervisor.reload_requested


async def test_a_reload_while_idle_ends_the_run_at_once() -> None:
    """With no turn running, a reload returns from `run` without waiting."""
    h = harness(ALPHA)
    await h.start()
    assert h.task is not None
    h.supervisor.request_reload()
    await settle()
    assert h.task.done()
    assert h.supervisor.reload_requested


async def test_a_stop_during_a_reload_falls_back_to_the_shutdown_grace() -> None:
    """A stop while a reload waits on a turn cancels it after the grace, and is no reload."""
    h = harness(ALPHA, runtime=GatedRuntime(gated=True))
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.task is not None
    h.supervisor.request_reload()
    await settle()
    h.supervisor.stop()
    await h.time.advance(CONFIG.shutdown_grace)
    await h.task
    assert h.runtime.cancelled == [ALPHA]
    assert not h.supervisor.reload_requested


async def test_a_replaced_budget_applies_to_the_next_reservation() -> None:
    """A new budget refuses the next wake; the running turn settles against the old one."""
    runtime = GatedRuntime(gated=True)
    runtime.outcomes[ALPHA] = TurnResult(ALPHA, TurnOutcome.COMPLETED, None, cost_micro_usd=40)
    old = InMemoryBudget(TURN * 5)
    h = harness(ALPHA, BETA, runtime=runtime, config=BUDGETED, budget=old)
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.runtime.started == [ALPHA]
    new = InMemoryBudget(TURN // 2)
    h.supervisor.replace_budget(new)
    await h.queue.enqueue(wake(BETA))
    await h.time.advance(BUDGETED.idle_interval)
    assert h.runtime.started == [ALPHA]
    assert h.supervisor.budget_exhausted
    h.runtime.open(ALPHA)
    await settle()
    assert old.ledger.committed_micro_usd == 40
    assert new.ledger.committed_micro_usd == 0
    h.supervisor.replace_budget(None)
    assert not h.supervisor.budget_exhausted
    await h.time.advance(BUDGETED.budget_retry)
    assert h.runtime.started == [ALPHA, BETA]
    h.runtime.open(BETA)
    await h.shutdown()


async def test_shutdown_lets_in_flight_turns_finish_within_the_grace() -> None:
    """A turn that finishes during the grace period completes its lease."""
    h = harness(ALPHA, BETA, runtime=GatedRuntime(gated=True))
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.task is not None
    h.supervisor.stop()
    await h.queue.enqueue(wake(BETA))
    await settle()
    assert not h.task.done()
    h.runtime.open(ALPHA)
    await settle()
    assert h.task.done()
    await h.task
    assert not h.queue.leases
    assert h.runtime.started == [ALPHA]
    assert h.runtime.cancelled == []


async def test_shutdown_cancels_turns_after_the_grace_and_releases_their_leases() -> None:
    """A turn still running after the grace is cancelled and its wake requeued."""
    h = harness(ALPHA, runtime=GatedRuntime(gated=True))
    await h.queue.enqueue(wake(ALPHA))
    await h.start()
    assert h.task is not None
    h.supervisor.stop()
    h.supervisor.stop()
    await h.time.advance(CONFIG.shutdown_grace)
    await h.task
    assert h.runtime.cancelled == [ALPHA]
    assert not h.queue.leases
    assert h.queue.pending[ALPHA].not_before == h.clock.now
    assert h.registry.smes[ALPHA].status is SmeStatus.DORMANT


async def test_stops_at_once_when_idle() -> None:
    """With nothing in flight, stopping returns without waiting for the grace."""
    h = harness()
    await h.start()
    assert h.task is not None
    h.supervisor.stop()
    await settle()
    assert h.task.done()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
async def test_serve_shuts_down_on_a_signal(signum: signal.Signals) -> None:
    """SIGINT and SIGTERM stop a serving supervisor, and its handlers are removed."""
    h = harness()
    task = asyncio.create_task(h.supervisor.serve())
    await settle()
    os.kill(os.getpid(), signum)
    await asyncio.wait_for(task, timeout=5)
    loop = asyncio.get_running_loop()
    assert not loop.remove_signal_handler(signum)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
async def test_a_signal_between_supervisors_stops_the_next_one(signum: signal.Signals) -> None:
    """A signal with no supervisor running is held, and stops the next supervisor served."""
    h = harness()
    signals = ShutdownSignals()
    signals.install()
    try:
        os.kill(os.getpid(), signum)
        await settle()
        assert signals.received
        await asyncio.wait_for(signals.serve(h.supervisor), timeout=5)
    finally:
        signals.remove()
    assert not h.supervisor.reload_requested
    loop = asyncio.get_running_loop()
    assert not loop.remove_signal_handler(signum)


async def test_refuses_a_bedrock_runtime() -> None:
    """Local mode never runs on Bedrock, and claims nothing when asked to."""
    h = harness(ALPHA, runtime=GatedRuntime(auth_mode=AuthMode.BEDROCK))
    await h.queue.enqueue(wake(ALPHA))
    with pytest.raises(CloudRuntimeError):
        await h.supervisor.run()
    assert ALPHA in h.queue.pending
    assert h.runtime.started == []


def test_has_no_cloud_dependency() -> None:
    """The supervisor imports nothing from cloud mode or an AWS SDK."""
    tree = ast.parse(inspect.getsource(supervisor_module))
    imported = {
        name
        for node in ast.walk(tree)
        for name in (
            [alias.name for alias in node.names]
            if isinstance(node, ast.Import)
            else [node.module or ""]
            if isinstance(node, ast.ImportFrom)
            else []
        )
    }
    banned = ("omnissiah.cloud", "boto3", "botocore", "aioboto3", "omnissiah.adapters")
    assert not [name for name in imported if name.startswith(banned)]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"max_concurrent_turns": 0}, "max_concurrent_turns"),
        ({"idle_interval": timedelta(0)}, "idle_interval must be positive"),
        ({"rate_limit_jitter": timedelta(seconds=-1)}, "rate_limit_jitter"),
        ({"renew_interval": timedelta(minutes=10)}, "renew_interval must be shorter"),
        ({"max_failed_attempts": 0}, "max_failed_attempts"),
        ({"max_failure_retry": timedelta(minutes=1)}, "max_failure_retry"),
        ({"kill_switch_interval": timedelta(0)}, "kill_switch_interval must be positive"),
        ({"turn_reservation_micro_usd": -1}, "turn_reservation_micro_usd"),
    ],
)
def test_rejects_an_invalid_config(changes: dict[str, object], message: str) -> None:
    """Invalid limits and durations are refused."""
    with pytest.raises(ValueError, match=message):
        SupervisorConfig(**changes)  # pyright: ignore[reportArgumentType]


def test_default_holder_names_the_host_and_process() -> None:
    """The default holder ends with this process's ID."""
    assert default_holder().endswith(f":{os.getpid()}")
    assert SupervisorConfig().holder == default_holder()


async def test_system_time_helpers() -> None:
    """The system clock is timezone-aware and a negative sleep returns at once."""
    assert system_clock().tzinfo is not None
    await system_sleep(timedelta(seconds=-1))
