"""The subagents an SME fans its tickets out to, each in its own worktree.

A `SubagentPool` runs one SME's subagents. Each spawned subagent waits for one of the
pool's slots, so no more than `limit` run at once, then works in a worktree leased from
the SME's `WorktreeManager`. The SME can message a running subagent, wait for its
report, or stop it.

A subagent reports done only after the scope's verification gates pass in its worktree.
When they fail, the evidence goes back to the subagent so that it can fix its work, up to
`verify_attempts` times; after that it reports unverified.

A subagent that crashes, is stopped, or stays unverified has its worktree abandoned,
which keeps its branch. Before that, the pool commits whatever it left uncommitted as
work in progress, and its error names the branch, so the SME can continue the work by
spawning the same name again. A done subagent keeps its worktree until its pull request
merges and the SME releases it, or until a subagent spawned under its name takes it over.
`start` sweeps the worktrees a previous run left behind.

A failed reply carries why the subagent stopped, such as a budget cap or a stall, into
its error. A subagent stopped by its budget cap is nudged to continue and commit what it
has, up to `BUDGET_NUDGES` times, before it fails.

Subagents have no shell, so the pool commits their work: before each verification,
`WorktreeSnapshots` commits whatever the subagent changed in its worktree and returns the
commit the gates then run against.

The pool does no model or git I/O itself: a `SubagentLauncher` runs each subagent and a
`WorktreeSnapshots` commits each worktree, both outside core. A `SubagentObserver` hears of
every status change and every pull request a subagent's branch opens, so the swarm can be
shown outside the process that runs it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from omnissiah.core.stall import STALL_STOP_REASON
from omnissiah.core.verification import GateDecision, gate, render_evidence
from omnissiah.core.worktrees import WorktreeOutcome, validate_name

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from pathlib import Path

    from omnissiah.core.interfaces import Verifier
    from omnissiah.core.manifest import VerificationCheck
    from omnissiah.core.verification import VerificationRecord
    from omnissiah.core.worktrees import Worktree, WorktreeManager

logger = logging.getLogger(__name__)

DEFAULT_SUBAGENT_LIMIT = 4
DEFAULT_VERIFY_ATTEMPTS = 2
ERROR_LIMIT = 500
BUDGET_STOP_REASON = "error_max_budget_usd"
BUDGET_NUDGES = 2
BUDGET_NUDGE = (
    "Your last turn stopped at its budget cap. Continue; commit what you have: finish the "
    "change in progress, leave your work in the worktree for the pool to commit, and reply "
    "with what is done and what is left."
)
FAILED_TURN = "the subagent's last turn ended in an error"


class SubagentStatus(StrEnum):
    """Where a subagent is in its life.

    Attributes:
        QUEUED: Waiting for a slot under the pool's limit.
        RUNNING: Working in its worktree.
        VERIFYING: Its verification gates are running.
        DONE: Finished with every gate passed. Its worktree waits for the merge.
        UNVERIFIED: Finished, but the gates stayed closed. Its worktree was abandoned.
        FAILED: Crashed or reported an error. Its worktree was abandoned.
        STOPPED: Stopped by the SME. Its worktree was abandoned.
    """

    QUEUED = "queued"
    RUNNING = "running"
    VERIFYING = "verifying"
    DONE = "done"
    UNVERIFIED = "unverified"
    FAILED = "failed"
    STOPPED = "stopped"


FINISHED = frozenset(
    {
        SubagentStatus.DONE,
        SubagentStatus.UNVERIFIED,
        SubagentStatus.FAILED,
        SubagentStatus.STOPPED,
    }
)


class SubagentExistsError(ValueError):
    """A subagent was spawned under the name of one that has not finished yet."""


class UnknownSubagentError(KeyError):
    """A subagent was named that the pool does not hold."""


class SubagentFinishedError(RuntimeError):
    """A subagent was messaged or released in a state that does not allow it."""


@dataclass(frozen=True, slots=True)
class SubagentSpec:
    """What a subagent is asked to do.

    Attributes:
        name: Its name, which also names its worktree: lowercase letters, digits and
            hyphens, at most 63 characters, starting with a letter or digit.
        prompt: The task, sent as its first message.
        base: The branch its worktree is cut from, or None for the repository's default.
        checks: The verification checks its work must pass before it reports done, from
            `plan_checks`. Empty when the scope requires none.
    """

    name: str
    prompt: str
    base: str | None = None
    checks: tuple[VerificationCheck, ...] = ()


@dataclass(frozen=True, slots=True)
class SubagentReply:
    """What a subagent answered once it had handled every message sent to it.

    Attributes:
        text: Its last reply.
        failed: Whether its last turn ended in an error.
        cost_micro_usd: What its session has cost so far, in millionths of a dollar.
        stop_reason: Why a failed turn stopped, such as the result's subtype
            `error_max_budget_usd` or `stalled` from the stall guard, or None.
        errors: What the failed turn reported about its stop, in order.
    """

    text: str
    failed: bool = False
    cost_micro_usd: int = 0
    stop_reason: str | None = None
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SubagentReport:
    """A subagent's state, as the SME sees it.

    Attributes:
        name: The subagent's name.
        status: Where it is in its life.
        worktree: Its worktree, or None while it is queued.
        reply: Its latest reply, empty until it first answers.
        cost_micro_usd: What its session has cost so far.
        verification: The evidence from its latest gate run, if any.
        decision: The gate's decision on that evidence, if any.
        error: Why it failed, when it did.
    """

    name: str
    status: SubagentStatus
    worktree: Worktree | None = None
    reply: str = ""
    cost_micro_usd: int = 0
    verification: VerificationRecord | None = None
    decision: GateDecision | None = None
    error: str | None = None

    @property
    def finished(self) -> bool:
        """Whether the subagent has stopped working, for any reason."""
        return self.status in FINISHED


class SubagentSession(Protocol):
    """One running subagent, as its launcher started it."""

    async def send(self, message: str) -> None:
        """Send the subagent a message while it runs.

        The message counts as sent as soon as the call starts, so a `wait` in progress
        also waits for its answer.

        Args:
            message: The message text.
        """
        ...

    async def wait(self) -> SubagentReply:
        """Wait until the subagent has answered every message sent so far.

        Returns:
            Its last reply.
        """
        ...

    async def stop(self) -> None:
        """Stop the subagent and free what it holds. Safe to call more than once."""
        ...


class SubagentLauncher(Protocol):
    """Starts subagents in their worktrees."""

    async def launch(self, spec: SubagentSpec, worktree: Worktree) -> SubagentSession:
        """Start a subagent working in a worktree on its task.

        Args:
            spec: The subagent's task.
            worktree: The worktree it works in, as its working directory.

        Returns:
            The running subagent, already sent `spec.prompt`.
        """
        ...


class WorktreeSnapshots(Protocol):
    """Commits a subagent's work in its worktree."""

    async def snapshot(self, worktree: Path, message: str) -> str:
        """Commit every uncommitted change in a worktree, if there is any.

        Args:
            worktree: The worktree.
            message: The commit message, used only if there is something to commit.

        Returns:
            The worktree's HEAD afterward.
        """
        ...


