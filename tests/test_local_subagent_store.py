"""Tests for the SQLite store that keeps every SME's subagents for the local UI and status."""

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import pytest

from omnissiah.core.models import AgentId, IssueKey
from omnissiah.core.subagents import SubagentReport, SubagentStatus
from omnissiah.core.worktrees import Worktree
from omnissiah.local.subagent_launches import SubagentLaunch
from omnissiah.local.subagent_store import (
    RESTART_ERROR,
    RETENTION,
    SqliteSubagentStore,
    SubagentRecorder,
    SwarmCounts,
    SwarmState,
)
from tests.fakes import ManualClock

pytestmark = [pytest.mark.anyio, pytest.mark.component]

NOW: Final = datetime(2026, 12, 10, 12, tzinfo=UTC)
SME: Final = AgentId("project-OMNI")
REPO: Final = "WebbPulse/Omnissiah"


def _worktree(name: str) -> Worktree:
    """Build a worktree for a subagent.

    Args:
        name: The subagent's name.

    Returns:
        The worktree.
    """
    return Worktree(
        owner=SME,
        name=name,
        path=Path("/work") / name,
        branch=f"omnissiah/project-OMNI/{name}",
        base=None,
    )


def _report(name: str, status: SubagentStatus, *, error: str | None = None) -> SubagentReport:
    """Build a report with a worktree, unless the subagent is queued.

    Args:
        name: The subagent's name.
        status: Its status.
        error: Why it failed, if it did.

    Returns:
        The report.
    """
    worktree = None if status is SubagentStatus.QUEUED else _worktree(name)
    return SubagentReport(name=name, status=status, worktree=worktree, error=error)


async def test_a_subagent_is_recorded_through_its_life(tmp_path: Path) -> None:
    """Launch, status changes and the pull request all land on one row."""
    clock = ManualClock(NOW)
    store = SqliteSubagentStore(tmp_path, clock=clock)
    recorder = SubagentRecorder(store, SME, REPO)
    try:
        await store.launched(
            SME,
            REPO,
            "fix-login",
            SubagentLaunch(issue=IssueKey("OMNI-7"), origins=("ask-1",), parents=("del-1",)),
        )
        await recorder.changed(_report("fix-login", SubagentStatus.QUEUED))
        clock.advance(timedelta(minutes=1))
        await recorder.changed(_report("fix-login", SubagentStatus.RUNNING))
        await recorder.linked("fix-login", 12, "https://github.com/WebbPulse/Omnissiah/pull/12")
        clock.advance(timedelta(minutes=1))
        await recorder.changed(_report("fix-login", SubagentStatus.DONE))
        (stored,) = await store.subagents()
    finally:
        store.close()
    assert (stored.agent_id, stored.repo, stored.name) == (SME, REPO, "fix-login")
    assert stored.status is SubagentStatus.DONE
    assert stored.state is SwarmState.FINISHED
    assert stored.branch == "omnissiah/project-OMNI/fix-login"
    assert stored.issue == "OMNI-7"
    assert (stored.origins, stored.parents) == (("ask-1",), ("del-1",))
    assert stored.pull_request == 12
    assert stored.pull_request_url == "https://github.com/WebbPulse/Omnissiah/pull/12"
    assert stored.spawned_at == NOW
    assert stored.finished_at == NOW + timedelta(minutes=2)


async def test_a_subagent_spawned_again_under_a_finished_name_starts_over(tmp_path: Path) -> None:
    """A new run under a finished subagent's name drops its old pull request and finish."""
    clock = ManualClock(NOW)
    store = SqliteSubagentStore(tmp_path, clock=clock)
    try:
        await store.changed(SME, REPO, _report("docs", SubagentStatus.RUNNING))
        await store.linked(SME, REPO, "docs", 3, "https://example.test/3")
        await store.changed(SME, REPO, _report("docs", SubagentStatus.FAILED, error="boom"))
        clock.advance(timedelta(hours=1))
        await store.changed(SME, REPO, _report("docs", SubagentStatus.QUEUED))
        (stored,) = await store.subagents()
    finally:
        store.close()
    assert stored.status is SubagentStatus.QUEUED
    assert (stored.pull_request, stored.pull_request_url, stored.error) == (None, None, None)
    assert stored.spawned_at == NOW + timedelta(hours=1)
    assert stored.finished_at is None


