"""Tests for `SubagentPool` over the scripted launcher and the in-memory worktree backend."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from omnissiah.core import AgentId
from omnissiah.core.manifest import VerificationCheck
from omnissiah.core.subagents import (
    BUDGET_NUDGE,
    FAILED_TURN,
    SubagentExistsError,
    SubagentFinishedError,
    SubagentLauncher,
    SubagentObserver,
    SubagentPool,
    SubagentReply,
    SubagentReport,
    SubagentSpec,
    SubagentStatus,
    UnknownSubagentError,
    WorktreeSnapshots,
    describe_failure,
    with_branch,
)
from omnissiah.core.verification import CheckStatus
from omnissiah.core.worktrees import WorktreeManager, WorktreeOutcome
from tests.fakes import (
    BASE_SHA,
    InMemoryWorktreeBackend,
    ScriptedSubagentLauncher,
    ScriptedVerifier,
    StaticSnapshots,
)

pytestmark = [pytest.mark.anyio, pytest.mark.component]

ROOT = Path("/work/worktrees")
SME = AgentId("project-1")
LINT = VerificationCheck(name="lint", command=("ruff", "check"))
TESTS = VerificationCheck(name="tests", command=("pytest",))


class BoomError(Exception):
    """Raised by a test to stand in for a crashing subagent."""


class RecordingObserver:
    """A `SubagentObserver` that keeps what it hears."""

    def __init__(self, *, fail: bool = False) -> None:
        """Start with nothing heard.

        Args:
            fail: Whether each call raises after recording.
        """
        self.reports: list[SubagentReport] = []
        self.links: list[tuple[str, int, str]] = []
        self._fail = fail

    async def changed(self, report: SubagentReport) -> None:
        """Keep a report.

        Args:
            report: The report.

        Raises:
            BoomError: When told to fail.
        """
        self.reports.append(report)
        if self._fail:
            raise BoomError

    async def linked(self, name: str, number: int, url: str) -> None:
        """Keep a pull request link.

        Args:
            name: The subagent's name.
            number: The pull request's number.
            url: Its web address.

        Raises:
            BoomError: When told to fail.
        """
        self.links.append((name, number, url))
        if self._fail:
            raise BoomError


async def _settle() -> None:
    """Let every runnable task run until all of them are blocked."""
    for _ in range(50):
        await asyncio.sleep(0)


def _backend() -> InMemoryWorktreeBackend:
    """Build an empty worktree backend.

    Returns:
        The backend.
    """
    return InMemoryWorktreeBackend(Path("/work/clone"))


def _pool(  # noqa: PLR0913
    backend: InMemoryWorktreeBackend,
    launcher: ScriptedSubagentLauncher,
    *,
    limit: int = 4,
    verifier: ScriptedVerifier | None = None,
    snapshots: StaticSnapshots | None = None,
    finished: list[SubagentReport] | None = None,
) -> SubagentPool:
    """Build a pool over the fakes.

    Args:
        backend: The worktree backend.
        launcher: The scripted launcher.
        limit: How many subagents may run at once.
        verifier: The verifier, if gates should run.
        snapshots: The worktree snapshots, given with the verifier.
        finished: Collects each finished subagent's report.

    Returns:
        The pool.
    """

    async def record(report: SubagentReport) -> None:
        """Collect a finished report.

        Args:
            report: The report.
        """
        if finished is not None:
            finished.append(report)

    manager = WorktreeManager(backend, root=ROOT, owner=SME)
    return SubagentPool(
        manager, launcher, verifier=verifier, snapshots=snapshots, limit=limit, on_finished=record
    )


def test_fakes_satisfy_the_protocols() -> None:
    """Pyright checks the fakes against the subagent Protocols through these annotations."""
    launcher: SubagentLauncher = ScriptedSubagentLauncher()
    heads: WorktreeSnapshots = StaticSnapshots()
    observer: SubagentObserver = RecordingObserver()
    assert launcher is not None
    assert heads is not None
    assert observer is not None


async def test_each_subagent_works_in_its_own_worktree_and_branch() -> None:
    """N spawned subagents each get their own worktree and branch, and finish done."""
    backend = _backend()
    launcher = ScriptedSubagentLauncher()
    pool = _pool(backend, launcher)

    for name in ("omni-1", "omni-2", "omni-3"):
        pool.spawn(SubagentSpec(name=name, prompt=f"work {name}", base="staging"))
    reports = [await pool.wait(name) for name in ("omni-1", "omni-2", "omni-3")]

    assert [report.status for report in reports] == [SubagentStatus.DONE] * 3
    paths = {report.worktree.path for report in reports if report.worktree is not None}
    assert paths == {ROOT / "project-1" / name for name in ("omni-1", "omni-2", "omni-3")}
    assert set(backend.worktrees.values()) == {
        f"omnissiah/project-1/{name}" for name in ("omni-1", "omni-2", "omni-3")
    }
    assert [worktree.path for _, worktree in launcher.launched] == [
        ROOT / "project-1" / name for name in ("omni-1", "omni-2", "omni-3")
    ]
    assert launcher.sessions["omni-2"].messages == ["work omni-2"]
    assert reports[1].reply == "done: work omni-2"
    assert all(session.stopped for session in launcher.sessions.values())


async def test_the_limit_caps_how_many_run_at_once() -> None:
    """With a limit of 2, the rest queue until a slot frees up."""
    backend = _backend()
    launcher = ScriptedSubagentLauncher(hold=True)
    pool = _pool(backend, launcher, limit=2)
    names = [f"omni-{index}" for index in range(5)]

    for name in names:
        pool.spawn(SubagentSpec(name=name, prompt=name))
    await _settle()

    statuses = [pool.report(name).status for name in names]
    assert statuses.count(SubagentStatus.RUNNING) == 2
    assert statuses.count(SubagentStatus.QUEUED) == 3
    assert len(backend.worktrees) == 2

    while launcher.running:
        for session in launcher.sessions.values():
            session.proceed()
        await _settle()

    assert [pool.report(name).status for name in names] == [SubagentStatus.DONE] * 5
    assert launcher.peak == 2
    assert pool.limit == 2


async def test_a_queued_subagent_starts_when_a_slot_frees_and_wakes_its_sme() -> None:
    """A subagent queued behind a full pool runs once the slot frees, and reports when done."""
    backend = _backend()
    launcher = ScriptedSubagentLauncher(hold=True)
    finished: list[SubagentReport] = []
    pool = _pool(backend, launcher, limit=1, finished=finished)
    pool.spawn(SubagentSpec(name="omni-1", prompt="first"))
    queued = pool.spawn(SubagentSpec(name="omni-2", prompt="second"))
    await _settle()

    assert queued.status is SubagentStatus.QUEUED
    assert pool.report("omni-2").status is SubagentStatus.QUEUED
    assert "omni-2" not in launcher.sessions

    launcher.sessions["omni-1"].proceed()
    await _settle()

    assert pool.report("omni-2").status is SubagentStatus.RUNNING
    assert ROOT / "project-1" / "omni-2" in backend.worktrees

    launcher.sessions["omni-2"].proceed()
    await pool.wait("omni-2")

    assert [(report.name, report.status) for report in finished] == [
        ("omni-1", SubagentStatus.DONE),
        ("omni-2", SubagentStatus.DONE),
    ]


async def test_idle_waits_for_queued_and_running_subagents() -> None:
    """Busy counts every unfinished subagent, and idle returns only once all have finished."""
    launcher = ScriptedSubagentLauncher(hold=True)
    pool = _pool(_backend(), launcher, limit=1)
    pool.spawn(SubagentSpec(name="omni-1", prompt="first"))
    pool.spawn(SubagentSpec(name="omni-2", prompt="second"))
    await _settle()
    idle = asyncio.create_task(pool.idle())
    await _settle()

    assert pool.busy == 2
    assert not idle.done()

    launcher.sessions["omni-1"].proceed()
    await _settle()

    assert pool.busy == 1
    assert not idle.done()

    launcher.sessions["omni-2"].proceed()
    await idle

    assert pool.busy == 0


async def test_idle_returns_at_once_for_an_empty_pool() -> None:
    """A pool with nothing unfinished is idle straight away."""
    pool = _pool(_backend(), ScriptedSubagentLauncher())

    await pool.idle()

    assert pool.busy == 0


async def test_a_running_subagent_answers_a_message() -> None:
    """A message sent mid-run reaches the subagent, and its answer is the result."""
    launcher = ScriptedSubagentLauncher(hold=True)
    pool = _pool(_backend(), launcher)
    pool.spawn(SubagentSpec(name="omni-1", prompt="start"))
    await _settle()

    running = await pool.message("omni-1", "also update the changelog")
    launcher.sessions["omni-1"].proceed()
    report = await pool.wait("omni-1")

    assert running.status is SubagentStatus.RUNNING
    assert launcher.sessions["omni-1"].messages == ["start", "also update the changelog"]
    assert report.status is SubagentStatus.DONE
    assert report.reply == "done: also update the changelog"


async def test_a_queued_subagent_gets_its_messages_once_it_starts() -> None:
    """A message to a queued subagent is held and delivered after its prompt."""
    launcher = ScriptedSubagentLauncher(hold=True)
    pool = _pool(_backend(), launcher, limit=1)
    pool.spawn(SubagentSpec(name="omni-1", prompt="first"))
    pool.spawn(SubagentSpec(name="omni-2", prompt="second"))
    await _settle()

    queued = await pool.message("omni-2", "use staging")
    launcher.sessions["omni-1"].proceed()
    await _settle()
    launcher.sessions["omni-2"].proceed()
    report = await pool.wait("omni-2")

    assert queued.status is SubagentStatus.QUEUED
    assert queued.worktree is None
    assert launcher.sessions["omni-2"].messages == ["second", "use staging"]
    assert report.reply == "done: use staging"


async def test_a_subagent_that_fails_to_launch_abandons_its_worktree() -> None:
    """A launch crash fails the subagent, removes its worktree and keeps its branch."""
    backend = _backend()
    finished: list[SubagentReport] = []
    launcher = ScriptedSubagentLauncher(failures={"omni-1": BoomError("no cli")})
    pool = _pool(backend, launcher, finished=finished)

    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    report = await pool.wait("omni-1")

    assert report.status is SubagentStatus.FAILED
    assert report.error == "BoomError: no cli"
    assert backend.worktrees == {}
    assert "omnissiah/project-1/omni-1" in backend.branches
    assert finished == [report]


async def test_a_subagent_that_crashes_mid_run_is_stopped_and_abandoned() -> None:
    """A crash while running stops the session and abandons the worktree."""
    backend = _backend()
    launcher = ScriptedSubagentLauncher({"omni-1": [BoomError("lost the cli")]})
    pool = _pool(backend, launcher)

    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    report = await pool.wait("omni-1")

    assert report.status is SubagentStatus.FAILED
    assert launcher.sessions["omni-1"].stopped
    assert backend.worktrees == {}


async def test_a_subagent_whose_turn_errs_fails() -> None:
    """A reply marked failed fails the subagent and abandons its worktree."""
    backend = _backend()
    launcher = ScriptedSubagentLauncher({"omni-1": [SubagentReply("rate limited", failed=True)]})
    pool = _pool(backend, launcher)

    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    report = await pool.wait("omni-1")

    assert report.status is SubagentStatus.FAILED
    assert report.reply == "rate limited"
    assert report.error == FAILED_TURN
    assert backend.worktrees == {}


async def test_passing_gates_make_the_subagent_done() -> None:
    """The pool commits the worktree, then runs the checks at that commit."""
    backend = _backend()
    verifier = ScriptedVerifier()
    heads = StaticSnapshots()
    heads.shas[ROOT / "project-1" / "omni-1"] = "a" * 40
    pool = _pool(backend, ScriptedSubagentLauncher(), verifier=verifier, snapshots=heads)

    pool.spawn(SubagentSpec(name="omni-1", prompt="go", checks=(LINT, TESTS)))
    report = await pool.wait("omni-1")

    assert report.status is SubagentStatus.DONE
    assert heads.messages == [(ROOT / "project-1" / "omni-1", "omni-1: subagent work")]
    assert verifier.calls == [((LINT, TESTS), ROOT / "project-1" / "omni-1", "a" * 40)]
    assert report.decision is not None
    assert report.decision.allowed
    assert report.verification is not None
    assert report.verification.sha == "a" * 40
    assert ROOT / "project-1" / "omni-1" in backend.worktrees


async def test_failing_gates_go_back_to_the_subagent_to_fix() -> None:
    """A closed gate sends the evidence back, and a fixed commit then passes."""
    verifier = ScriptedVerifier({"tests": CheckStatus.FAILED})
    heads = StaticSnapshots()
    launcher = ScriptedSubagentLauncher(hold=True)
    pool = _pool(_backend(), launcher, verifier=verifier, snapshots=heads)
    pool.spawn(SubagentSpec(name="omni-1", prompt="go", checks=(LINT, TESTS)))
    await _settle()

    launcher.sessions["omni-1"].proceed()
    await _settle()
    retrying = pool.report("omni-1")
    feedback = launcher.sessions["omni-1"].messages[-1]
    verifier.statuses.clear()
    heads.shas[ROOT / "project-1" / "omni-1"] = "b" * 40
    launcher.sessions["omni-1"].proceed()
    report = await pool.wait("omni-1")

    assert retrying.status is SubagentStatus.RUNNING
    assert retrying.decision is not None
    assert not retrying.decision.allowed
    assert "does not pass its verification gates" in feedback
    assert "tests" in feedback
    assert report.status is SubagentStatus.DONE
    assert [call[2] for call in verifier.calls] == [BASE_SHA, "b" * 40]


async def test_gates_that_stay_closed_leave_the_subagent_unverified() -> None:
    """After its fix attempts run out, the subagent is unverified and its worktree goes."""
    backend = _backend()
    verifier = ScriptedVerifier({"lint": CheckStatus.FAILED})
    launcher = ScriptedSubagentLauncher()
    pool = _pool(backend, launcher, verifier=verifier, snapshots=StaticSnapshots())

    pool.spawn(SubagentSpec(name="omni-1", prompt="go", checks=(LINT,)))
    report = await pool.wait("omni-1")

    assert report.status is SubagentStatus.UNVERIFIED
    assert len(verifier.calls) == 3
    assert launcher.sessions["omni-1"].waits == 3
    assert backend.worktrees == {}
    assert "omnissiah/project-1/omni-1" in backend.branches


async def test_checks_without_a_verifier_never_pass() -> None:
    """A spec with checks cannot be done by a pool that has no verifier."""
    pool = _pool(_backend(), ScriptedSubagentLauncher())

    pool.spawn(SubagentSpec(name="omni-1", prompt="go", checks=(LINT,)))
    report = await pool.wait("omni-1")

    assert report.status is SubagentStatus.UNVERIFIED


async def test_stopping_a_subagent_abandons_its_worktree() -> None:
    """A stopped subagent's session stops and its worktree is removed."""
    backend = _backend()
    finished: list[SubagentReport] = []
    launcher = ScriptedSubagentLauncher(hold=True)
    pool = _pool(backend, launcher, finished=finished)
    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    await _settle()

    report = await pool.stop("omni-1")

    assert report.status is SubagentStatus.STOPPED
    assert launcher.sessions["omni-1"].stopped
    assert backend.worktrees == {}
    assert finished == [report]
    assert (await pool.stop("omni-1")).status is SubagentStatus.STOPPED


