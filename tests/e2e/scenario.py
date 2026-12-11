"""The main e2e scenario: a ticket wakes its SME and ends Done with a merged pull request.

Two SMEs share one repository. The worker's scope owns `app/**` and `shared/**`; the
owner's scope owns `shared/**`. A ticket filed in the worker's project wakes the worker,
by entering its scope or, on Linear, by being delegated to the app,
which spawns a subagent, pushes its branch and opens a pull request that changes
`shared/e2e.py`. The pull request needs the owner's sign-off, so a first merge is
refused and the owner is woken to sign off. Once it has, the worker merges, moves the
ticket to Done and links the pull request on it.

`run_main_scenario` runs this through the local supervisor, the real SME tools, the
tracker audit mirror and whatever tracker and event source it is given, so the same
harness drives the offline functional test and the live e2e run against Standupless
and Linear. The model is replaced by `ScenarioRuntime`, which calls the tools in the
order an SME would, and the forge is `InMemoryForge`: the harness stands in for GitHub
by recording the files a pull request changes, its passing checks, and the review
event a sign-off raises.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

import anyio

from omnissiah.adapters.polling import CursorFile, PollLoop, PollSchedule, lock_queue_sink
from omnissiah.core import (
    AgentId,
    AuthMode,
    Event,
    RuntimeStatus,
    TurnOutcome,
    TurnResult,
    Wake,
    WakeReason,
)
from omnissiah.core.events import event_key
from omnissiah.core.manifest import TrackerScope, TrackerScopeKind, parse_manifest
from omnissiah.core.merging import MergeConventions
from omnissiah.core.models import (
    Actor,
    ActorKind,
    CheckConclusion,
    CheckRun,
    CheckStatus,
    IssueKey,
    MergeMethod,
    PullRequestState,
    StatusCategory,
)
from omnissiah.core.registry import sme_id, sync_registry
from omnissiah.core.subagents import SubagentPool
from omnissiah.core.worktrees import WorktreeManager
from omnissiah.local.app import FollowUpRuntime, SmeTools, registry_scopes
from omnissiah.local.autonomy import FileAutonomyOverrides, overrides_path
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.session_store import LocalSessionStore
from omnissiah.local.supervisor import Supervisor, SupervisorConfig
from omnissiah.observability import TrackerAuditMirror
from omnissiah.tools import RepoAccess
from tests.fakes import (
    InMemoryAuditSink,
    InMemoryForge,
    InMemoryWorkspace,
    InMemoryWorktreeBackend,
    ScriptedSubagentLauncher,
    ScriptedVerifier,
    StaticSnapshots,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
    from pathlib import Path

    from omnissiah.adapters.polling import EventSink
    from omnissiah.core import EventPage, EventSource, SessionRef, Tracker
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import PullRequest, Scope
    from omnissiah.tools import SmeToolset

    type ScopeReader = Callable[[], Awaitable[Mapping[AgentId, Scope]]]
    type SourceFactory = Callable[[ScopeReader], EventSource]
    type TicketFiler = Callable[[], Awaitable[IssueKey]]

REPO: Final = "omx-e2e/sandbox"
CHANGED_PATH: Final = "shared/e2e.py"
WORKER_PATHS: Final = ("app/**", "shared/**")
OWNER_PATHS: Final = ("shared/**",)
CHECK: Final = "pytest"
BASE: Final = "main"
BOT: Final = Actor("app-e2e", "omnissiah-e2e", ActorKind.APP)
POLL_INTERVAL: Final = timedelta(seconds=2)
SCHEDULING: Final = SupervisorConfig(
    idle_interval=timedelta(milliseconds=100),
    shutdown_grace=timedelta(seconds=5),
    holder="e2e",
)


def scenario_manifest(worker_project: str, owner_project: str) -> Manifest:
    """Build the manifest of the worker and owner scopes.

    Args:
        worker_project: The tracker project the worker's tickets are filed in.
        owner_project: The tracker project the owner reports to.

    Returns:
        The manifest.
    """
    return parse_manifest(
        f"""
