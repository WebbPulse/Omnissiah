"""Tests for the local operator controls behind the CLI."""

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from omnissiah.core.manifest import (
    Autonomy,
    Manifest,
    Model,
    TrackerScope,
    TrackerScopeKind,
    parse_manifest,
)
from omnissiah.core.models import AgentId, SessionRef, Wake, WakeReason
from omnissiah.core.registry import (
    ChangeKind,
    KillSwitchState,
    PauseOrigin,
    Sme,
    SmeChange,
    SmeStatus,
)
from omnissiah.core.subagents import SubagentStatus
from omnissiah.core.traffic import TrafficState
from omnissiah.local import control
from omnissiah.local.app import local_workdir
from omnissiah.local.autonomy import FileAutonomyOverrides, overrides_path
from omnissiah.local.holds import Hold, HoldKind
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.session_store import LocalSessionStore
from omnissiah.local.subagent_store import StoredSubagent
from omnissiah.local.traffic_store import SqliteTrafficStore
from tests.fakes import ManualClock

pytestmark = [pytest.mark.anyio, pytest.mark.component]

CORE = AgentId("project-OMNI")
WEB = AgentId("project-WEB")
NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
MANIFEST = """\
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
"""


def _sme(agent_id: AgentId, *scope_ids: str, status: SmeStatus = SmeStatus.DORMANT) -> Sme:
    """Build an SME.

    Args:
        agent_id: Its agent ID.
        *scope_ids: The manifest scopes it carries.
        status: Its status.

    Returns:
        The SME.
    """
    return Sme(
        agent_id=agent_id,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, agent_id.removeprefix("project-")),
        name=agent_id,
        status=status,
        autonomy=Autonomy.OBSERVE,
        model=Model.OPUS,
        scope_ids=scope_ids,
    )


@pytest.fixture
def manifest() -> Manifest:
    """Parse the test manifest.

    Returns:
        The manifest.
    """
    return parse_manifest(MANIFEST)


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[SqliteRegistryStore]:
    """Open a registry holding two live SMEs and a retired one.

    Args:
        tmp_path: The data directory.

    Yields:
        The registry.
    """
    registry = SqliteRegistryStore(tmp_path)
    smes = (
        _sme(CORE, "omnissiah"),
        _sme(WEB),
        _sme(AgentId("project-OLD"), status=SmeStatus.RETIRED),
    )
    await registry.apply([SmeChange(kind=ChangeKind.CREATED, after=sme) for sme in smes])
    yield registry
    registry.close()


@pytest.fixture
def clock() -> ManualClock:
    """Build a clock at a fixed time.

    Returns:
        The clock.
    """
    return ManualClock(NOW)


@pytest.fixture
def queue(tmp_path: Path, clock: ManualClock) -> SqliteLockQueue:
    """Open a lock queue on the test clock.

    Args:
        tmp_path: The data directory.
        clock: The test clock.

    Returns:
        The queue.
    """
    return SqliteLockQueue(tmp_path, clock=clock)


async def test_wake_queues_a_manual_event_claimable_now(
    store: SqliteRegistryStore, queue: SqliteLockQueue, clock: ManualClock
) -> None:
    """A manual wake enqueues one manual event with the note as its subject."""
    event = await control.wake(store, queue, CORE, note="look at #7", clock=clock)
    assert event.reason is WakeReason.MANUAL
    assert event.subject == "look at #7"
    lease = await queue.claim("test", timedelta(minutes=1))
    assert lease is not None
    assert lease.wake.events == (event,)


async def test_wake_refuses_unknown_and_retired_smes(
    store: SqliteRegistryStore, queue: SqliteLockQueue
) -> None:
    """Waking an unknown or retired SME raises and queues nothing."""
    with pytest.raises(control.UnknownSmeError):
        await control.wake(store, queue, AgentId("project-NOPE"))
    with pytest.raises(ValueError, match="retired"):
        await control.wake(store, queue, AgentId("project-OLD"))
    assert await queue.snapshot() == []