async def test_stopping_a_queued_subagent_never_launches_it() -> None:
    """A queued subagent that is stopped never gets a worktree."""
    launcher = ScriptedSubagentLauncher(hold=True)
    pool = _pool(_backend(), launcher, limit=1)
    pool.spawn(SubagentSpec(name="omni-1", prompt="first"))
    pool.spawn(SubagentSpec(name="omni-2", prompt="second"))
    await _settle()

    report = await pool.stop("omni-2")
    await pool.close()

    assert report.status is SubagentStatus.STOPPED
    assert report.worktree is None
    assert "omni-2" not in launcher.sessions
    assert pool.report("omni-1").status is SubagentStatus.STOPPED


async def test_releasing_a_merged_subagent_deletes_its_worktree_and_branch() -> None:
    """Once its pull request merges, a done subagent's worktree and branch both go."""
    backend = _backend()
    pool = _pool(backend, ScriptedSubagentLauncher())
    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    await pool.wait("omni-1")

    name = pool.find_branch("omnissiah/project-1/omni-1")
    assert name == "omni-1"
    report = await pool.release(name, WorktreeOutcome.MERGED)

    assert report.status is SubagentStatus.DONE
    assert backend.worktrees == {}
    assert backend.branches == {}
    assert pool.reports == ()
    assert pool.find_branch("omnissiah/project-1/omni-1") is None