class SubagentObserver(Protocol):
    """Hears of every change to a pool's subagents, such as to show the swarm elsewhere."""

    async def changed(self, report: SubagentReport) -> None:
        """Note a subagent's new state: queued, leased a worktree, or a new status.

        Args:
            report: Its report after the change.
        """
        ...

    async def linked(self, name: str, number: int, url: str) -> None:
        """Note the pull request a subagent's branch was opened as.

        Args:
            name: The subagent's name.
            number: The pull request's number.
            url: The pull request's web address.
        """
        ...


type FinishedCallback = Callable[[SubagentReport], Awaitable[None]]


@dataclass(slots=True)
class _Subagent:
    """The pool's mutable record of one subagent.

    Attributes:
        spec: Its task.
        status: Where it is in its life.
        worktree: Its worktree, once leased.
        session: Its running session, once launched.
        pending: Messages held until it can take them.
        reply: Its latest reply.
        verification: Its latest gate evidence.
        decision: Its latest gate decision.
        error: Why it failed.
        kept: The branch its unfinished work was committed to, once committed.
        finished: Set once it has finished.
        task: The task running it.
    """

    spec: SubagentSpec
    status: SubagentStatus = SubagentStatus.QUEUED
    worktree: Worktree | None = None
    session: SubagentSession | None = None
    pending: list[str] = field(default_factory=list[str])
    reply: SubagentReply = field(default_factory=lambda: SubagentReply(text=""))
    verification: VerificationRecord | None = None
    decision: GateDecision | None = None
    error: str | None = None
    kept: str | None = None
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None

    def report(self) -> SubagentReport:
        """Snapshot the record.

        Returns:
            The report.
        """
        return SubagentReport(
            name=self.spec.name,
            status=self.status,
            worktree=self.worktree,
            reply=self.reply.text,
            cost_micro_usd=self.reply.cost_micro_usd,
            verification=self.verification,
            decision=self.decision,
            error=self.error,
        )


