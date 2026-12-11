"""Tests for how local mode counts an SME's repair attempts and caps them per turn."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from omnissiah.core.manifest import Manifest
from omnissiah.core.models import Actor, ActorKind, Event, Wake, WakeReason
from omnissiah.core.registry import ADHOC_AGENT_ID, ChangeKind, SmeChange, plan_sync
from omnissiah.core.repair import RepairPolicy
from omnissiah.local.app import SmeTools
from omnissiah.local.autonomy import FileAutonomyOverrides, overrides_path
from omnissiah.local.config import ConfigError, load_config
from omnissiah.local.repair_store import SqliteRepairLedger
from omnissiah.tools import SmeToolset
from tests.fakes import InMemoryAuditSink, InMemoryRegistryStore, InMemoryTracker, ManualClock

pytestmark = [pytest.mark.anyio, pytest.mark.component]

NOW = datetime(2026, 12, 10, tzinfo=UTC)
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
EMPTY = Manifest(version=1, scopes=())
REPO = "WebbPulse/Omnissiah"


def _red_ci(event_id: str, number: int = 7) -> Wake:
    """Build a wake for the ad-hoc SME saying CI failed on one of its pull requests.

    Args:
        event_id: The event's id.
        number: The pull request.

    Returns:
        The wake.
    """
    event = Event(
        event_id=event_id,
        agent_id=ADHOC_AGENT_ID,
        reason=WakeReason.CI_FAILED,
        occurred_at=NOW,
        pull_request=number,
        source=f"github:{REPO}",
    )
    return Wake(agent_id=ADHOC_AGENT_ID, events=(event,))


def _exhausted(toolset: SmeToolset) -> dict[tuple[str, int], int]:
    """Read which pull requests a turn's toolset holds over the repair cap.

    Args:
        toolset: The toolset.

    Returns:
        The pull requests over the cap, with their attempts.
    """
    return dict(toolset.context.exhausted_repairs)


async def test_the_turn_after_the_cap_is_closed_to_repairs(tmp_path: Path) -> None:
    """The third red CI wake on one pull request, with a cap of two, closes it to repairs."""
    store = InMemoryRegistryStore()
    adhoc = plan_sync([], [], EMPTY, []).sme(ADHOC_AGENT_ID)
    await store.apply([SmeChange(ChangeKind.CREATED, adhoc)])
    tools = SmeTools(
        store,
        InMemoryTracker(BOT, clock=ManualClock(NOW)),
        EMPTY,
        InMemoryAuditSink(),
        FileAutonomyOverrides(overrides_path(tmp_path)),
        repairs=SqliteRepairLedger(tmp_path),
        repair_policy=RepairPolicy(max_attempts=2),
    )
    seen: list[dict[tuple[str, int], int]] = []
    escalated: list[frozenset[tuple[str, int]]] = []
    for attempt in range(3):
        tools.expect(_red_ci(str(attempt)))
        toolset = await tools(ADHOC_AGENT_ID)
        seen.append(_exhausted(toolset))
        escalated.append(toolset.context.escalated_repairs)
    toolset = await tools(ADHOC_AGENT_ID)
    seen.append(_exhausted(toolset))
    escalated.append(toolset.context.escalated_repairs)

    key = (REPO.casefold(), 7)
    assert seen == [{}, {}, {key: 3}, {key: 3}]
    assert escalated == [frozenset(), frozenset(), frozenset(), frozenset({key})]


async def test_a_capped_pull_request_stays_closed_to_turns_without_its_wake(
    tmp_path: Path,
) -> None:
    """A turn woken by something else still may not repair a pull request past the cap."""
    store = InMemoryRegistryStore()
    adhoc = plan_sync([], [], EMPTY, []).sme(ADHOC_AGENT_ID)
    await store.apply([SmeChange(ChangeKind.CREATED, adhoc)])
    tools = SmeTools(
        store,
        InMemoryTracker(BOT, clock=ManualClock(NOW)),
        EMPTY,
        InMemoryAuditSink(),
        FileAutonomyOverrides(overrides_path(tmp_path)),
        repairs=SqliteRepairLedger(tmp_path),
        repair_policy=RepairPolicy(max_attempts=1),
    )
    for attempt in range(2):
        tools.expect(_red_ci(str(attempt)))
        await tools(ADHOC_AGENT_ID)
    tools.expect(_red_ci("other", number=8))

    assert _exhausted(await tools(ADHOC_AGENT_ID)) == {(REPO.casefold(), 7): 2}


async def test_without_a_ledger_nothing_is_capped(tmp_path: Path) -> None:
    """A factory with no repair ledger closes no pull request."""
    store = InMemoryRegistryStore()
    adhoc = plan_sync([], [], EMPTY, []).sme(ADHOC_AGENT_ID)
    await store.apply([SmeChange(ChangeKind.CREATED, adhoc)])
    tools = SmeTools(
        store,
        InMemoryTracker(BOT, clock=ManualClock(NOW)),
        EMPTY,
        InMemoryAuditSink(),
        FileAutonomyOverrides(overrides_path(tmp_path)),
    )
    for attempt in range(5):
        tools.expect(_red_ci(str(attempt)))
        assert _exhausted(await tools(ADHOC_AGENT_ID)) == {}


CONFIG = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "standupless"
workspace_id = "ws-1"
"""


def test_the_repair_cap_is_configurable(tmp_path: Path) -> None:
    """The cap defaults to three; the file and the environment can each set it."""
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    assert load_config(path, {}).repair_max_attempts == 3
    path.write_text("repair_max_attempts = 5\n" + CONFIG)
    assert load_config(path, {}).repair_max_attempts == 5
    assert load_config(path, {"OMNISSIAH_REPAIR_MAX_ATTEMPTS": "1"}).repair_max_attempts == 1


@pytest.mark.parametrize("value", ["0", "-1", "1.5", '"many"'])
def test_rejects_a_cap_that_is_not_a_positive_whole_number(tmp_path: Path, value: str) -> None:
    """Zero, negative, fractional and text caps are config problems."""
    path = tmp_path / "config.toml"
    path.write_text(f"repair_max_attempts = {value}\n" + CONFIG)
    with pytest.raises(ConfigError) as caught:
        load_config(path, {})
    assert any(problem.startswith("repair_max_attempts:") for problem in caught.value.problems)