version: 1
scopes:
  - id: worker
    tracker: {{kind: project, id: "{worker_project}"}}
    repos: [{{repo: {REPO}, paths: {json.dumps(list(WORKER_PATHS))}}}]
    checks: [{CHECK}]
    autonomy: act
    model: claude-opus-5-5
    traffic: {{debounce_seconds: 0}}
  - id: owner
    tracker: {{kind: project, id: "{owner_project}"}}
    repos: [{{repo: {REPO}, paths: {json.dumps(list(OWNER_PATHS))}}}]
    checks: [{CHECK}]
    autonomy: act
    model: claude-opus-5-5
    traffic: {{debounce_seconds: 0}}
verification:
  {CHECK}: {{command: [uv, run, pytest]}}
"""
    )


def project_sme(project_id: str) -> AgentId:
    """Name the SME of a tracker project.

    Args:
        project_id: The project.

    Returns:
        Its SME's agent ID.
    """
    return sme_id(TrackerScope(TrackerScopeKind.PROJECT, project_id))


@dataclass(slots=True)
class ScenarioTrace:
    """What the scenario did, for its assertions and for the failure dump.

    Attributes:
        run: The run's identifier, such as its e2e namespace tag.
        wakes: Every wake a turn ran for, in order.
        calls: Each tool call as `agent tool -> error flag`, in order.
        failures: Each scripted turn that raised, with its error.
        ticket: The ticket the scenario filed, once filed.
        early_merge: The answer to the merge tried before sign-off, and whether it was
            an error.
        merge: The answer to the merge after sign-off, and whether it was an error.
        pull_request: The pull request the worker opened, once opened.
        done: Set once the worker has moved the ticket to Done.
    """

    run: str
    wakes: list[Wake] = field(default_factory=list[Wake])
    calls: list[str] = field(default_factory=list[str])
    failures: list[str] = field(default_factory=list[str])
    ticket: IssueKey | None = None
    early_merge: tuple[str, bool] | None = None
    merge: tuple[str, bool] | None = None
    pull_request: PullRequest | None = None
    done: anyio.Event = field(default_factory=anyio.Event)

    def reasons(self, agent_id: AgentId) -> list[WakeReason]:
        """List the reasons of every event that woke an agent.

        Args:
            agent_id: The agent.

        Returns:
            The reasons, in the order the events were handled.
        """
        return [
            event.reason
            for wake in self.wakes
            if wake.agent_id == agent_id
            for event in wake.events
        ]

    def dump(self) -> str:
        """Describe the run for a failure message.

        Returns:
            The run id, the ticket, each wake, each tool call and each failure.
        """
        lines = [f"run {self.run}, ticket {self.ticket}"]
        lines.extend(
            f"wake {wake.agent_id}: {[event.reason.value for event in wake.events]}"
            for wake in self.wakes
        )
        lines.extend(f"call {call}" for call in self.calls)
        lines.extend(f"failure {failure}" for failure in self.failures)
        return "\n".join(lines)


@dataclass(slots=True)
class Sandbox:
    """The in-memory repository both SMEs work in, standing in for GitHub.

    Attributes:
        forge: The forge.
        workspace: The local git work, pushing into the forge.
        worker_pool: The worker's subagents.
        root: Where worktrees live.
    """

    root: Path
    forge: InMemoryForge = field(init=False)
    workspace: InMemoryWorkspace = field(init=False)
    worker_pool: SubagentPool | None = None

    def __post_init__(self) -> None:
        """Create the forge and the workspace."""
        self.forge = InMemoryForge(BOT, repo_id=1)
        self.workspace = InMemoryWorkspace(self.forge)

    def access(self, agent_id: AgentId, worker: AgentId) -> RepoAccess:
        """Give an SME the repository, with a subagent pool for the worker.

        Args:
            agent_id: The SME.
            worker: The worker SME.

        Returns:
            The SME's access.
        """
        pool = None
        if agent_id == worker:
            if self.worker_pool is None:
                manager = WorktreeManager(
                    InMemoryWorktreeBackend(self.root / "clone"),
                    root=self.root / "subagents",
                    owner=worker,
                )
                self.worker_pool = SubagentPool(
                    manager,
                    ScriptedSubagentLauncher(),
                    verifier=ScriptedVerifier(),
                    snapshots=StaticSnapshots(),
                )
            pool = self.worker_pool
        return RepoAccess(
            forge=self.forge,
            identity=BOT,
            workspace=self.workspace,
            worktrees=self.root / "worktrees" / agent_id,
            required_checks=frozenset({CHECK}),
            subagents=pool,
            merge=MergeConventions(method=MergeMethod.SQUASH),
        )

    def opened(self, number: int, changed: tuple[str, ...]) -> PullRequest:
        """Record what GitHub would know of an opened pull request: its files and checks.

        Args:
            number: The pull request.
            changed: The files it changes.

        Returns:
            The pull request.
        """
        pull_request = self.forge.pull_requests[number]
        self.forge.files[number] = changed
        self.forge.checks[pull_request.head_sha] = [
            CheckRun(CHECK, CheckStatus.COMPLETED, CheckConclusion.SUCCESS)
        ]
        return pull_request


class ToolError(RuntimeError):
    """A scripted tool call the scenario needed failed."""


class ScenarioRuntime:
    """A `Runtime` that plays both SMEs by calling their real tools in a fixed script."""

    def __init__(  # noqa: PLR0913
        self,
        tools: SmeTools,
        sandbox: Sandbox,
        trace: ScenarioTrace,
        deliver: EventSink,
        *,
        worker: AgentId,
        owner: AgentId,
        start: WakeReason = WakeReason.ISSUE_ENTERED_SCOPE,
    ) -> None:
        """Create the runtime.

        Args:
            tools: Builds each turn's toolset.
            sandbox: The repository the SMEs work in.
            trace: Where the run is recorded.
            deliver: Queues the review event GitHub would raise for a sign-off.
            worker: The SME the ticket is filed for.
            owner: The SME that owns the shared path.
            start: The reason the ticket wakes the worker with.
        """
        self._tools = tools
        self._sandbox = sandbox
        self._trace = trace
        self._deliver = deliver
        self._worker = worker
        self._owner = owner
        self._start_reason = start

    async def preflight(self) -> RuntimeStatus:
        """Report a subscription login, as local mode requires.

        Returns:
            The status.
        """
        return RuntimeStatus(auth_mode=AuthMode.SUBSCRIPTION, autocompact_threshold_tokens=185_000)

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Play one turn of whichever SME woke.

        Args:
            wake: The wake.
            session: The session to resume, which the script does not need.

        Returns:
            A completed turn. A script that raised is recorded on the trace instead.
        """
        self._trace.wakes.append(wake)
        toolset = await self._tools(wake.agent_id)
        reasons = {event.reason for event in wake.events}
        try:
            if wake.agent_id == self._worker:
                if self._start_reason in reasons:
                    await self._start(toolset, wake)
                if WakeReason.PR_REVIEW in reasons:
                    await self._finish(toolset)
            elif wake.agent_id == self._owner and WakeReason.SIGNOFF_REQUESTED in reasons:
                await self._sign_off(toolset, wake)
        except Exception as error:  # noqa: BLE001
            self._trace.failures.append(f"{wake.agent_id}: {type(error).__name__}: {error}")
            self._trace.done.set()
        return TurnResult(
            agent_id=wake.agent_id,
            outcome=TurnOutcome.COMPLETED,
            session=session,
            cost_micro_usd=0,
        )

    async def _call(
        self,
        toolset: SmeToolset,
        name: str,
        /,
        *,
        allow_error: bool = False,
        **arguments: object,
    ) -> tuple[str, bool]:
        """Call a tool the way the Agent SDK does.

        Args:
            toolset: The turn's toolset.
            name: The tool.
            allow_error: Whether an error answer is expected rather than a failure.
            **arguments: The tool's arguments.

        Returns:
            The answer's text, and whether it is an error.

        Raises:
            ToolError: If the tool answered with an error that was not allowed.
        """
        (tool,) = [tool for tool in toolset.tools if tool.name == name]
        result: dict[str, Any] = await tool.handler(dict(arguments))
        (content,) = result["content"]
        answer, error = str(content["text"]), bool(result.get("is_error", False))
        self._trace.calls.append(f"{name} -> {'error: ' + answer if error else 'ok'}")
        if error and not allow_error:
            msg = f"{name} failed: {answer}"
            raise ToolError(msg)
        return answer, error

    async def _start(self, toolset: SmeToolset, wake: Wake) -> None:
        """Have a subagent change the shared path and open a pull request for the ticket.

        Args:
            toolset: The worker's toolset.
            wake: The wake, whose starting event names the ticket.
        """
        (ticket,) = {
            event.issue
            for event in wake.events
            if event.reason is self._start_reason and event.issue is not None
        }
        name = f"e2e-{ticket.lower()}"
        await self._call(toolset, "spawn_subagent", repo=REPO, name=name, task=f"Fix {ticket}")
        pool = self._sandbox.worker_pool
        assert pool is not None
        report = await pool.wait(name)
        assert report.worktree is not None
        path, branch = report.worktree.path, report.worktree.branch
        await self._sandbox.workspace.create_worktree(path, branch)
        self._sandbox.workspace.edit(path, CHANGED_PATH)
        await self._call(toolset, "push_branch", repo=REPO, branch=branch, message=f"{ticket}")
        opened, _ = await self._call(
            toolset,
            "open_pull_request",
            repo=REPO,
            issue=ticket,
            title=f"{ticket}: e2e change to the shared path",
            body="The subagent's change.",
            head=branch,
            base=BASE,
        )
        number = int(json.loads(opened)["pull_request"]["number"])
        changed = tuple(sorted(self._sandbox.workspace.changed[path]))
        self._sandbox.opened(number, changed)
        await self._call(toolset, "mark_ready_for_review", repo=REPO, number=number)
        self._trace.pull_request = self._sandbox.forge.pull_requests[number]
        self._trace.early_merge = await self._call(
            toolset, "merge_pull_request", allow_error=True, repo=REPO, number=number, issue=ticket
        )

    async def _sign_off(self, toolset: SmeToolset, wake: Wake) -> None:
        """Approve the pull request, then raise the review event GitHub would.

        Args:
            toolset: The owner's toolset.
            wake: The wake, whose sign-off request names the pull request and ticket.
        """
        (request,) = [
            event for event in wake.events if event.reason is WakeReason.SIGNOFF_REQUESTED
        ]
        assert request.pull_request is not None
        assert request.issue is not None
        await self._call(
            toolset,
            "sign_off",
            repo=REPO,
            number=request.pull_request,
            approve=True,
            body="The shared path change is sound.",
            issue=request.issue,
        )
        source = f"github:{REPO}"
        await self._deliver(
            [
                Event(
                    event_id=event_key(WakeReason.PR_REVIEW, source, request.pull_request),
                    agent_id=self._worker,
                    reason=WakeReason.PR_REVIEW,
                    occurred_at=datetime.now(UTC),
                    subject=f"Signed off {REPO}#{request.pull_request}",
                    actor=BOT,
                    issue=request.issue,
                    pull_request=request.pull_request,
                    source=source,
                )
            ]
        )

    async def _finish(self, toolset: SmeToolset) -> None:
        """Merge the signed-off pull request, move the ticket to Done and link the PR.

        Args:
            toolset: The worker's toolset.
        """
        ticket, pull_request = self._trace.ticket, self._trace.pull_request
        assert ticket is not None
        assert pull_request is not None
        self._trace.merge = await self._call(
            toolset, "merge_pull_request", repo=REPO, number=pull_request.number, issue=ticket
        )
        await self._call(toolset, "set_issue_status", issue=ticket, category="completed")
        await self._call(
            toolset,
            "attach_link",
            issue=ticket,
            url=pull_request.url,
            title=f"{REPO}#{pull_request.number}",
        )
        self._trace.done.set()