def gate_feedback(record: VerificationRecord | None, decision: GateDecision) -> str:
    """Tell a subagent why its verification gates are closed.

    Args:
        record: The evidence, if any was gathered.
        decision: The closed gate's decision.

    Returns:
        A message listing the gate's problems and the evidence, asking for a fix.
    """
    lines = ["Your work does not pass its verification gates yet:"]
    lines.extend(f"- {problem}" for problem in decision.problems)
    if record is not None and record.evidence:
        lines.extend(["", render_evidence(record, decision)])
    lines.extend(["", "Fix the cause in your worktree and reply when done."])
    return "\n".join(lines)


def describe_failure(reply: SubagentReply) -> str:
    """Say why a subagent's failed turn stopped.

    Args:
        reply: The failed reply.

    Returns:
        `stalled: <reason>; last calls: ...` for a stall, `stopped: <stop reason>
        (<errors>)` for any other stop reason, or a generic message without one, cut to
        `ERROR_LIMIT` characters.
    """
    if reply.stop_reason is None:
        return FAILED_TURN
    detail = "; ".join(reply.errors)
    if reply.stop_reason == STALL_STOP_REASON:
        cause = f"stalled: {detail}" if detail else STALL_STOP_REASON
    else:
        cause = f"stopped: {reply.stop_reason}" + (f" ({detail})" if detail else "")
    return cause[:ERROR_LIMIT]


def with_branch(cause: str | None, branch: str | None) -> str | None:
    """Add the branch a subagent's unfinished work was kept on to why it finished.

    Args:
        cause: Why it finished, or None.
        branch: The branch its work was committed to, or None when nothing was kept.

    Returns:
        The cause, followed by the branch when there is one.
    """
    if branch is None:
        return cause
    return f"{cause}; work kept on branch {branch}" if cause else f"work kept on branch {branch}"