async def test_releasing_a_failed_subagent_only_forgets_it() -> None:
    """A subagent whose worktree is already gone is forgotten, and its name freed."""
    backend = _backend()
    launcher = ScriptedSubagentLauncher(failures={"omni-1": BoomError("no cli")})
    pool = _pool(backend, launcher)
    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    await pool.wait("omni-1")

    await pool.release("omni-1", WorktreeOutcome.ABANDONED)

    assert pool.reports == ()
    assert "omnissiah/project-1/omni-1" in backend.branches


async def test_a_running_subagent_cannot_be_released() -> None:
    """Releasing a subagent that is still working is refused."""
    launcher = ScriptedSubagentLauncher(hold=True)
    pool = _pool(_backend(), launcher)
    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    await _settle()

    with pytest.raises(SubagentFinishedError):
        await pool.release("omni-1", WorktreeOutcome.MERGED)
    await pool.close()


async def test_start_sweeps_the_previous_runs_worktrees() -> None:
    """Starting the pool removes the worktrees a crashed run left behind."""
    backend = _backend()
    crashed = WorktreeManager(backend, root=ROOT, owner=SME)
    left = await crashed.create("omni-1")
    pool = _pool(backend, ScriptedSubagentLauncher())

    swept = await pool.start()

    assert swept == (left.path,)
    assert backend.worktrees == {}