async def test_pause_and_resume_all_skip_retired(store: SqliteRegistryStore) -> None:
    """Pausing all pauses every live SME, and resuming all makes them dormant again."""
    paused = await control.set_paused(store, control.ALL, paused=True)
    assert {sme.agent_id for sme in paused} == {CORE, WEB}
    assert await control.set_paused(store, CORE, paused=True) == []
    statuses = {sme.agent_id: sme.status for sme in await store.list_smes()}
    assert statuses[AgentId("project-OLD")] is SmeStatus.RETIRED
    resumed = await control.set_paused(store, control.ALL, paused=False)
    assert {sme.agent_id for sme in resumed} == {CORE, WEB}
    assert (await store.get(CORE)).status is SmeStatus.DORMANT


async def test_autonomy_override_shows_in_status(
    tmp_path: Path, store: SqliteRegistryStore, queue: SqliteLockQueue, manifest: Manifest
) -> None:
    """An override written through the file changes the SME's effective autonomy."""
    overrides = FileAutonomyOverrides(overrides_path(tmp_path))
    now = await control.set_autonomy(overrides, manifest, "omnissiah", Autonomy.SHADOW)
    assert now is Autonomy.SHADOW
    assert json.loads(overrides_path(tmp_path).read_text()) == {"omnissiah": "shadow"}
    await control.wake(store, queue, CORE)
    rows = {
        row.agent_id: row
        for row in await control.status_rows(store, queue, manifest, await overrides.levels())
    }
    assert rows[CORE].autonomy is Autonomy.SHADOW
    assert rows[CORE].overridden
    assert rows[CORE].pending_events == 1
    assert rows[WEB].autonomy is Autonomy.OBSERVE
    assert not rows[WEB].overridden
    cleared = await control.set_autonomy(overrides, manifest, "omnissiah", None)
    assert cleared is Autonomy.PROPOSE
    assert await overrides.levels() == {}


async def test_autonomy_refuses_unknown_scope(tmp_path: Path, manifest: Manifest) -> None:
    """Overriding a scope the manifest does not have raises and writes nothing."""
    overrides = FileAutonomyOverrides(overrides_path(tmp_path))
    with pytest.raises(control.UnknownScopeError):
        await control.set_autonomy(overrides, manifest, "nope", Autonomy.ACT)
    assert await overrides.levels() == {}


async def test_attach_uses_the_registry_session(tmp_path: Path, store: SqliteRegistryStore) -> None:
    """Attach resumes the session the registry recorded, in the SME's workdir."""
    workdir = local_workdir(tmp_path)
    sessions = LocalSessionStore(tmp_path)
    assert await control.attach(store, sessions, workdir, CORE) is None
    await store.record_wake(CORE, NOW, SessionRef(CORE, "proj", "s-1"))
    found = await control.attach(store, sessions, workdir, CORE)
    assert found is not None
    assert found.session_id == "s-1"
    assert found.command == f"cd {tmp_path / 'work' / CORE} && claude --resume s-1"


def test_tail_filters_by_sme(tmp_path: Path) -> None:
    """Tail keeps the last lines, optionally only those logged for one SME."""
    log = tmp_path / "log.jsonl"
    assert control.tail(log, 5) == []
    lines = [
        json.dumps({"sme_id": CORE, "n": 1}),
        "not json",
        json.dumps({"sme_id": WEB, "n": 2}),
        json.dumps({"sme_id": CORE, "n": 3}),
    ]
    log.write_text("\n".join(lines) + "\n")
    assert control.tail(log, 2) == lines[2:]
    assert control.tail(log, 5, CORE) == [lines[0], lines[3]]


async def test_format_rows_marks_overrides(
    store: SqliteRegistryStore, queue: SqliteLockQueue, manifest: Manifest
) -> None:
    """The status table has a header and marks an overridden autonomy with a star."""
    rows = await control.status_rows(store, queue, manifest, {"omnissiah": Autonomy.ACT})
    table = control.format_rows(rows, NOW)
    assert len(table) == len(rows) + 1
    assert any(CORE in line and "act*" in line for line in table)


