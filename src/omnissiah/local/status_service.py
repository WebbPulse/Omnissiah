"""A read-only view of a local install's running agents and today's spend, for the local UI.

`StatusService` answers what `omnissiah status` shows, every SME with its queue, lease and
caps, plus each SME's settled spend today from the budget store. It reads the same
`registry.sqlite3`, `lock_queue.sqlite3`, `traffic.sqlite3` and `budget.sqlite3` the
runtime writes, but opens each one read-only (`mode=ro`) and runs only plain `SELECT`s, so
polling it never takes a write lock and never blocks a running `omnissiah up`. A store that
does not exist yet reads as empty.

Spend is what the runtime recorded when it settled each turn's reservation from the SDK's
reported cost; nothing here calls a model.
"""

import asyncio
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import cast

from omnissiah.core.budget import budget_day, next_budget_reset
from omnissiah.core.manifest import Autonomy, TrackerScopeKind
from omnissiah.core.models import AgentId
from omnissiah.core.registry import KillSwitchState, PauseOrigin, Sme, SmeStatus
from omnissiah.core.traffic import TrafficState
from omnissiah.local import budget_store, lock_queue, registry_store, traffic_store
from omnissiah.local.config_service import GlobalCap, LocalConfigService, View
from omnissiah.local.control import status_rows
from omnissiah.local.lock_queue import QueueEntry
from omnissiah.local.registry_store import decode_sme
from omnissiah.local.sqlite_open import BUSY_TIMEOUT

MICRO_USD_PER_USD = 1_000_000
UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
SPEND_BY_AGENT = """
SELECT agent_id, COALESCE(SUM(spent), 0),
    COALESCE(SUM(CASE WHEN spent IS NULL THEN reserved END), 0)
FROM reservations WHERE day = ? GROUP BY agent_id ORDER BY agent_id
"""


class KillSwitchView(View):
    """The global kill switch while it is engaged.

    Attributes:
        engaged_at: When it was engaged.
        reason: Why, as the operator gave it.
    """

    engaged_at: datetime
    reason: str


class AgentView(View):
    """One SME as the Agents screen shows it: the `omnissiah status` row plus today's spend.

    Attributes:
        agent_id: The SME.
        name: The tracker project or initiative it owns, or the ad-hoc SME's name.
        kind: Whether it stands for a project, an initiative or the ad-hoc SME.
        scope_ids: The manifest scopes attached to it; empty for an unlisted SME.
        status: Dormant, running, paused or retired.
        paused_by: Why it is paused, or None unless it is.
        autonomy: The autonomy its turns run at, override included.
        overridden: Whether an operator overrode its autonomy.
        last_wake: When it last woke, or None if never.
        pending_events: Events waiting for its next wake.
        not_before: When its next wake may run, or None if nothing is pending.
        lease_holder: Who is running it now, or None.
        lease_expires_at: When the current lease lapses unless renewed, or None.
        last_capped: When a turn of its last stopped at a per-turn limit, or None.
        spent_today_usd: Its settled spend in today's budget day, in US dollars.
    """

    agent_id: str
    name: str
    kind: TrackerScopeKind
    scope_ids: tuple[str, ...]
    status: SmeStatus
    paused_by: PauseOrigin | None
    autonomy: Autonomy
    overridden: bool
    last_wake: datetime | None
    pending_events: int
    not_before: datetime | None
    lease_holder: str | None
    lease_expires_at: datetime | None
    last_capped: datetime | None
    spent_today_usd: float


class AgentList(View):
    """Every SME and the kill switch, as of one moment.

    Attributes:
        as_of: When the stores were read, for relative times.
        kill_switch: The kill switch's state if it is engaged, or None.
        agents: One entry per SME, retired ones included, sorted by agent ID.
    """

    as_of: datetime
    kill_switch: KillSwitchView | None
    agents: tuple[AgentView, ...]


class AgentSpend(View):
    """One SME's spend in today's budget day.

    Attributes:
        agent_id: The SME.
        spent_usd: Its settled spend, in US dollars.
        reserved_usd: What its turns still running hold against the cap, in US dollars.
    """

    agent_id: str
    spent_usd: float
    reserved_usd: float


class SpendSummary(View):
    """Today's spend across every SME against the global daily cap.

    Attributes:
        day: The budget day, a UTC calendar date.
        resets_at: When the next budget day starts.
        spent_usd: Settled spend today, in US dollars.
        reserved_usd: What turns still running hold against the cap, in US dollars.
        cap: The global daily cap in force and where it comes from.
        remaining_usd: The cap less settled and held spend, never below zero, or None
            when there is no cap.
        agents: Each SME with any spend or hold today, sorted by agent ID.
    """

    day: date
    resets_at: datetime
    spent_usd: float
    reserved_usd: float
    cap: GlobalCap
    remaining_usd: float | None
    agents: tuple[AgentSpend, ...]


@dataclass(frozen=True, slots=True)
class _Spend:
    """One SME's amounts today, in millionths of a US dollar.

    Attributes:
        spent: Settled spend.
        reserved: Open reservations.
    """

    spent: int
    reserved: int