async def test_a_finished_subagent_cannot_be_messaged() -> None:
    """Messaging a finished subagent is refused, pointing at spawning a new one."""
    pool = _pool(_backend(), ScriptedSubagentLauncher())
    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    await pool.wait("omni-1")

    with pytest.raises(SubagentFinishedError, match="spawn a new one"):
        await pool.message("omni-1", "one more thing")


async def test_spawn_refuses_bad_and_duplicate_names() -> None:
    """A malformed or already-held name is refused before anything starts."""
    launcher = ScriptedSubagentLauncher(hold=True)
    pool = _pool(_backend(), launcher)
    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))

    with pytest.raises(SubagentExistsError):
        pool.spawn(SubagentSpec(name="omni-1", prompt="again"))
    with pytest.raises(ValueError, match="invalid worktree name"):
        pool.spawn(SubagentSpec(name="Omni_1", prompt="go"))
    with pytest.raises(UnknownSubagentError):
        pool.report("omni-9")
    await pool.close()


async def test_spawn_refuses_the_name_of_a_queued_subagent() -> None:
    """A subagent still waiting for a slot holds its name."""
    launcher = ScriptedSubagentLauncher(hold=True)
    pool = _pool(_backend(), launcher, limit=1)
    pool.spawn(SubagentSpec(name="omni-1", prompt="first"))
    pool.spawn(SubagentSpec(name="omni-2", prompt="second"))
    await _settle()

    with pytest.raises(SubagentExistsError, match="queued"):
        pool.spawn(SubagentSpec(name="omni-2", prompt="again"))
    await pool.close()


