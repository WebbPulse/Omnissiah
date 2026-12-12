"""Tests for the SQLite ledger local mode keeps deferred merges and merge stops in."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import anyio
import anyio.lowlevel
import pytest

from omnissiah.core.merging import MERGE_WAIT_SOURCE, HaltKind, MergeHalt, MergeWait
from omnissiah.core.models import AgentId, Event, IssueKey, WakeReason
from omnissiah.local.app import merge_release_sink
from omnissiah.local.merge_store import DATABASE_NAME, SqliteMergeLedger
from tests.fakes import InMemoryMergeLedger

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from omnissiah.core.merging import MergeLedger

pytestmark = [pytest.mark.anyio, pytest.mark.component]

WEB = AgentId("project-WEB")
API = AgentId("project-API")
REPO = "WebbPulse/site"
NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)


def _wait(number: int, *waiting_for: int, agent_id: AgentId = WEB, at: datetime = NOW) -> MergeWait:
    """Build a deferral in `REPO`.

    Args:
        number: The deferred pull request.
        *waiting_for: The pull requests it waits on.
        agent_id: The SME that deferred it.
        at: When it was deferred.

    Returns:
        The deferral.
    """
    return MergeWait(
        agent_id=agent_id,
        repo=REPO,
        number=number,
        waiting_for=waiting_for,
        reason="stacked",
        deferred_at=at,
        issue=IssueKey("WEB-1"),
    )


@pytest.fixture(params=["sqlite", "memory"])
def ledger(request: pytest.FixtureRequest, tmp_path: Path) -> MergeLedger:
    """Each merge ledger, so the fake keeps to the real one's contract.

    Args:
        request: The parameter naming the ledger.
        tmp_path: A data directory.

    Returns:
        The ledger.
    """
    if request.param == "sqlite":
        return SqliteMergeLedger(tmp_path)
    return InMemoryMergeLedger()


async def _release(ledger: MergeLedger, repo: str, merged: int) -> list[int]:
    """Read the waits on a merged pull request and forget them, as a delivered wake does.

    Args:
        ledger: The ledger.
        repo: The repository.
        merged: The merged pull request.

    Returns:
        The deferred pull requests released, oldest first.
    """
    waits = await ledger.waiting_on(repo, merged)
    await ledger.forget(waits)
    return [wait.number for wait in waits]


async def test_a_merge_reads_every_wait_on_it_oldest_first(ledger: MergeLedger) -> None:
    """The waits naming the merged pull request come back oldest first, still held."""
    later = NOW + timedelta(minutes=1)
    await ledger.defer(_wait(3, 1, at=later))
    await ledger.defer(_wait(2, 1, agent_id=API))
    await ledger.defer(_wait(4, 9))
    waiting = await ledger.waiting_on("webbpulse/SITE", 1)
    assert [(wait.agent_id, wait.number) for wait in waiting] == [(API, 2), (WEB, 3)]
    assert waiting[1] == _wait(3, 1, at=later)
    assert await ledger.waiting_on(REPO, 1) == waiting


async def test_forgetting_drops_only_the_waits_delivered(ledger: MergeLedger) -> None:
    """Forgotten waits are gone; the rest, and any deferred again since, are kept."""
    await ledger.defer(_wait(2, 1))
    await ledger.defer(_wait(3, 1, agent_id=API))
    await ledger.defer(_wait(4, 9))
    waiting = await ledger.waiting_on(REPO, 1)
    await ledger.defer(_wait(3, 1, agent_id=API, at=NOW + timedelta(minutes=5)))
    await ledger.forget(waiting)
    assert [wait.number for wait in await ledger.waiting_on(REPO, 1)] == [3]
    assert await _release(ledger, REPO, 9) == [4]


async def test_deferring_again_replaces_the_earlier_wait(ledger: MergeLedger) -> None:
    """A pull request an SME defers twice waits only on what it named last."""
    await ledger.defer(_wait(2, 1))
    await ledger.defer(_wait(2, 5))
    assert await _release(ledger, REPO, 1) == []
    assert [wait.waiting_for for wait in await ledger.waiting_on(REPO, 5)] == [(5,)]


def _halt(kind: HaltKind = HaltKind.BYPASS, sha: str | None = "abc") -> MergeHalt:
    """Build a stop on merging in `REPO`.

    Args:
        kind: Why merging stopped.
        sha: The merge commit.

    Returns:
        The stop.
    """
    return MergeHalt(
        kind=kind,
        reason="bypassed",
        base_ref="main",
        pull_request=7,
        issue=IssueKey("WEB-1"),
        merge_sha=sha,
    )


async def test_a_halt_stops_merging_in_one_repository(ledger: MergeLedger) -> None:
    """A stopped repository reports its stop; another does not."""
    assert await ledger.halted(REPO) is None
    await ledger.halt(REPO, _halt())
    assert await ledger.halted("WEBBPULSE/site") == _halt()
    assert await ledger.halted("WebbPulse/other") is None
    await ledger.halt(REPO, _halt(HaltKind.UNVERIFIED, None))
    assert await ledger.halted(REPO) == _halt(HaltKind.UNVERIFIED, None)


async def test_clearing_a_halt_lets_merging_resume(ledger: MergeLedger) -> None:
    """A cleared stop is gone, and only a stopped repository reports it was."""
    await ledger.halt(REPO, _halt())
    assert await ledger.clear("webbpulse/site")
    assert await ledger.halted(REPO) is None
    assert not await ledger.clear(REPO)


async def test_the_merge_lock_lets_one_merge_run_at_a_time(ledger: MergeLedger) -> None:
    """A second holder of a repository's lock waits; another repository's does not."""
    order: list[str] = []

    async def hold(name: str, repo: str) -> None:
        """Hold a repository's lock across a yield, noting entry and exit.

        Args:
            name: Who holds it.
            repo: The repository.
        """
        async with ledger.lock(repo):
            order.append(f"{name} in")
            await anyio.lowlevel.checkpoint()
            order.append(f"{name} out")

    async with anyio.create_task_group() as group:
        group.start_soon(hold, "first", REPO)
        group.start_soon(hold, "second", "webbpulse/SITE")
        group.start_soon(hold, "other", "WebbPulse/other")
    assert order.index("first out") < order.index("second in")
    assert order.index("other in") < order.index("first out")


async def test_deferrals_and_halts_survive_reopening_the_ledger(tmp_path: Path) -> None:
    """A later ledger on the same directory reads what an earlier one wrote."""
    first = SqliteMergeLedger(tmp_path)
    await first.defer(_wait(2, 1, 3))
    await first.halt(REPO, _halt())
    first.close()
    second = SqliteMergeLedger(tmp_path)
    assert second.path == tmp_path / DATABASE_NAME
    assert await second.halted(REPO) == _halt()
    assert await second.waiting_on(REPO, 3) == [_wait(2, 1, 3)]


async def test_a_naive_deferral_time_is_refused(tmp_path: Path) -> None:
    """Deferral times are stored as UTC, so a naive one is an error."""
    ledger = SqliteMergeLedger(tmp_path)
    with pytest.raises(ValueError, match="timezone-aware"):
        await ledger.defer(_wait(2, 1, at=NOW.replace(tzinfo=None)))


def _finished(reason: WakeReason, number: int, source: str = f"github:{REPO}") -> Event:
    """Build a GitHub poller event about a pull request.

    Args:
        reason: Why the poller woke.
        number: The pull request.
        source: Where the event came from.

    Returns:
        The event.
    """
    return Event(
        event_id=f"{reason}-{number}",
        agent_id=API,
        reason=reason,
        occurred_at=NOW,
        subject="finished",
        source=source,
        pull_request=number,
    )


async def test_a_person_merging_a_blocker_wakes_the_deferred_pull_request() -> None:
    """A merge or close the poller sees releases its waits as `pr_mergeable` wakes."""
    merges = InMemoryMergeLedger()
    await merges.defer(_wait(2, 1))
    await merges.defer(_wait(4, 3, agent_id=API))
    await merges.defer(_wait(6, 5))
    woken: list[Event] = []

    async def sink(events: Sequence[Event]) -> None:
        """Keep the delivered events.

        Args:
            events: The events.
        """
        woken.extend(events)

    release = merge_release_sink(merges, sink)
    await release(
        [
            _finished(WakeReason.PR_MERGED, 1),
            _finished(WakeReason.PR_CLOSED, 3),
            _finished(WakeReason.CI_PASSED, 5),
            _finished(WakeReason.PR_MERGED, 5, source="standupless:WEB"),
        ]
    )
    assert [(event.agent_id, event.pull_request) for event in woken] == [(WEB, 2), (API, 4)]
    assert {event.reason for event in woken} == {WakeReason.PR_MERGEABLE}
    assert {event.source for event in woken} == {MERGE_WAIT_SOURCE}
    assert "#3 closed without merging" in woken[1].subject
    assert "#1 merged" in woken[0].subject
    assert [wait.number for wait in merges.waits] == [6]
    await release([_finished(WakeReason.PR_MERGED, 1)])
    assert len(woken) == 2


async def test_a_wake_the_sink_fails_to_take_stays_waiting() -> None:
    """A wait is dropped only once its wake is delivered, so a failed delivery retries."""
    merges = InMemoryMergeLedger()
    await merges.defer(_wait(2, 1))
    woken: list[Event] = []
    down = True

    async def sink(events: Sequence[Event]) -> None:
        """Fail while the queue is down, then keep the events.

        Args:
            events: The events.

        Raises:
            ConnectionError: While `down`.
        """
        if down:
            msg = "queue is down"
            raise ConnectionError(msg)
        woken.extend(events)

    release = merge_release_sink(merges, sink)
    with pytest.raises(ConnectionError):
        await release([_finished(WakeReason.PR_MERGED, 1)])
    assert [wait.number for wait in merges.waits] == [2]
    down = False
    await release([_finished(WakeReason.PR_MERGED, 1)])
    assert [event.pull_request for event in woken] == [2]
    assert merges.waits == []