@dataclass(frozen=True, slots=True)
class ScenarioInputs:
    """What one scenario run needs.

    Attributes:
        tracker: The tracker the SMEs work in.
        source: Builds the tracker's event source from the routing scopes.
        file_ticket: Files the ticket in the worker's project, once the source has
            polled once.
        worker_project: The worker's tracker project.
        owner_project: The owner's tracker project.
        data_dir: Where the local stores live.
        run: The run's identifier, for the failure dump.
        timeout: How long the scenario may take.
        start: The reason the ticket wakes the worker with: entering its scope, or a
            summons such as a Linear delegation.
    """

    tracker: Tracker
    source: SourceFactory
    file_ticket: TicketFiler
    worker_project: str
    owner_project: str
    data_dir: Path
    run: str
    timeout: float
    start: WakeReason = WakeReason.ISSUE_ENTERED_SCOPE


class WatchedSource:
    """An event source that reports its first poll, so the ticket is filed after it.

    Attributes:
        polled: Set once a poll has returned.
    """

    def __init__(self, inner: EventSource) -> None:
        """Wrap a source.

        Args:
            inner: The source.
        """
        self._inner = inner
        self.polled = anyio.Event()

    async def poll(self, cursor: str | None) -> EventPage:
        """Poll the inner source and count it.

        Args:
            cursor: The cursor.

        Returns:
            The inner source's page.
        """
        page = await self._inner.poll(cursor)
        self.polled.set()
        return page