async def test_a_failed_subagents_name_continues_its_branch() -> None:
    """Spawning a failed subagent's name again continues the branch its work was kept on."""
    backend = _backend()
    heads = StaticSnapshots()
    launcher = ScriptedSubagentLauncher({"omni-1": [STALLED]})
    pool = _pool(backend, launcher, verifier=ScriptedVerifier(), snapshots=heads)
    pool.spawn(SubagentSpec(name="omni-1", prompt="go", base="staging"))
    failed = await pool.wait("omni-1")
    launcher.replies.clear()

    queued = pool.spawn(SubagentSpec(name="omni-1", prompt="continue", base="main"))
    report = await pool.wait("omni-1")

    assert failed.status is SubagentStatus.FAILED
    assert queued.status is SubagentStatus.QUEUED
    assert report.status is SubagentStatus.DONE
    assert report.reply == "done: continue"
    assert report.error is None
    assert backend.branches == {BRANCH: "staging"}
    assert backend.worktrees == {WORKTREE: BRANCH}
    assert [worktree.branch for _, worktree in launcher.launched] == [BRANCH, BRANCH]
    assert [subagent.name for subagent in pool.reports] == ["omni-1"]


@pytest.mark.parametrize("finish", ["stop", "unverified"])
async def test_a_stopped_or_unverified_subagents_name_can_be_reused(finish: str) -> None:
    """Any finished status frees the name for a new subagent on the same branch."""
    backend = _backend()
    verifier = ScriptedVerifier({"lint": CheckStatus.FAILED})
    launcher = ScriptedSubagentLauncher(hold=finish == "stop")
    pool = _pool(backend, launcher, verifier=verifier, snapshots=StaticSnapshots())
    pool.spawn(SubagentSpec(name="omni-1", prompt="go", checks=(LINT,)))
    if finish == "stop":
        await _settle()
        first = await pool.stop("omni-1")
    else:
        first = await pool.wait("omni-1")
    launcher.hold = False
    verifier.statuses.clear()

    pool.spawn(SubagentSpec(name="omni-1", prompt="again", checks=(LINT,)))
    report = await pool.wait("omni-1")

    assert first.finished
    assert report.status is SubagentStatus.DONE
    assert backend.worktrees == {WORKTREE: BRANCH}


