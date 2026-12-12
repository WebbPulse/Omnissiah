"""The operator's controls over a local install, behind `omnissiah status`, `wake` and the rest.

Each control works on the data directory's SQLite stores, so it works whether or not
`omnissiah up` is running, and a running supervisor sees the change on its next claim or
turn. None of them reads a credential.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol, cast

from claude_agent_sdk import project_key_for_directory

from omnissiah.core.events import event_key
from omnissiah.core.models import Event, SessionRef, Wake, WakeReason
from omnissiah.core.registry import PauseOrigin, SmeStatus, effective_autonomy
from omnissiah.core.sessions import latest_session
from omnissiah.local.subagent_store import SwarmCounts

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from omnissiah.core.interfaces import AutonomyOverrides, RegistryStore
    from omnissiah.core.manifest import Autonomy, Manifest
    from omnissiah.core.models import AgentId
    from omnissiah.core.registry import KillSwitchState, Sme
    from omnissiah.core.traffic import TrafficState
    from omnissiah.local.holds import HeldWake, Hold
    from omnissiah.local.lock_queue import QueueEntry, SqliteLockQueue
    from omnissiah.local.registry_store import SqliteRegistryStore
    from omnissiah.local.session_store import LocalSessionStore
    from omnissiah.local.subagent_store import StoredSubagent
    from omnissiah.runtime.agent_sdk import WorkdirResolver

MANUAL_SOURCE = "omnissiah:cli"
ALL = "all"
UNITS = ((86400, "d"), (3600, "h"), (60, "m"), (1, "s"))


class UnknownSmeError(LookupError):
    """The registry has no SME with the given agent ID."""

    def __init__(self, agent_id: str) -> None:
        """Name the missing SME.

        Args:
            agent_id: The agent ID that was asked for.
        """
        super().__init__(f"no SME {agent_id!r}: run `omnissiah status` to list them")
        self.agent_id = agent_id


class SmeLister(Protocol):
    """Lists the registry's SMEs, as `status_rows` reads them."""

    async def list_smes(self) -> list[Sme]:
        """List every SME, retired ones included.

        Returns:
            The SMEs, sorted by agent ID.
        """
        ...


class QueueSnapshotter(Protocol):
    """Reads every agent's place in the lock queue, as `status_rows` reads it."""

    async def snapshot(self) -> list[QueueEntry]:
        """Read every agent's pending wake and live lease.

        Returns:
            One entry per agent the queue has seen, sorted by agent ID.
        """
        ...


class HoldReader(Protocol):
    """Reads why each held wake is held, as `status_rows` reads it."""

    async def held(self) -> list[HeldWake]:
        """Read every pending wake that may not be claimed yet, and why.

        Returns:
            One entry per held agent, sorted by agent ID.
        """
        ...


class TrafficReader(Protocol):
    """Reads an agent's traffic state, as `status_rows` reads it."""

    async def load(self, agent_id: AgentId) -> TrafficState:
        """Read an agent's state.

        Args:
            agent_id: The agent.

        Returns:
            The stored state, or a fresh one if none was saved.
        """
        ...


@dataclass(frozen=True, slots=True)
class SmeRow:
    """One SME as `omnissiah status` shows it.

    Attributes:
        agent_id: The SME.
        name: The tracker project or initiative it owns.
        status: Dormant, running, paused or retired.
        paused_by: Why it is paused, or None unless it is.
        autonomy: The autonomy its turns run at, override included.
        overridden: Whether an operator overrode its autonomy.
        last_wake: When it last woke, or None if never.
        pending_events: Events waiting for its next wake.
        not_before: When its next wake may run, or None if nothing is pending.
        lease_holder: Who is running it now, or None.
        lease_expires_at: When the current lease lapses unless renewed, or None.
        last_capped: When a turn of its last stopped at its per-turn spend or turn
            limit, or None if never.
        hold: Why its pending wake may not run before `not_before`, or None if it is not
            held.
    """

    agent_id: AgentId
    name: str
    status: SmeStatus
    paused_by: PauseOrigin | None
    autonomy: Autonomy
    overridden: bool
    last_wake: datetime | None
    pending_events: int
    not_before: datetime | None
    lease_holder: str | None
    lease_expires_at: datetime | None
    last_capped: datetime | None = None
    hold: Hold | None = None