async def run_main_scenario(inputs: ScenarioInputs) -> tuple[ScenarioTrace, Sandbox]:
    """Run the scenario through the local supervisor until the ticket is Done.

    Args:
        inputs: The tracker, its event source and the run's settings.

    Returns:
        The trace and the sandbox repository, for the caller's assertions.

    Raises:
        AssertionError: If the scenario did not finish in time, with the trace.
    """
    manifest = scenario_manifest(inputs.worker_project, inputs.owner_project)
    worker, owner = project_sme(inputs.worker_project), project_sme(inputs.owner_project)
    data_dir = inputs.data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    store = SqliteRegistryStore(data_dir)
    queue = SqliteLockQueue(data_dir)
    try:
        await sync_registry(inputs.tracker, store, manifest)
        trace = ScenarioTrace(inputs.run)
        sandbox = Sandbox(data_dir / "repo")
        mirror = TrackerAuditMirror(InMemoryAuditSink(), inputs.tracker)

        async def repos(agent_id: AgentId) -> Mapping[str, RepoAccess]:
            """Give each SME the sandbox repository.

            Args:
                agent_id: The SME.

            Returns:
                Its repositories.
            """
            return {REPO: sandbox.access(agent_id, worker)}

        tools = SmeTools(
            store,
            inputs.tracker,
            manifest,
            mirror,
            FileAutonomyOverrides(overrides_path(data_dir)),
            ScriptedVerifier(),
            repos=repos,
        )
        deliver = lock_queue_sink(queue)
        runtime = ScenarioRuntime(
            tools, sandbox, trace, deliver, worker=worker, owner=owner, start=inputs.start
        )
        source = WatchedSource(inputs.source(registry_scopes(store)))
        poller = PollLoop(
            source,
            CursorFile(data_dir / "cursors" / "tracker.cursor"),
            deliver,
            schedule=PollSchedule(interval=POLL_INTERVAL),
        )
        supervisor = Supervisor(
            queue=queue,
            registry=store,
            sessions=LocalSessionStore(data_dir),
            runtime=FollowUpRuntime(runtime, tools, queue),
            project_key=lambda agent_id: f"e2e-{agent_id}",
            pollers=[poller],
            config=SCHEDULING,
            turn_scope=mirror.turn,
        )
        deadline = anyio.move_on_after(inputs.timeout)
        async with anyio.create_task_group() as group:
            group.start_soon(supervisor.run)
            try:
                with deadline:
                    await source.polled.wait()
                    trace.ticket = await inputs.file_ticket()
                    await trace.done.wait()
            finally:
                supervisor.stop()
    finally:
        queue.close()
        store.close()
    if deadline.cancelled_caught:
        msg = f"the scenario did not finish in {inputs.timeout}s\n{trace.dump()}"
        raise AssertionError(msg)
    return trace, sandbox