async def test_a_done_subagents_worktree_is_taken_over_by_its_successor() -> None:
    """A done subagent's kept worktree is reused as it is, not created again."""
    backend = _backend()
    launcher = ScriptedSubagentLauncher()
    pool = _pool(backend, launcher)
    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    first = await pool.wait("omni-1")

    pool.spawn(SubagentSpec(name="omni-1", prompt="address the review"))
    second = await pool.wait("omni-1")

    assert first.worktree is not None
    assert second.worktree == first.worktree
    assert launcher.launched[1][1] == first.worktree
    assert second.reply == "done: address the review"
    assert backend.worktrees == {WORKTREE: BRANCH}
    assert pool.find_branch(BRANCH) == "omni-1"


async def test_a_successor_that_crashes_abandons_the_taken_over_worktree() -> None:
    """A successor's crash abandons the worktree it took over, keeping the branch."""
    backend = _backend()
    launcher = ScriptedSubagentLauncher()
    pool = _pool(backend, launcher)
    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    await pool.wait("omni-1")
    launcher.failures["omni-1"] = BoomError("no cli")

    pool.spawn(SubagentSpec(name="omni-1", prompt="again"))
    report = await pool.wait("omni-1")

    assert report.status is SubagentStatus.FAILED
    assert backend.worktrees == {}
    assert BRANCH in backend.branches


@pytest.mark.parametrize(
    ("limit", "attempts", "with_heads", "message"),
    [
        (0, 2, False, "at least 1"),
        (1, -1, False, "must not be negative"),
        (1, 2, True, "both verifier and snapshots"),
    ],
)
def test_the_pool_refuses_a_bad_configuration(
    limit: int, attempts: int, *, with_heads: bool, message: str
) -> None:
    """A limit below one, negative attempts or a head reader alone are refused."""
    manager = WorktreeManager(_backend(), root=ROOT, owner=SME)
    with pytest.raises(ValueError, match=message):
        SubagentPool(
            manager,
            ScriptedSubagentLauncher(),
            snapshots=StaticSnapshots() if with_heads else None,
            limit=limit,
            verify_attempts=attempts,
        )


async def test_the_observer_hears_each_change_and_pull_request() -> None:
    """The observer hears a subagent queue, start in its worktree, finish and open a PR."""
    observer = RecordingObserver()
    manager = WorktreeManager(_backend(), root=ROOT, owner=SME)
    pool = SubagentPool(manager, ScriptedSubagentLauncher(), observer=observer)

    pool.spawn(SubagentSpec(name="omni-1", prompt="work"))
    report = await pool.wait("omni-1")
    assert report.worktree is not None
    linked = await pool.link_pull_request(report.worktree.branch, 9, "https://example.test/9")
    missing = await pool.link_pull_request("no-such-branch", 10, "https://example.test/10")

    statuses = [heard.status for heard in observer.reports]
    assert statuses[0] is SubagentStatus.QUEUED
    assert observer.reports[0].worktree is None
    assert any(
        heard.status is SubagentStatus.RUNNING and heard.worktree is not None
        for heard in observer.reports
    )
    assert statuses[-1] is SubagentStatus.DONE
    assert (linked, missing) == ("omni-1", None)
    assert observer.links == [("omni-1", 9, "https://example.test/9")]