async def test_status_shows_when_an_smes_turn_was_last_capped(
    tmp_path: Path, store: SqliteRegistryStore, queue: SqliteLockQueue, manifest: Manifest
) -> None:
    """A capped turn recorded in the traffic store shows in its own status column."""
    traffic = SqliteTrafficStore(tmp_path / "traffic")
    await traffic.save(CORE, TrafficState(last_capped_at=NOW - timedelta(minutes=3)))
    rows = {
        row.agent_id: row
        for row in await control.status_rows(store, queue, manifest, {}, traffic=traffic)
    }
    assert rows[CORE].last_capped == NOW - timedelta(minutes=3)
    assert rows[WEB].last_capped is None
    table = control.format_rows(list(rows.values()), NOW)
    assert "LAST CAPPED" in table[0]
    assert any(CORE in line and "3m ago" in line for line in table)
    without = await control.status_rows(store, queue, manifest, {})
    assert all(row.last_capped is None for row in without)
    traffic.close()


async def test_snapshot_reports_pending_and_held(
    store: SqliteRegistryStore, queue: SqliteLockQueue, clock: ManualClock
) -> None:
    """The queue snapshot counts pending events and shows a live lease's holder."""
    await control.wake(store, queue, CORE, clock=clock)
    lease = await queue.claim("worker-1", timedelta(minutes=1))
    assert lease is not None
    await queue.enqueue(Wake(agent_id=CORE, events=(control.manual_event(CORE, NOW, "b"),)))
    [entry] = await queue.snapshot()
    assert entry.holder == "worker-1"
    assert entry.pending_events == 1
    clock.advance(timedelta(minutes=2))
    [expired] = await queue.snapshot()
    assert expired.holder is None


async def test_format_rows_names_why_an_sme_is_paused(
    tmp_path: Path, queue: SqliteLockQueue, manifest: Manifest
) -> None:
    """The status column says whether the manifest or an operator paused an SME."""
    registry = SqliteRegistryStore(tmp_path / "why")
    unlisted = Sme(
        agent_id=WEB,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "WEB"),
        name=WEB,
        status=SmeStatus.PAUSED,
        autonomy=Autonomy.OBSERVE,
        model=Model.OPUS,
        paused_by=PauseOrigin.MANIFEST,
    )
    await registry.apply(
        [
            SmeChange(kind=ChangeKind.CREATED, after=_sme(CORE, "omnissiah")),
            SmeChange(kind=ChangeKind.CREATED, after=unlisted),
        ]
    )
    await control.set_paused(registry, CORE, paused=True)
    rows = await control.status_rows(registry, queue, manifest, {})
    assert [row.paused_by for row in rows] == [PauseOrigin.OPERATOR, PauseOrigin.MANIFEST]
    table = control.format_rows(rows, NOW)
    assert any(CORE in line and "paused (operator)" in line for line in table)
    assert any(WEB in line and "paused (unlisted)" in line for line in table)
    await control.set_paused(registry, WEB, paused=False)
    resumed = control.format_rows(await control.status_rows(registry, queue, manifest, {}), NOW)
    assert any(WEB in line and "dormant" in line for line in resumed)
    registry.close()


def test_kill_switch_line_names_when_and_why() -> None:
    """An engaged switch shows how long ago and why; a released one shows off."""
    state = KillSwitchState(engaged_at=NOW - timedelta(minutes=3), reason="runaway")
    line = control.kill_switch_line(state, NOW)
    assert line.startswith("KILL SWITCH ON since 3m ago: runaway.")
    assert "no reason given" in control.kill_switch_line(KillSwitchState(NOW, ""), NOW)
    assert control.kill_switch_line(None, NOW) == "kill switch: off"