AUDIT_HEADING: Final = "**Omnissiah audit**"


def check_outcome(  # noqa: PLR0913
    trace: ScenarioTrace,
    sandbox: Sandbox,
    *,
    status: StatusCategory,
    links: Collection[str],
    comments: Sequence[str],
    start: WakeReason = WakeReason.ISSUE_ENTERED_SCOPE,
    audit_comments: bool = True,
) -> None:
    """Check the scenario's acceptance: what happened, and what the ticket now shows.

    Args:
        trace: The run's trace.
        sandbox: The repository the SMEs worked in.
        status: The ticket's status category, as the tracker reports it.
        links: The URLs linked on the ticket.
        comments: The bodies of the ticket's comments.
        start: The reason the ticket woke the worker with, which it must have done once.
        audit_comments: Whether the tracker lacks agent sessions, so each SME keeps one
            audit comment on the ticket, edited in place. With sessions the ticket must
            carry no audit comment at all.

    Raises:
        AssertionError: If any part of the scenario did not hold, with the trace.
    """
    dump = trace.dump()
    worker = next(wake.agent_id for wake in trace.wakes)
    assert not trace.failures, dump
    assert trace.reasons(worker).count(start) == 1, dump
    if start is not WakeReason.ISSUE_ENTERED_SCOPE:
        assert WakeReason.ISSUE_ENTERED_SCOPE not in trace.reasons(worker), dump
    owners = {wake.agent_id for wake in trace.wakes} - {worker}
    assert len(owners) == 1, dump
    (owner,) = owners
    assert trace.reasons(owner) == [WakeReason.SIGNOFF_REQUESTED], dump
    pull_request = trace.pull_request
    assert pull_request is not None, dump
    number = pull_request.number
    assert sandbox.forge.files[number] == (CHANGED_PATH,), dump
    assert trace.early_merge is not None, dump
    early, refused = trace.early_merge
    assert refused, dump
    assert "have not signed off" in early, dump
    assert sandbox.forge.merges == [(number, MergeMethod.SQUASH)], dump
    assert sandbox.forge.pull_requests[number].state is PullRequestState.MERGED, dump
    assert status is StatusCategory.COMPLETED, dump
    assert pull_request.url in links, f"{links}\n{dump}"
    merged = f"**Merged** {pull_request.url}"
    assert any(body.startswith(merged) for body in comments), f"{comments}\n{dump}"
    assert any(body.startswith("**Signed off**") for body in comments), f"{comments}\n{dump}"
    audits = [body for body in comments if body.startswith(AUDIT_HEADING)]
    if not audit_comments:
        assert not audits, f"{comments}\n{dump}"
        return
    for agent in (worker, owner):
        mine = [body for body in audits if body.startswith(f"{AUDIT_HEADING} for `{agent}`")]
        assert len(mine) == 1, f"{comments}\n{dump}"