async def test_a_failing_observer_never_stops_a_subagent() -> None:
    """What the observer raises is logged, and the subagent still finishes."""
    observer = RecordingObserver(fail=True)
    manager = WorktreeManager(_backend(), root=ROOT, owner=SME)
    pool = SubagentPool(manager, ScriptedSubagentLauncher(), observer=observer)

    pool.spawn(SubagentSpec(name="omni-1", prompt="work"))
    report = await pool.wait("omni-1")
    assert report.status is SubagentStatus.DONE
    assert report.worktree is not None
    assert await pool.link_pull_request(report.worktree.branch, 9, "u") == "omni-1"
    assert observer.reports


BRANCH = "omnissiah/project-1/omni-1"
WORKTREE = ROOT / "project-1" / "omni-1"
STALLED = SubagentReply(
    "looking",
    failed=True,
    stop_reason="stalled",
    errors=("repeated Read 5\N{MULTIPLICATION SIGN}", 'last calls: Read {"file_path": "a.py"}'),
)


def _capped(errors: tuple[str, ...] = ("spent $2.00",)) -> SubagentReply:
    """Build a reply whose turn stopped at its budget cap.

    Args:
        errors: What the result reported.

    Returns:
        The reply.
    """
    return SubagentReply("capped", failed=True, stop_reason="error_max_budget_usd", errors=errors)


class FailingSnapshots(StaticSnapshots):
    """Snapshots whose every commit fails."""

    async def snapshot(self, worktree: Path, message: str) -> str:
        """Fail to commit.

        Args:
            worktree: The worktree.
            message: The commit message.

        Raises:
            BoomError: Always.
        """
        self.messages.append((worktree, message))
        raise BoomError


async def test_a_budget_capped_subagent_is_nudged_then_done() -> None:
    """A budget cap is answered with a nudge to continue, and the subagent then finishes."""
    backend = _backend()
    launcher = ScriptedSubagentLauncher({"omni-1": [_capped()]})
    pool = _pool(backend, launcher, verifier=ScriptedVerifier(), snapshots=StaticSnapshots())

    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    report = await pool.wait("omni-1")

    assert report.status is SubagentStatus.DONE
    assert launcher.sessions["omni-1"].messages == ["go", BUDGET_NUDGE]
    assert report.error is None
    assert WORKTREE in backend.worktrees


async def test_the_budget_nudge_gives_up_after_two() -> None:
    """A third budget cap fails the subagent, keeping its work on its branch."""
    backend = _backend()
    heads = StaticSnapshots()
    launcher = ScriptedSubagentLauncher({"omni-1": [_capped(), _capped(), _capped()]})
    pool = _pool(backend, launcher, verifier=ScriptedVerifier(), snapshots=heads)

    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    report = await pool.wait("omni-1")

    assert report.status is SubagentStatus.FAILED
    assert launcher.sessions["omni-1"].messages == ["go", BUDGET_NUDGE, BUDGET_NUDGE]
    expected = f"stopped: error_max_budget_usd (spent $2.00); work kept on branch {BRANCH}"
    assert report.error == expected
    assert heads.messages == [(WORKTREE, "omni-1: work in progress (failed)")]
    assert backend.worktrees == {}
    assert BRANCH in backend.branches


async def test_a_stalled_subagent_keeps_its_branch_and_reports_the_stall() -> None:
    """A stall fails the subagent at once, commits its work and names the stall and branch."""
    backend = _backend()
    heads = StaticSnapshots()
    launcher = ScriptedSubagentLauncher({"omni-1": [STALLED]})
    pool = _pool(backend, launcher, verifier=ScriptedVerifier(), snapshots=heads)

    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    report = await pool.wait("omni-1")

    assert report.status is SubagentStatus.FAILED
    assert launcher.sessions["omni-1"].messages == ["go"]
    assert report.error == (
        "stalled: repeated Read 5\N{MULTIPLICATION SIGN}; "
        'last calls: Read {"file_path": "a.py"}; '
        f"work kept on branch {BRANCH}"
    )
    assert heads.messages == [(WORKTREE, "omni-1: work in progress (failed)")]
    assert backend.worktrees == {}
    assert BRANCH in backend.branches