async def test_status_shows_why_a_wake_is_held(
    store: SqliteRegistryStore, queue: SqliteLockQueue, manifest: Manifest
) -> None:
    """A held wake's recorded reason shows in the status table's hold column."""
    until = NOW + timedelta(minutes=4)
    await queue.enqueue(
        Wake(agent_id=CORE, events=(control.manual_event(CORE, NOW, "a"),)), not_before=until
    )
    await queue.record_hold(CORE, until, Hold(HoldKind.FAILURE_BACKOFF, attempt=2))
    rows = {
        row.agent_id: row
        for row in await control.status_rows(store, queue, manifest, {}, holds=queue)
    }
    assert rows[CORE].hold == Hold(HoldKind.FAILURE_BACKOFF, attempt=2)
    assert rows[WEB].hold is None
    table = control.format_rows(list(rows.values()), NOW)
    assert "HOLD" in table[0]
    assert any(CORE in line and "failure backoff (attempt 2), in 4m" in line for line in table)
    without = await control.status_rows(store, queue, manifest, {})
    assert all(row.hold is None for row in without)


async def test_wake_now_clears_a_hold(
    store: SqliteRegistryStore, queue: SqliteLockQueue, clock: ManualClock
) -> None:
    """A plain wake keeps a held wake held; a wake with `now` makes it claimable."""
    until = NOW + timedelta(hours=1)
    await queue.enqueue(
        Wake(agent_id=CORE, events=(control.manual_event(CORE, NOW, "a"),)), not_before=until
    )
    await queue.record_hold(CORE, until, Hold(HoldKind.RATE_LIMIT))
    await control.wake(store, queue, CORE, clock=clock)
    assert await queue.claim("test", timedelta(minutes=1)) is None
    await control.wake(store, queue, CORE, now=True, clock=clock)
    assert await queue.held() == []
    lease = await queue.claim("test", timedelta(minutes=1))
    assert lease is not None
    assert lease.agent_id == CORE


def _subagent(agent_id: AgentId, name: str, status: SubagentStatus) -> StoredSubagent:
    """Build a stored subagent.

    Args:
        agent_id: The SME that spawned it.
        name: Its name.
        status: Its status.

    Returns:
        The subagent.
    """
    return StoredSubagent(
        agent_id=agent_id,
        repo="WebbPulse/Omnissiah",
        name=name,
        status=status,
        branch=None,
        issue=None,
        origins=(),
        parents=(),
        pull_request=None,
        pull_request_url=None,
        error=None,
        spawned_at=NOW,
        updated_at=NOW,
        finished_at=None,
    )


async def test_swarm_lines_count_smes_and_their_subagents(
    store: SqliteRegistryStore, queue: SqliteLockQueue, manifest: Manifest
) -> None:
    """The swarm line counts live SMEs plus subagents, then each spawning SME's own."""
    rows = await control.status_rows(store, queue, manifest, {})
    subagents = [
        _subagent(CORE, "a", SubagentStatus.QUEUED),
        _subagent(CORE, "b", SubagentStatus.VERIFYING),
        _subagent(CORE, "c", SubagentStatus.DONE),
        _subagent(WEB, "d", SubagentStatus.UNVERIFIED),
    ]
    assert control.swarm_lines(rows, subagents) == [
        "Swarm: 6 agents, 2 SMEs and 4 subagents (1 queued, 1 running, 1 finished, 1 failed)",
        "  project-OMNI: 3 subagents (1 queued, 1 running, 1 finished, 0 failed)",
        "  project-WEB: 1 subagents (0 queued, 0 running, 0 finished, 1 failed)",
    ]


async def test_swarm_lines_without_subagents_count_only_smes(
    store: SqliteRegistryStore, queue: SqliteLockQueue, manifest: Manifest
) -> None:
    """With no subagent spawned, the swarm is the live SMEs alone."""
    rows = await control.status_rows(store, queue, manifest, {})
    assert control.swarm_lines(rows, []) == [
        "Swarm: 2 agents, 2 SMEs and 0 subagents (0 queued, 0 running, 0 finished, 0 failed)"
    ]