def _usd(micro_usd: int) -> float:
    """Convert millionths of a US dollar to US dollars.

    Args:
        micro_usd: The amount in millionths.

    Returns:
        The amount in dollars.
    """
    return micro_usd / MICRO_USD_PER_USD


def _from_micros(micros: int) -> datetime:
    """Turn microseconds since the Unix epoch into an aware datetime.

    Args:
        micros: The stored instant.

    Returns:
        The instant in UTC.
    """
    return UNIX_EPOCH + timedelta(microseconds=micros)


def _micros(moment: datetime) -> int:
    """Turn an aware datetime into whole microseconds since the Unix epoch.

    Args:
        moment: The instant.

    Returns:
        The microseconds.
    """
    return (moment - UNIX_EPOCH) // timedelta(microseconds=1)


def open_read_only(path: Path) -> sqlite3.Connection | None:
    """Open a store's SQLite database read-only, so reading it never takes a write lock.

    Args:
        path: The database file.

    Returns:
        The connection, or None if the database does not exist yet.
    """
    if not path.exists():
        return None
    return sqlite3.connect(
        f"{path.absolute().as_uri()}?mode=ro",
        uri=True,
        timeout=BUSY_TIMEOUT.total_seconds(),
        isolation_level=None,
        check_same_thread=False,
    )


def _select(
    path: Path, query: str, parameters: tuple[object, ...] = ()
) -> list[tuple[object, ...]]:
    """Run one read-only query against a store's database.

    Args:
        path: The database file.
        query: The `SELECT` to run.
        parameters: Its bound parameters.

    Returns:
        The rows, or none if the database does not exist yet.
    """
    connection = open_read_only(path)
    if connection is None:
        return []
    try:
        return [tuple(row) for row in connection.execute(query, parameters).fetchall()]
    finally:
        connection.close()


class ReadOnlyRegistry:
    """The SME registry and kill switch, read without a write lock."""

    def __init__(self, data_dir: Path) -> None:
        """Bind the reader to a data directory.

        Args:
            data_dir: The local-mode data directory.
        """
        self.path = data_dir / registry_store.DATABASE_NAME

    async def list_smes(self) -> list[Sme]:
        """List every SME, retired ones included.

        Returns:
            The SMEs, sorted by agent ID.
        """
        rows = await asyncio.to_thread(
            _select, self.path, "SELECT body FROM smes ORDER BY agent_id"
        )
        return [decode_sme(cast("str", row[0])) for row in rows]

    async def kill_switch(self) -> KillSwitchState | None:
        """Read the global kill switch.

        Returns:
            Its state if it is engaged, or None.
        """
        rows = await asyncio.to_thread(
            _select, self.path, "SELECT engaged_at, reason FROM kill_switch"
        )
        if not rows:
            return None
        engaged_at, reason = rows[0]
        return KillSwitchState(
            engaged_at=datetime.fromisoformat(cast("str", engaged_at)), reason=cast("str", reason)
        )


class ReadOnlyQueue:
    """The lock queue's per-agent snapshot, read without a write lock."""

    def __init__(self, data_dir: Path, clock: Callable[[], datetime]) -> None:
        """Bind the reader to a data directory.

        Args:
            data_dir: The local-mode data directory.
            clock: Returns the current time, which decides whether a lease is live.
        """
        self.path = data_dir / lock_queue.DATABASE_NAME
        self._clock = clock

    async def snapshot(self) -> list[QueueEntry]:
        """Read every agent's pending wake and live lease.

        A lease past its expiry is reported as not held, as the next claim would find it.

        Returns:
            One entry per agent the queue has seen, sorted by agent ID.
        """
        now = _micros(self._clock())
        rows = await asyncio.to_thread(_select, self.path, lock_queue.SNAPSHOT)
        entries: list[QueueEntry] = []
        for row in rows:
            agent_id, not_before, holder, expires_at, pending, leased = cast(
                "tuple[str, int, str | None, int | None, int, int]", row
            )
            live = expires_at is not None and expires_at > now
            entries.append(
                QueueEntry(
                    agent_id=AgentId(agent_id),
                    pending_events=pending,
                    leased_events=leased if live else 0,
                    not_before=_from_micros(not_before) if pending else None,
                    holder=holder if live else None,
                    expires_at=_from_micros(expires_at) if live and expires_at else None,
                )
            )
        return entries


class ReadOnlyTraffic:
    """Each agent's traffic state, read without a write lock."""

    def __init__(self, data_dir: Path) -> None:
        """Bind the reader to a data directory.

        Args:
            data_dir: The local-mode data directory.
        """
        self.path = data_dir / traffic_store.DATABASE_NAME

    async def load(self, agent_id: AgentId) -> TrafficState:
        """Read an agent's state.

        Args:
            agent_id: The agent.

        Returns:
            The stored state, or a fresh `TrafficState` if none was saved.
        """
        rows = await asyncio.to_thread(
            _select,
            self.path,
            "SELECT burst_started_at, recent_wakes, last_capped_at FROM traffic WHERE agent_id = ?",
            (agent_id,),
        )
        if not rows:
            return TrafficState()
        burst, wakes, capped = cast("tuple[int | None, str, int | None]", rows[0])
        return TrafficState(
            burst_started_at=None if burst is None else _from_micros(burst),
            recent_wakes=tuple(_from_micros(int(t)) for t in cast("list[int]", json.loads(wakes))),
            last_capped_at=None if capped is None else _from_micros(capped),
        )