class SubagentPool:
    """Run one SME's subagents in their own worktrees, at most `limit` at once."""

    def __init__(  # noqa: PLR0913
        self,
        manager: WorktreeManager,
        launcher: SubagentLauncher,
        *,
        verifier: Verifier | None = None,
        snapshots: WorktreeSnapshots | None = None,
        limit: int = DEFAULT_SUBAGENT_LIMIT,
        verify_attempts: int = DEFAULT_VERIFY_ATTEMPTS,
        on_finished: FinishedCallback | None = None,
        observer: SubagentObserver | None = None,
    ) -> None:
        """Configure the pool.

        Args:
            manager: The SME's worktree manager.
            launcher: Starts each subagent.
            verifier: Runs the verification checks. Without it, a subagent whose spec
                has checks can never pass its gates.
            snapshots: Commits each worktree for the gates. Needed with `verifier`.
            limit: How many subagents may run at once.
            verify_attempts: How many times a subagent is sent its failing evidence to
                fix before it is reported unverified.
            on_finished: Called with each subagent's report once it finishes, such as to
                wake the SME. It must not raise.
            observer: Told of every subagent's state changes and pull requests. What it
                raises is logged, never passed on.

        Raises:
            ValueError: If `limit` is below 1, `verify_attempts` is negative, or only one
                of `verifier` and `snapshots` is given.
        """
        if limit < 1:
            msg = "the subagent limit must be at least 1"
            raise ValueError(msg)
        if verify_attempts < 0:
            msg = "verify_attempts must not be negative"
            raise ValueError(msg)
        if (verifier is None) != (snapshots is None):
            msg = "give both verifier and snapshots, or neither"
            raise ValueError(msg)
        self._manager = manager
        self._launcher = launcher
        self._verifier = verifier
        self._snapshots = snapshots
        self._limit = limit
        self._verify_attempts = verify_attempts
        self._on_finished = on_finished
        self._observer = observer
        self._slots = asyncio.Semaphore(limit)
        self._subagents: dict[str, _Subagent] = {}

    @property
    def limit(self) -> int:
        """How many subagents may run at once."""
        return self._limit

    @property
    def reports(self) -> tuple[SubagentReport, ...]:
        """Every subagent the pool holds, in spawn order."""
        return tuple(subagent.report() for subagent in self._subagents.values())

    @property
    def busy(self) -> int:
        """How many subagents have not finished yet, queued ones included."""
        return sum(1 for subagent in self._subagents.values() if not subagent.finished.is_set())

    async def idle(self) -> None:
        """Wait until every subagent has finished, including any spawned while waiting."""
        while True:
            pending = [
                subagent.finished
                for subagent in self._subagents.values()
                if not subagent.finished.is_set()
            ]
            if not pending:
                return
            for finished in pending:
                await finished.wait()

    async def start(self) -> Sequence[Path]:
        """Remove the worktrees a previous run of this SME left behind.

        Call it once when the SME starts, before spawning anything.

        Returns:
            The orphaned worktrees removed.
        """
        return await self._manager.sweep_orphans()

    def report(self, name: str) -> SubagentReport:
        """Look up a subagent.

        Args:
            name: The subagent's name.

        Returns:
            Its current report.
        """
        return self._get(name).report()

    def spawn(self, spec: SubagentSpec) -> SubagentReport:
        """Start a subagent, queued until a slot frees up.

        A name whose subagent has finished, for any reason, can be spawned again: the new
        subagent replaces the old record and continues its branch, taking over the
        worktree a done predecessor kept rather than creating another.

        Args:
            spec: Its task.

        Returns:
            Its report, queued or already running.

        Raises:
            ValueError: If the name cannot name a worktree.
            SubagentExistsError: If a subagent of that name has not finished yet.
        """
        validate_name(spec.name)
        previous = self._subagents.get(spec.name)
        if previous is not None and not previous.finished.is_set():
            msg = (
                f"subagent {spec.name!r} already exists and is {previous.status}; "
                "wait for it or stop it before reusing its name"
            )
            raise SubagentExistsError(msg)
        self._subagents.pop(spec.name, None)
        subagent = _Subagent(spec=spec)
        self._subagents[spec.name] = subagent
        subagent.task = asyncio.create_task(self._run(subagent), name=f"subagent-{spec.name}")
        return subagent.report()

    async def message(self, name: str, message: str) -> SubagentReport:
        """Send a subagent a message.

        A running subagent gets it at once. A queued or verifying one gets it as soon as
        it can take it, and a verifying one then verifies again after answering it.

        Args:
            name: The subagent's name.
            message: The message text.

        Returns:
            The subagent's report.

        Raises:
            SubagentFinishedError: If the subagent has finished.
        """
        subagent = self._get(name)
        if subagent.status in FINISHED:
            msg = (
                f"subagent {name!r} is {subagent.status}; spawn a new one instead, or spawn "
                "this name again to continue its branch"
            )
            raise SubagentFinishedError(msg)
        if subagent.status is SubagentStatus.RUNNING and subagent.session is not None:
            await subagent.session.send(message)
        else:
            subagent.pending.append(message)
        return subagent.report()

    async def wait(self, name: str) -> SubagentReport:
        """Wait for a subagent to finish.

        Args:
            name: The subagent's name.

        Returns:
            Its final report.
        """
        subagent = self._get(name)
        await subagent.finished.wait()
        return subagent.report()

    async def stop(self, name: str) -> SubagentReport:
        """Stop a subagent, abandoning its worktree. A finished one is left as it is.

        Args:
            name: The subagent's name.

        Returns:
            Its final report.
        """
        subagent = self._get(name)
        task = subagent.task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        return subagent.report()

    async def release(self, name: str, outcome: WorktreeOutcome) -> SubagentReport:
        """Release a done subagent's worktree and forget the subagent.

        Release it as merged once its pull request merges, which also deletes its local
        branch, or as abandoned when its work is dropped. A subagent that finished any
        other way already lost its worktree and is simply forgotten.

        Args:
            name: The subagent's name.
            outcome: How its work ended.

        Returns:
            Its final report.

        Raises:
            SubagentFinishedError: If the subagent has not finished.
        """
        subagent = self._get(name)
        if subagent.status not in FINISHED:
            msg = f"subagent {name!r} is still {subagent.status}; stop it first"
            raise SubagentFinishedError(msg)
        if subagent.status is SubagentStatus.DONE and subagent.worktree is not None:
            await self._manager.release(name, outcome)
        del self._subagents[name]
        return subagent.report()

    def find_branch(self, branch: str) -> str | None:
        """Find the subagent working on a branch, such as when its pull request merges.

        Args:
            branch: The branch name.

        Returns:
            The subagent's name, or None when no subagent the pool holds has the branch.
        """
        for name, subagent in self._subagents.items():
            if subagent.worktree is not None and subagent.worktree.branch == branch:
                return name
        return None

    async def link_pull_request(self, branch: str, number: int, url: str) -> str | None:
        """Tell the observer which pull request a subagent's branch was opened as.

        Args:
            branch: The pull request's head branch.
            number: The pull request's number.
            url: The pull request's web address.

        Returns:
            The subagent's name, or None when no subagent the pool holds has the branch.
        """
        name = self.find_branch(branch)
        if name is None or self._observer is None:
            return name
        try:
            await self._observer.linked(name, number, url)
        except Exception:
            logger.exception("cannot record pull request #%s of subagent %s", number, name)
        return name

    async def close(self) -> None:
        """Stop every subagent that has not finished."""
        for name in list(self._subagents):
            await self.stop(name)

    def _get(self, name: str) -> _Subagent:
        """Look up a subagent's record.

        Args:
            name: The subagent's name.

        Returns:
            The record.

        Raises:
            UnknownSubagentError: If the pool holds no subagent of that name.
        """
        try:
            return self._subagents[name]
        except KeyError:
            raise UnknownSubagentError(name) from None

    async def _notify(self, subagent: _Subagent) -> None:
        """Tell the observer, if any, of a subagent's current state.

        Args:
            subagent: The subagent's record.
        """
        if self._observer is None:
            return
        try:
            await self._observer.changed(subagent.report())
        except Exception:
            logger.exception("cannot record the state of subagent %s", subagent.spec.name)

    async def _set_status(self, subagent: _Subagent, status: SubagentStatus) -> None:
        """Move a subagent to a status, telling the observer if it changed.

        Args:
            subagent: The subagent's record.
            status: Its new status.
        """
        if subagent.status is status:
            return
        subagent.status = status
        await self._notify(subagent)

    async def _run(self, subagent: _Subagent) -> None:
        """Run a subagent from its slot to its final status, then report it.

        Args:
            subagent: The subagent's record.

        Raises:
            asyncio.CancelledError: When the subagent is stopped, after recording it.
        """
        try:
            await self._notify(subagent)
            async with self._slots:
                await self._work(subagent)
        except asyncio.CancelledError:
            subagent.status = SubagentStatus.STOPPED
            subagent.error = with_branch(None, subagent.kept)
            raise
        except Exception as error:  # noqa: BLE001
            subagent.status = SubagentStatus.FAILED
            cause = f"{type(error).__name__}: {error}"[:ERROR_LIMIT]
            subagent.error = with_branch(cause, subagent.kept)
        finally:
            subagent.session = None
            subagent.finished.set()
            await self._notify(subagent)
            if self._on_finished is not None:
                await self._on_finished(subagent.report())

    async def _work(self, subagent: _Subagent) -> None:
        """Lease a worktree, run the subagent in it, and settle the worktree.

        A worktree the manager still tracks under the name, kept by a done predecessor,
        is taken over as it is. Unless the subagent is done, its uncommitted work is
        committed to its branch before the worktree is abandoned, so the branch keeps it.

        Args:
            subagent: The subagent's record.
        """
        spec = subagent.spec
        subagent.status = SubagentStatus.RUNNING
        async with self._manager.lease(spec.name, base=spec.base, reuse=True) as worktree:
            subagent.worktree = worktree
            await self._notify(subagent)
            try:
                status = await self._attend(subagent, worktree)
            except BaseException:
                await self._keep_work(subagent, worktree, "interrupted")
                raise
            if status is not SubagentStatus.DONE:
                await self._keep_work(subagent, worktree, status)
                subagent.error = with_branch(subagent.error, subagent.kept)
        subagent.status = status
        if status is not SubagentStatus.DONE:
            await self._manager.release(spec.name, WorktreeOutcome.ABANDONED)

    async def _attend(self, subagent: _Subagent, worktree: Worktree) -> SubagentStatus:
        """Launch the subagent in its worktree and see it through to a final status.

        Args:
            subagent: The subagent's record.
            worktree: Its worktree.

        Returns:
            DONE, UNVERIFIED or FAILED. The session is stopped either way.
        """
        session = await self._launcher.launch(subagent.spec, worktree)
        subagent.session = session
        logger.info("subagent %s started in %s", subagent.spec.name, worktree.path)
        try:
            return await self._converge(subagent, session, worktree)
        finally:
            await session.stop()

    async def _keep_work(self, subagent: _Subagent, worktree: Worktree, why: str) -> None:
        """Commit a subagent's uncommitted work to its branch before its worktree goes.

        A failure to commit is logged, never raised, so it cannot hide why the subagent
        finished.

        Args:
            subagent: The subagent's record, which notes the branch once committed.
            worktree: Its worktree.
            why: How it finished, for the commit message.
        """
        if self._snapshots is None:
            logger.warning(
                "subagent %s finished %s with no snapshots to keep its uncommitted work",
                subagent.spec.name,
                why,
            )
            return
        message = f"{subagent.spec.name}: work in progress ({why})"
        try:
            await self._snapshots.snapshot(worktree.path, message)
        except Exception:
            logger.exception("cannot commit the work of subagent %s", subagent.spec.name)
            return
        subagent.kept = worktree.branch

    async def _converge(
        self, subagent: _Subagent, session: SubagentSession, worktree: Worktree
    ) -> SubagentStatus:
        """Answer messages and verify until the subagent is done, unverified or failed.

        Args:
            subagent: The subagent's record.
            session: Its running session.
            worktree: Its worktree.

        A turn stopped by its budget cap is answered with `BUDGET_NUDGE`, up to
        `BUDGET_NUDGES` times; any other failed turn fails the subagent at once.

        Returns:
            DONE, UNVERIFIED or FAILED.
        """
        attempts = 0
        nudges = 0
        while True:
            await self._set_status(subagent, SubagentStatus.RUNNING)
            for message in subagent.pending:
                await session.send(message)
            subagent.pending.clear()
            subagent.reply = await session.wait()
            if subagent.reply.failed:
                if subagent.reply.stop_reason == BUDGET_STOP_REASON and nudges < BUDGET_NUDGES:
                    nudges += 1
                    subagent.pending.append(BUDGET_NUDGE)
                    continue
                subagent.error = describe_failure(subagent.reply)
                return SubagentStatus.FAILED
            await self._set_status(subagent, SubagentStatus.VERIFYING)
            decision = await self._verify(subagent, worktree)
            if subagent.pending:
                continue
            if decision.allowed:
                return SubagentStatus.DONE
            if attempts >= self._verify_attempts:
                return SubagentStatus.UNVERIFIED
            attempts += 1
            subagent.pending.append(gate_feedback(subagent.verification, decision))

    async def _verify(self, subagent: _Subagent, worktree: Worktree) -> GateDecision:
        """Run the subagent's verification gates in its worktree.

        Args:
            subagent: The subagent's record, which keeps the evidence and decision.
            worktree: Its worktree.

        Returns:
            The gate's decision. Open when the spec has no checks.
        """
        checks = subagent.spec.checks
        if not checks:
            decision = GateDecision(allowed=True)
        elif self._verifier is None or self._snapshots is None:
            decision = gate(checks, None, "")
        else:
            message = f"{subagent.spec.name}: subagent work"
            sha = await self._snapshots.snapshot(worktree.path, message)
            record = await self._verifier.verify(checks, worktree.path, sha)
            subagent.verification = record
            decision = gate(checks, record, sha)
        subagent.decision = decision
        return decision