async def test_a_crashed_subagent_has_its_work_committed() -> None:
    """A crash mid-run commits the work before the worktree goes, and names the branch."""
    backend = _backend()
    heads = StaticSnapshots()
    launcher = ScriptedSubagentLauncher({"omni-1": [BoomError("lost the cli")]})
    pool = _pool(backend, launcher, verifier=ScriptedVerifier(), snapshots=heads)

    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    report = await pool.wait("omni-1")

    assert report.status is SubagentStatus.FAILED
    assert report.error == f"BoomError: lost the cli; work kept on branch {BRANCH}"
    assert heads.messages == [(WORKTREE, "omni-1: work in progress (interrupted)")]
    assert backend.worktrees == {}
    assert BRANCH in backend.branches


async def test_a_stopped_subagent_has_its_work_committed() -> None:
    """Stopping a subagent commits its work and names the branch it was kept on."""
    backend = _backend()
    heads = StaticSnapshots()
    launcher = ScriptedSubagentLauncher(hold=True)
    pool = _pool(backend, launcher, verifier=ScriptedVerifier(), snapshots=heads)
    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    await _settle()

    report = await pool.stop("omni-1")

    assert report.status is SubagentStatus.STOPPED
    assert report.error == f"work kept on branch {BRANCH}"
    assert heads.messages == [(WORKTREE, "omni-1: work in progress (interrupted)")]
    assert BRANCH in backend.branches


async def test_an_unverified_subagent_has_its_work_committed() -> None:
    """An unverified subagent's last work is committed and its branch named."""
    heads = StaticSnapshots()
    verifier = ScriptedVerifier({"lint": CheckStatus.FAILED})
    pool = _pool(_backend(), ScriptedSubagentLauncher(), verifier=verifier, snapshots=heads)

    pool.spawn(SubagentSpec(name="omni-1", prompt="go", checks=(LINT,)))
    report = await pool.wait("omni-1")

    assert report.status is SubagentStatus.UNVERIFIED
    assert report.error == f"work kept on branch {BRANCH}"
    assert heads.messages[-1] == (WORKTREE, "omni-1: work in progress (unverified)")


async def test_a_failed_commit_never_hides_why_the_subagent_failed() -> None:
    """When the work cannot be committed, the error names the cause and no branch."""
    heads = FailingSnapshots()
    launcher = ScriptedSubagentLauncher({"omni-1": [STALLED]})
    pool = _pool(_backend(), launcher, verifier=ScriptedVerifier(), snapshots=heads)

    pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    report = await pool.wait("omni-1")

    assert report.status is SubagentStatus.FAILED
    assert report.error is not None
    assert report.error.startswith("stalled: repeated Read")
    assert "work kept" not in report.error
    assert len(heads.messages) == 1


@pytest.mark.parametrize(
    ("stop_reason", "errors", "expected"),
    [
        (None, (), FAILED_TURN),
        ("error_max_turns", (), "stopped: error_max_turns"),
        ("error_during_execution", ("a", "b"), "stopped: error_during_execution (a; b)"),
        ("stalled", (), "stalled"),
    ],
)
def test_describe_failure_names_the_stop_reason(
    stop_reason: str | None, errors: tuple[str, ...], expected: str
) -> None:
    """Each kind of stop is described from its reason and errors."""
    reply = SubagentReply("", failed=True, stop_reason=stop_reason, errors=errors)

    assert describe_failure(reply) == expected


def test_describe_failure_is_bounded() -> None:
    """A long list of errors is cut to the error limit."""
    reply = SubagentReply("", failed=True, stop_reason="stalled", errors=("x" * 2000,))

    assert len(describe_failure(reply)) == 500


@pytest.mark.parametrize(
    ("cause", "branch", "expected"),
    [
        ("boom", None, "boom"),
        (None, None, None),
        ("boom", "b", "boom; work kept on branch b"),
        (None, "b", "work kept on branch b"),
    ],
)
def test_with_branch_names_the_kept_branch(
    cause: str | None, branch: str | None, expected: str | None
) -> None:
    """The branch follows the cause, or stands alone without one."""
    assert with_branch(cause, branch) == expected