async def status_rows(  # noqa: PLR0913
    store: SmeLister,
    queue: QueueSnapshotter,
    manifest: Manifest,
    overrides: Mapping[str, Autonomy],
    *,
    traffic: TrafficReader | None = None,
    holds: HoldReader | None = None,
) -> list[SmeRow]:
    """Describe every SME with its effective autonomy, queue depth, lease, hold and caps.

    Args:
        store: The registry.
        queue: The lock queue.
        manifest: The scope manifest.
        overrides: The runtime autonomy overrides, by scope id.
        traffic: The per-SME traffic state, which records capped turns, or None to
            leave `last_capped` unset.
        holds: Why each held wake is held, or None to leave `hold` unset.

    Returns:
        One row per SME, retired ones included, sorted by agent ID.
    """
    entries = {entry.agent_id: entry for entry in await queue.snapshot()}
    held = {} if holds is None else {item.agent_id: item.hold for item in await holds.held()}
    rows: list[SmeRow] = []
    for sme in await store.list_smes():
        entry = entries.get(sme.agent_id)
        capped = None if traffic is None else (await traffic.load(sme.agent_id)).last_capped_at
        rows.append(
            SmeRow(
                agent_id=sme.agent_id,
                name=sme.name,
                status=sme.status,
                paused_by=sme.paused_by,
                autonomy=effective_autonomy(sme, manifest, overrides),
                overridden=any(scope_id in overrides for scope_id in sme.scope_ids),
                last_wake=sme.last_wake,
                pending_events=0 if entry is None else entry.pending_events,
                not_before=None if entry is None else entry.not_before,
                lease_holder=None if entry is None else entry.holder,
                lease_expires_at=None if entry is None else entry.expires_at,
                last_capped=capped,
                hold=held.get(sme.agent_id),
            )
        )
    return rows


async def _require(store: RegistryStore, agent_id: AgentId) -> Sme:
    """Fetch an SME that must exist.

    Args:
        store: The registry.
        agent_id: The SME.

    Returns:
        The SME.

    Raises:
        UnknownSmeError: If the registry has no such SME.
    """
    try:
        return await store.get(agent_id)
    except KeyError:
        raise UnknownSmeError(agent_id) from None


def manual_event(agent_id: AgentId, at: datetime, note: str = "") -> Event:
    """Build the event a manual wake delivers.

    Args:
        agent_id: The SME to wake.
        at: When the operator asked. Must be timezone-aware.
        note: Why, which becomes the event's subject.

    Returns:
        A `manual` event keyed by agent and request time.
    """
    moment = at.astimezone(UTC)
    return Event(
        event_id=event_key(WakeReason.MANUAL, MANUAL_SOURCE, agent_id, moment.isoformat()),
        agent_id=agent_id,
        reason=WakeReason.MANUAL,
        occurred_at=moment,
        subject=note or "Woken by the operator",
        source=MANUAL_SOURCE,
    )