def _read_spend(path: Path, day: date) -> dict[str, _Spend]:
    """Read each SME's settled and held amounts for one budget day.

    Args:
        path: The budget database.
        day: The budget day.

    Returns:
        The amounts by agent ID, for each SME with a reservation that day.
    """
    return {
        cast("str", agent_id): _Spend(spent=cast("int", spent), reserved=cast("int", reserved))
        for agent_id, spent, reserved in _select(path, SPEND_BY_AGENT, (day.isoformat(),))
    }


@dataclass(frozen=True, slots=True)
class _Listed:
    """SMEs already read, handed to `status_rows` so the registry is read once.

    Attributes:
        smes: The SMEs, sorted by agent ID.
    """

    smes: list[Sme]

    async def list_smes(self) -> list[Sme]:
        """List the SMEs already read.

        Returns:
            The SMEs, sorted by agent ID.
        """
        return self.smes


def _now() -> datetime:
    """Read the current time.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


class StatusService:
    """Reads every SME's status and today's spend, without writing to any store."""

    def __init__(self, config: LocalConfigService, *, clock: Callable[[], datetime] = _now) -> None:
        """Bind the service to the config service whose data directory it reads.

        Args:
            config: The config service, which loads the config afresh on every call.
            clock: Returns the current time, which decides leases and the budget day.
        """
        self._config = config
        self._clock = clock

    async def _spend_today(self, data_dir: Path, now: datetime) -> dict[str, _Spend]:
        """Read today's amounts per SME.

        Args:
            data_dir: The local-mode data directory.
            now: The current time, which decides the budget day.

        Returns:
            The amounts by agent ID.
        """
        path = data_dir / budget_store.DATABASE_NAME
        return await asyncio.to_thread(_read_spend, path, budget_day(now))

    async def agents(self) -> AgentList:
        """Describe every SME as `omnissiah status` does, with today's spend.

        Returns:
            Every SME and the kill switch.

        Raises:
            ConfigError: If the config is invalid.
            ManifestError: If the manifest is invalid.
            ValueError: If the overrides file is malformed.
        """
        config = self._config.load()
        manifest = self._config.manifest(config)
        levels = await self._config.autonomy_overrides()
        now = self._clock()
        registry = ReadOnlyRegistry(config.data_dir)
        listed = await registry.list_smes()
        smes = {sme.agent_id: sme for sme in listed}
        rows = await status_rows(
            _Listed(listed),
            ReadOnlyQueue(config.data_dir, lambda: now),
            manifest,
            levels,
            traffic=ReadOnlyTraffic(config.data_dir),
        )
        killed = await registry.kill_switch()
        spend = await self._spend_today(config.data_dir, now)
        agents: list[AgentView] = []
        for row in rows:
            sme = smes[row.agent_id]
            spent = spend.get(row.agent_id)
            agents.append(
                AgentView(
                    agent_id=row.agent_id,
                    name=row.name,
                    kind=sme.tracker.kind,
                    scope_ids=sme.scope_ids,
                    status=row.status,
                    paused_by=row.paused_by,
                    autonomy=row.autonomy,
                    overridden=row.overridden,
                    last_wake=row.last_wake,
                    pending_events=row.pending_events,
                    not_before=row.not_before,
                    lease_holder=row.lease_holder,
                    lease_expires_at=row.lease_expires_at,
                    last_capped=row.last_capped,
                    spent_today_usd=0.0 if spent is None else _usd(spent.spent),
                )
            )
        return AgentList(
            as_of=now,
            kill_switch=None
            if killed is None
            else KillSwitchView(engaged_at=killed.engaged_at, reason=killed.reason),
            agents=tuple(agents),
        )

    async def spend(self) -> SpendSummary:
        """Sum today's spend across every SME against the global daily cap.

        Returns:
            Today's spend, per SME and in total, with the cap.

        Raises:
            ConfigError: If the config is invalid.
        """
        config = self._config.load()
        cap = self._config.global_cap()
        now = self._clock()
        day = budget_day(now)
        spend = await self._spend_today(config.data_dir, now)
        spent = sum(amounts.spent for amounts in spend.values())
        reserved = sum(amounts.reserved for amounts in spend.values())
        remaining = (
            None
            if cap.daily_budget_usd is None
            else max(cap.daily_budget_usd - _usd(spent + reserved), 0.0)
        )
        return SpendSummary(
            day=day,
            resets_at=next_budget_reset(now),
            spent_usd=_usd(spent),
            reserved_usd=_usd(reserved),
            cap=cap,
            remaining_usd=remaining,
            agents=tuple(
                AgentSpend(
                    agent_id=agent_id,
                    spent_usd=_usd(amounts.spent),
                    reserved_usd=_usd(amounts.reserved),
                )
                for agent_id, amounts in sorted(spend.items())
            ),
        )