async def test_recover_fails_the_unfinished_and_prunes_the_old(tmp_path: Path) -> None:
    """After a restart, unfinished subagents read as failed and old finished ones go."""
    clock = ManualClock(NOW)
    store = SqliteSubagentStore(tmp_path, clock=clock)
    try:
        await store.changed(SME, REPO, _report("old", SubagentStatus.DONE))
        clock.advance(RETENTION + timedelta(days=1))
        await store.changed(SME, REPO, _report("recent", SubagentStatus.STOPPED))
        await store.changed(SME, REPO, _report("orphan", SubagentStatus.RUNNING))
        await store.recover()
        stored = {subagent.name: subagent for subagent in await store.subagents()}
    finally:
        store.close()
    assert set(stored) == {"recent", "orphan"}
    assert stored["recent"].status is SubagentStatus.STOPPED
    assert stored["orphan"].status is SubagentStatus.FAILED
    assert stored["orphan"].error == RESTART_ERROR
    assert stored["orphan"].finished_at == clock.now


async def test_another_process_reads_what_the_store_wrote(tmp_path: Path) -> None:
    """A second store over the same directory sees the rows, as `omnissiah status` does."""
    writer = SqliteSubagentStore(tmp_path, clock=ManualClock(NOW))
    reader = SqliteSubagentStore(tmp_path)
    try:
        await writer.changed(SME, REPO, _report("a", SubagentStatus.VERIFYING))
        names = [subagent.name for subagent in await reader.subagents()]
    finally:
        reader.close()
        writer.close()
    assert names == ["a"]


async def test_swarm_counts_fold_statuses_into_states(tmp_path: Path) -> None:
    """Each status counts under one of queued, running, finished and failed."""
    store = SqliteSubagentStore(tmp_path, clock=ManualClock(NOW))
    try:
        for index, status in enumerate(SubagentStatus):
            await store.changed(SME, REPO, _report(f"s-{index}", status))
        counts = SwarmCounts.of(await store.subagents())
    finally:
        store.close()
    assert counts == SwarmCounts(queued=1, running=2, finished=2, failed=2)
    assert counts.total == len(SubagentStatus)


async def test_a_subagents_cost_is_kept_and_never_goes_back(tmp_path: Path) -> None:
    """Each change records the session's cost so far, and a respawn starts it over."""
    clock = ManualClock(NOW)
    store = SqliteSubagentStore(tmp_path, clock=clock)
    try:
        running = _report("fix", SubagentStatus.RUNNING)
        await store.changed(SME, REPO, replace(running, cost_micro_usd=250_000))
        await store.changed(SME, REPO, replace(running, cost_micro_usd=1_250_000))
        done = _report("fix", SubagentStatus.DONE)
        await store.changed(SME, REPO, done)
        (finished,) = await store.subagents()
        clock.advance(timedelta(minutes=5))
        await store.changed(SME, REPO, _report("fix", SubagentStatus.QUEUED))
        (respawned,) = await store.subagents()
    finally:
        store.close()
    assert finished.cost_micro_usd == 1_250_000
    assert respawned.cost_micro_usd == 0


async def test_a_store_from_before_costs_gains_the_column(tmp_path: Path) -> None:
    """Opening a database written before costs were kept adds the column, reading zero."""
    legacy = sqlite3.connect(tmp_path / "subagents.sqlite3")
    try:
        legacy.executescript(
            """
            CREATE TABLE subagents (
                agent_id TEXT NOT NULL, repo_key TEXT NOT NULL, repo TEXT NOT NULL,
                name TEXT NOT NULL, status TEXT NOT NULL, branch TEXT, issue TEXT,
                origins TEXT NOT NULL DEFAULT '[]', parents TEXT NOT NULL DEFAULT '[]',
                pull_request INTEGER, pull_request_url TEXT, error TEXT,
                spawned_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, finished_at INTEGER,
                PRIMARY KEY (agent_id, repo_key, name)
            ) STRICT;
            INSERT INTO subagents (agent_id, repo_key, repo, name, status, spawned_at, updated_at)
            VALUES ('project-OMNI', 'webbpulse/omnissiah', 'WebbPulse/Omnissiah', 'old',
                'running', 0, 0);
            """
        )
    finally:
        legacy.close()
    store = SqliteSubagentStore(tmp_path, clock=ManualClock(NOW))
    try:
        (stored,) = await store.subagents()
    finally:
        store.close()
    assert (stored.name, stored.cost_micro_usd) == ("old", 0)