async def wake(  # noqa: PLR0913
    store: SqliteRegistryStore,
    queue: SqliteLockQueue,
    agent_id: AgentId,
    *,
    note: str = "",
    now: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Event:
    """Queue a manual wake for an SME, claimable at once.

    A manual wake merged into a held one keeps the hold, as `merged_not_before` decides,
    unless `now` clears it. A paused SME's wake waits in the queue until it is resumed,
    and a running supervisor that paused every claim for a usage limit keeps that pause.

    Args:
        store: The registry.
        queue: The lock queue.
        agent_id: The SME to wake.
        note: Why, which the SME sees as the event's subject.
        now: Clear any hold on the SME's pending wake, such as a failure backoff, so it
            is claimable at once.
        clock: Returns the current time.

    Returns:
        The event queued.

    Raises:
        UnknownSmeError: If the registry has no such SME.
        ValueError: If the SME is retired.
    """
    sme = await _require(store, agent_id)
    if sme.status is SmeStatus.RETIRED:
        msg = f"{agent_id} is retired and takes no turns"
        raise ValueError(msg)
    moment = clock()
    event = manual_event(agent_id, moment, note)
    await queue.enqueue(Wake(agent_id=agent_id, events=(event,)), not_before=moment)
    if now:
        await queue.clear_hold(agent_id)
    return event


async def set_paused(store: RegistryStore, target: str, *, paused: bool) -> list[Sme]:
    """Pause or resume one SME, or every live SME.

    A paused SME takes no turns. Its wakes stay queued and run once it is resumed.

    Args:
        store: The registry.
        target: An agent ID, or `all` for every SME that is not retired.
        paused: True to pause, False to resume.

    Returns:
        The SMEs whose status changed.

    Raises:
        UnknownSmeError: If `target` names no SME.
        ValueError: If `target` names a retired SME.
    """
    if target == ALL:
        smes = [sme for sme in await store.list_smes() if sme.status is not SmeStatus.RETIRED]
    else:
        smes = [await _require(store, cast("AgentId", target))]
    status = SmeStatus.PAUSED if paused else SmeStatus.DORMANT
    changed: list[Sme] = []
    for sme in smes:
        if (sme.status is SmeStatus.PAUSED) == paused:
            continue
        changed.append(await store.set_status(sme.agent_id, status))
    return changed


def kill_switch_line(state: KillSwitchState | None, now: datetime) -> str:
    """Describe the global kill switch in one line.

    Args:
        state: The switch's state if it is engaged, or None.
        now: The current time, for how long it has been engaged.

    Returns:
        Such as `kill switch: off`, or when it was engaged and why.
    """
    if state is None:
        return "kill switch: off"
    reason = state.reason or "no reason given"
    when = _relative(state.engaged_at, now)
    return f"KILL SWITCH ON since {when}: {reason}. No SME runs until `omnissiah kill-switch off`."


class UnknownScopeError(LookupError):
    """The manifest has no scope with the given id."""

    def __init__(self, scope_id: str) -> None:
        """Name the missing scope.

        Args:
            scope_id: The scope id that was asked for.
        """
        super().__init__(f"no scope {scope_id!r} in the manifest")
        self.scope_id = scope_id


async def set_autonomy(
    overrides: AutonomyOverrides,
    manifest: Manifest,
    scope_id: str,
    autonomy: Autonomy | None,
) -> Autonomy:
    """Override a scope's autonomy from its SME's next turn on, or clear the override.

    Args:
        overrides: The runtime autonomy overrides.
        manifest: The scope manifest.
        scope_id: The manifest scope.
        autonomy: The level to run it at, or None to go back to the manifest's.

    Returns:
        The level the scope now runs at.

    Raises:
        UnknownScopeError: If the manifest has no such scope.
    """
    scope = next((scope for scope in manifest.scopes if scope.id == scope_id), None)
    if scope is None:
        raise UnknownScopeError(scope_id)
    await overrides.set_level(scope_id, autonomy)
    return scope.autonomy if autonomy is None else autonomy


@dataclass(frozen=True, slots=True)
class Attach:
    """How to resume an SME's latest session in an interactive Claude Code.

    Attributes:
        agent_id: The SME.
        workdir: The directory its sessions run in.
        session_id: Its latest session.
        transcript: The mirrored transcript file in the data directory.
    """

    agent_id: AgentId
    workdir: Path
    session_id: str
    transcript: Path

    @property
    def command(self) -> str:
        """The shell command that resumes the session."""
        return f"cd {self.workdir} && claude --resume {self.session_id}"


async def attach(
    store: SqliteRegistryStore,
    sessions: LocalSessionStore,
    workdir: WorkdirResolver,
    agent_id: AgentId,
) -> Attach | None:
    """Find an SME's latest session.

    The registry's session is used when it has one; otherwise the newest transcript in
    the SME's session scope.

    Args:
        store: The registry.
        sessions: The session store.
        workdir: Maps an SME to its working directory.
        agent_id: The SME.

    Returns:
        How to resume it, or None if it has never run.

    Raises:
        UnknownSmeError: If the registry has no such SME.
    """
    sme = await _require(store, agent_id)
    directory = workdir(agent_id)
    project_key = project_key_for_directory(str(directory))
    session: SessionRef | None = sme.session
    session_id = session.session_id if session is not None else None
    if session_id is None:
        session_id = latest_session(await sessions.list_sessions(project_key))
    if session_id is None:
        return None
    key_project = session.project_key if session is not None else project_key
    transcript = sessions.path_for({"project_key": key_project, "session_id": session_id})
    return Attach(
        agent_id=agent_id,
        workdir=cast("Path", directory),
        session_id=session_id,
        transcript=transcript,
    )


def matches(line: str, sme: str | None) -> bool:
    """Tell whether a structured log line belongs to an SME.

    Args:
        line: One JSON log line.
        sme: The agent ID to keep, or None to keep every line.

    Returns:
        True if the line should be shown.
    """
    if sme is None:
        return True
    try:
        payload = cast("object", json.loads(line))
    except ValueError:
        return False
    return isinstance(payload, dict) and cast("dict[str, object]", payload).get("sme_id") == sme


def tail(path: Path, lines: int, sme: str | None = None) -> list[str]:
    """Read the last lines of the structured log.

    Args:
        path: The log file.
        lines: The most lines to return.
        sme: Keep only this SME's lines, or None for all.

    Returns:
        The lines, oldest first, without newlines. Empty if the log does not exist.
    """
    if lines <= 0 or not path.exists():
        return []
    with path.open(encoding="utf-8", errors="replace") as handle:
        kept = [line.rstrip("\n") for line in handle if matches(line, sme)]
    return kept[-lines:]


def _counts_text(counts: SwarmCounts) -> str:
    """Describe subagent counts by state.

    Args:
        counts: The counts.

    Returns:
        Text such as `1 queued, 2 running, 0 finished, 0 failed`.
    """
    return (
        f"{counts.queued} queued, {counts.running} running, "
        f"{counts.finished} finished, {counts.failed} failed"
    )


def swarm_lines(rows: Sequence[SmeRow], subagents: Sequence[StoredSubagent]) -> list[str]:
    """Count the whole swarm: every SME not retired plus every subagent they spawned.

    Args:
        rows: The SMEs' status rows.
        subagents: Every subagent kept, finished ones included.

    Returns:
        The swarm's total line, then one line per SME that spawned any subagent.
    """
    smes = sum(1 for row in rows if row.status is not SmeStatus.RETIRED)
    counts = SwarmCounts.of(subagents)
    header = (
        f"Swarm: {smes + counts.total} agents, {smes} SMEs and {counts.total} subagents "
        f"({_counts_text(counts)})"
    )
    lines = [header]
    spawners = sorted({subagent.agent_id for subagent in subagents})
    for agent_id in spawners:
        own = SwarmCounts.of(s for s in subagents if s.agent_id == agent_id)
        lines.append(f"  {agent_id}: {own.total} subagents ({_counts_text(own)})")
    return lines


def format_rows(rows: Sequence[SmeRow], now: datetime) -> list[str]:
    """Render status rows as an aligned table.

    Args:
        rows: The rows.
        now: The current time, for relative lease, wake and cap times.

    Returns:
        The table's lines, header first.
    """
    header = (
        "SME",
        "STATUS",
        "AUTONOMY",
        "QUEUED",
        "HOLD",
        "LEASE",
        "LAST WAKE",
        "LAST CAPPED",
        "NAME",
    )
    table: list[tuple[str, ...]] = [header]
    for row in rows:
        lease = "-"
        if row.lease_holder is not None and row.lease_expires_at is not None:
            lease = f"{row.lease_holder} ({_relative(row.lease_expires_at, now)})"
        table.append(
            (
                row.agent_id,
                _status_cell(row),
                row.autonomy.value + ("*" if row.overridden else ""),
                str(row.pending_events),
                _hold_cell(row, now),
                lease,
                "-" if row.last_wake is None else _relative(row.last_wake, now),
                "-" if row.last_capped is None else _relative(row.last_capped, now),
                row.name,
            )
        )
    widths = [max(len(line[column]) for line in table) for column in range(len(header) - 1)]
    return [_join(line, widths) for line in table]


def _hold_cell(row: SmeRow, now: datetime) -> str:
    """Render why a row's pending wake is held, and until when.

    Args:
        row: The row.
        now: The current time.

    Returns:
        Such as `failure backoff (attempt 2), in 4m`, or `-` if it is not held.
    """
    if row.hold is None or row.not_before is None:
        return "-"
    return f"{row.hold.describe()}, {_relative(row.not_before, now)}"


def _status_cell(row: SmeRow) -> str:
    """Render a row's status, naming why it is paused.

    Args:
        row: The row.

    Returns:
        Such as `dormant`, `paused (operator)` or `paused (unlisted)`.
    """
    if row.paused_by is PauseOrigin.MANIFEST:
        return f"{row.status.value} (unlisted)"
    if row.paused_by is PauseOrigin.OPERATOR:
        return f"{row.status.value} (operator)"
    return row.status.value


def _join(cells: Sequence[str], widths: Sequence[int]) -> str:
    """Pad every cell but the last to its column's width and join them.

    Args:
        cells: The row's cells.
        widths: The width of every column but the last.

    Returns:
        The row, without trailing spaces.
    """
    padded = [cell.ljust(width) for cell, width in zip(cells, widths, strict=False)]
    return "  ".join([*padded, cells[-1]]).rstrip()


def _relative(moment: datetime, now: datetime) -> str:
    """Describe a time relative to now, to the second.

    Args:
        moment: The time.
        now: The current time.

    Returns:
        Such as `3m ago` or `in 40s`.
    """
    seconds = int((moment - now).total_seconds())
    span = abs(seconds)
    size, unit = next((size, unit) for size, unit in UNITS if span >= size or size == 1)
    text = f"{span // size}{unit}"
    return f"in {text}" if seconds > 0 else f"{text} ago"
