"""Tests for the SME's subagent tools, over a real pool on in-memory fakes."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

import pytest

from omnissiah.core.manifest import Autonomy, VerificationCheck, parse_manifest
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentId,
    AuditOutcome,
    CheckConclusion,
    CheckRun,
    CheckStatus,
    Issue,
    IssueKey,
    PullRequest,
    PullRequestState,
    Status,
    StatusCategory,
)
from omnissiah.core.subagents import SubagentPool, SubagentReport, SubagentSpec, SubagentStatus
from omnissiah.core.worktrees import WorktreeManager
from omnissiah.tools import RepoAccess, SmeToolset, ToolContext
from omnissiah.tools.toolset import worktree_path
from tests.fakes import (
    InMemoryAuditSink,
    InMemoryForge,
    InMemoryTracker,
    InMemoryWorkspace,
    InMemoryWorktreeBackend,
    ManualClock,
    ScriptedSubagentLauncher,
    ScriptedVerifier,
    StaticSnapshots,
)

pytestmark = [pytest.mark.anyio, pytest.mark.component]

BOT = Actor("app-1", "omnissiah", ActorKind.APP)
SME = AgentId("project-OMNI")
ISSUE = IssueKey("OMNI-1")
REPO = "WebbPulse/omnissiah"
OTHER_REPO = "WebbPulse/web"
ROOT = Path("/work/omni/worktrees")
SUBAGENTS = Path("/work/omni/subagents")
PYTEST = VerificationCheck(name="pytest", command=("uv", "run", "pytest"))
MANIFEST = parse_manifest(
    """
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos: [{repo: WebbPulse/omnissiah, paths: ["**"]}]
    checks: [pytest]
    autonomy: act
    model: claude-opus-5-5
  - id: web
    tracker: {kind: project, id: WEB}
    repos: [{repo: WebbPulse/omnissiah, paths: ["web/**"]}]
    checks: [test]
    autonomy: observe
    model: claude-opus-5-5
verification:
  pytest: {command: [uv, run, pytest]}
  test: {command: [npm, test]}
"""
)


@dataclass(slots=True)
class LinkObserver:
    """A `SubagentObserver` that keeps the pull requests it hears of.

    Attributes:
        links: Each subagent name, pull request number and address heard.
    """

    links: list[tuple[str, int, str]] = field(default_factory=list[tuple[str, int, str]])

    async def changed(self, report: SubagentReport) -> None:
        """Ignore a state change.

        Args:
            report: The report.
        """
        del report

    async def linked(self, name: str, number: int, url: str) -> None:
        """Keep a pull request link.

        Args:
            name: The subagent's name.
            number: The pull request's number.
            url: Its web address.
        """
        self.links.append((name, number, url))


@dataclass(slots=True)
class World:
    """An SME's toolset whose repository has a subagent pool.

    Attributes:
        autonomy: The SME's autonomy.
        hold: Whether subagents wait for `proceed` before answering.
        launcher: The scripted launcher the pool runs subagents on.
        workspace: The git workspace the tools commit and push through.
        forge: The forge the tools open and merge pull requests on.
        backend: The git backend the pool's worktrees live in.
        verifier: The verifier the push gate runs.
        audit: The audit sink.
        observer: Hears of the pool's subagents.
        pool: The SME's subagent pool in `REPO`.
        toolset: The toolset under test.
    """

    autonomy: Autonomy
    hold: bool = False
    launcher: ScriptedSubagentLauncher = field(init=False)
    workspace: InMemoryWorkspace = field(init=False)
    forge: InMemoryForge = field(init=False)
    backend: InMemoryWorktreeBackend = field(init=False)
    verifier: ScriptedVerifier = field(default_factory=ScriptedVerifier)
    audit: InMemoryAuditSink = field(default_factory=InMemoryAuditSink)
    observer: LinkObserver = field(default_factory=LinkObserver)
    pool: SubagentPool = field(init=False)
    toolset: SmeToolset = field(init=False)

    def __post_init__(self) -> None:
        """Build the pool, the fakes and the toolset."""
        clock = ManualClock()
        forge = InMemoryForge(BOT, repo_id=7)
        self.forge = forge
        self.workspace = InMemoryWorkspace(forge)
        self.launcher = ScriptedSubagentLauncher(hold=self.hold)
        self.backend = InMemoryWorktreeBackend(Path("/work/clone"))
        manager = WorktreeManager(self.backend, root=SUBAGENTS, owner=SME)
        self.pool = SubagentPool(
            manager,
            self.launcher,
            verifier=ScriptedVerifier(),
            snapshots=StaticSnapshots(),
            observer=self.observer,
        )
        with_pool = RepoAccess(
            forge=forge,
            identity=BOT,
            workspace=self.workspace,
            worktrees=ROOT,
            subagents=self.pool,
        )
        without_pool = RepoAccess(
            forge=forge, identity=BOT, workspace=self.workspace, worktrees=ROOT
        )
        tracker = InMemoryTracker(BOT, clock=clock)
        tracker.add_issue(
            Issue(ISSUE, "Build it", Status("Todo", StatusCategory.UNSTARTED), project_id="OMNI")
        )
        context = ToolContext(
            agent_id=SME,
            autonomy=self.autonomy,
            tracker=tracker,
            manifest=MANIFEST,
            repos={REPO: with_pool, OTHER_REPO: without_pool},
            verifier=self.verifier,
        )
        self.toolset = SmeToolset(context, self.audit, clock=clock)

    async def call(self, tool_name: str, /, **arguments: object) -> tuple[str, bool]:
        """Call a tool the way the SDK does.

        Args:
            tool_name: The tool's name.
            **arguments: The model's arguments.

        Returns:
            The result's text, and whether it is an error.
        """
        (tool,) = [tool for tool in self.toolset.tools if tool.name == tool_name]
        result: dict[str, Any] = await tool.handler(dict(arguments))
        (content,) = result["content"]
        return content["text"], bool(result.get("is_error", False))


async def _settle() -> None:
    """Let every runnable task run until all of them are blocked."""
    for _ in range(50):
        await asyncio.sleep(0)


async def test_spawn_starts_a_subagent_gated_by_the_smes_own_checks() -> None:
    """The subagent gets its worktree and the checks of the SME's scopes only."""
    world = World(Autonomy.PROPOSE)

    output, error = await world.call(
        "spawn_subagent", repo=REPO, name="omni-1", task="fix OMNI-1", base="staging"
    )
    report = await world.pool.wait("omni-1")

    assert not error
    assert json.loads(output)["name"] == "omni-1"
    [(spec, worktree)] = world.launcher.launched
    assert (spec.prompt, spec.base, spec.checks) == ("fix OMNI-1", "staging", (PYTEST,))
    assert worktree.path == SUBAGENTS / SME / "omni-1"
    assert report.status is SubagentStatus.DONE


async def test_spawn_says_the_subagent_is_queued_and_the_sme_will_be_woken() -> None:
    """The spawn result reports the queued status and that the result arrives as a wake."""
    world = World(Autonomy.PROPOSE)

    output, error = await world.call("spawn_subagent", repo=REPO, name="omni-1", task="go")
    await world.pool.wait("omni-1")

    result = json.loads(output)
    assert not error
    assert result["status"] == SubagentStatus.QUEUED
    assert result["worktree"] is None
    assert "queued" in result["note"]
    assert "woken with its result" in result["note"]


async def test_spawn_records_the_issue_the_subagent_works_on() -> None:
    """A named issue rides with the spawn, so the finished wake lands on that issue."""
    world = World(Autonomy.PROPOSE)

    _, error = await world.call(
        "spawn_subagent", repo=REPO, name="omni-1", task="go", issue=str(ISSUE)
    )
    unnamed, unnamed_error = await world.call("spawn_subagent", repo=REPO, name="omni-2", task="go")
    await world.pool.wait("omni-1")
    await world.pool.wait("omni-2")

    assert not error
    assert not unnamed_error, unnamed
    assert world.toolset.spawned == ((REPO, "omni-1", ISSUE), (REPO, "omni-2", None))


async def test_spawn_refuses_an_issue_the_tracker_does_not_hold() -> None:
    """Naming an issue that does not exist fails and launches nothing."""
    world = World(Autonomy.PROPOSE)

    output, error = await world.call(
        "spawn_subagent", repo=REPO, name="omni-1", task="go", issue="WEB-9"
    )
    await _settle()

    assert error
    assert "WEB-9" in output
    assert world.launcher.launched == []
    assert world.toolset.spawned == ()


@pytest.mark.parametrize("autonomy", [Autonomy.OBSERVE, Autonomy.SHADOW])
async def test_spawn_needs_propose_and_shadow_only_records_it(autonomy: Autonomy) -> None:
    """Below propose the call is refused; in shadow it is recorded, not run."""
    world = World(autonomy)

    output, _ = await world.call("spawn_subagent", repo=REPO, name="omni-1", task="go")
    await _settle()

    assert world.pool.reports == ()
    assert ("shadow:" if autonomy is Autonomy.SHADOW else "denied:") in output
    [event] = world.audit.events
    expected = AuditOutcome.SHADOWED if autonomy is Autonomy.SHADOW else AuditOutcome.DENIED
    assert (event.tool, event.outcome) == ("spawn_subagent", expected)


async def test_a_taken_or_unsafe_name_is_denied() -> None:
    """The pool's refusals come back as denials."""
    world = World(Autonomy.PROPOSE, hold=True)
    await world.call("spawn_subagent", repo=REPO, name="omni-1", task="go")

    taken, taken_error = await world.call("spawn_subagent", repo=REPO, name="omni-1", task="x")
    unsafe, unsafe_error = await world.call("spawn_subagent", repo=REPO, name="../x", task="x")
    await world.pool.close()

    assert taken_error
    assert "already exists" in taken
    assert unsafe_error
    assert unsafe.startswith("denied:")


async def test_a_finished_name_is_spawned_again_to_continue_its_branch() -> None:
    """Spawning a finished subagent's name runs a new one on the same branch and worktree."""
    world = World(Autonomy.PROPOSE)
    await world.call("spawn_subagent", repo=REPO, name="omni-1", task="go", issue=str(ISSUE))
    first = await world.pool.wait("omni-1")

    output, error = await world.call(
        "spawn_subagent", repo=REPO, name="omni-1", task="finish it", issue=str(ISSUE)
    )
    second = await world.pool.wait("omni-1")

    assert not error, output
    assert second.status is SubagentStatus.DONE
    assert second.reply == "done: finish it"
    assert second.worktree == first.worktree
    assert [report.name for report in world.pool.reports] == ["omni-1"]
    assert world.toolset.spawned == ((REPO, "omni-1", ISSUE), (REPO, "omni-1", ISSUE))
    assert len(world.backend.worktrees) == 1


def test_the_spawn_name_says_a_finished_name_continues_its_branch() -> None:
    """The name's description tells the SME that reusing a finished name continues it."""
    world = World(Autonomy.PROPOSE)
    (tool,) = [tool for tool in world.toolset.tools if tool.name == "spawn_subagent"]
    schema = cast("dict[str, dict[str, dict[str, str]]]", tool.input_schema)

    description = schema["properties"]["name"]["description"]

    assert "finished subagent's name continues its branch" in description


async def test_message_reaches_a_running_subagent() -> None:
    """A message to a running subagent goes straight to its session."""
    world = World(Autonomy.PROPOSE, hold=True)
    await world.call("spawn_subagent", repo=REPO, name="omni-1", task="go")
    await _settle()

    output, error = await world.call(
        "message_subagent", repo=REPO, name="omni-1", message="also add a test"
    )
    world.launcher.sessions["omni-1"].proceed()
    await world.pool.wait("omni-1")

    assert not error
    assert json.loads(output)["status"] == SubagentStatus.RUNNING.value
    assert world.launcher.sessions["omni-1"].messages == ["go", "also add a test"]


async def test_message_to_an_unknown_or_finished_subagent_is_denied() -> None:
    """Only a live subagent can be messaged."""
    world = World(Autonomy.PROPOSE)
    await world.call("spawn_subagent", repo=REPO, name="omni-1", task="go")
    await world.pool.wait("omni-1")

    unknown, unknown_error = await world.call(
        "message_subagent", repo=REPO, name="omni-9", message="hi"
    )
    finished, finished_error = await world.call(
        "message_subagent", repo=REPO, name="omni-1", message="hi"
    )

    assert unknown_error
    assert "omni-9" in unknown
    assert finished_error
    assert "spawn a new one" in finished


async def test_list_subagents_reads_every_report_at_observe() -> None:
    """Listing is a read, open to an observing SME."""
    world = World(Autonomy.OBSERVE)
    world.pool.spawn(SubagentSpec(name="omni-1", prompt="go"))
    await world.pool.wait("omni-1")

    output, error = await world.call("list_subagents", repo=REPO)

    assert not error
    [report] = json.loads(output)
    assert (report["name"], report["status"]) == ("omni-1", SubagentStatus.DONE.value)


async def test_stop_subagent_stops_it() -> None:
    """A stopped subagent reports stopped and its session ends."""
    world = World(Autonomy.PROPOSE, hold=True)
    await world.call("spawn_subagent", repo=REPO, name="omni-1", task="go")
    await _settle()

    output, error = await world.call("stop_subagent", repo=REPO, name="omni-1")

    assert not error
    assert json.loads(output)["status"] == SubagentStatus.STOPPED.value
    assert world.launcher.sessions["omni-1"].stopped


async def test_a_repository_without_subagents_is_denied() -> None:
    """The tools refuse a repository with no pool."""
    world = World(Autonomy.PROPOSE)

    output, error = await world.call("list_subagents", repo=OTHER_REPO)

    assert error
    assert "no subagents are configured for WebbPulse/web" in output


async def test_push_branch_finds_a_subagents_worktree() -> None:
    """Pushing a subagent's branch commits, verifies and pushes its own worktree."""
    world = World(Autonomy.PROPOSE)
    await world.call("spawn_subagent", repo=REPO, name="omni-1", task="go")
    report = await world.pool.wait("omni-1")
    assert report.worktree is not None
    path, branch = report.worktree.path, report.worktree.branch
    await world.workspace.create_worktree(path, branch)
    world.workspace.edit(path, "src/a.py")

    output, error = await world.call("push_branch", repo=REPO, branch=branch, message="fix")

    assert not error, output
    [(checks, verified_path, sha)] = world.verifier.calls
    assert (checks, verified_path) == ((PYTEST,), path)
    assert json.loads(output)["sha"] == sha
    assert world.workspace.attached == []


async def test_a_finished_subagents_lost_worktree_is_recreated_to_push() -> None:
    """A finished subagent's pushed branch, its worktree gone, gets one under the SME's own."""
    world = World(Autonomy.PROPOSE)
    await world.call("spawn_subagent", repo=REPO, name="omni-1", task="go")
    report = await world.pool.wait("omni-1")
    assert report.worktree is not None
    branch = report.worktree.branch
    world.forge.heads[branch] = "f" * 40
    recreated = worktree_path(ROOT, branch)
    world.workspace.changed[recreated] = {"src/a.py"}

    output, error = await world.call("push_branch", repo=REPO, branch=branch, message="fix")
    listed, list_error = await world.call("list_subagents", repo=REPO)

    assert not error, output
    assert world.workspace.attached == [recreated]
    [(_, verified_path, sha)] = world.verifier.calls
    assert (verified_path, sha) == (recreated, "f" * 40)
    assert world.forge.heads[branch] == "f" * 40
    assert not list_error
    [listed_report] = json.loads(listed)
    assert (listed_report["name"], listed_report["status"]) == ("omni-1", SubagentStatus.DONE)


async def _pushed_subagent_pull_request(world: World) -> tuple[str, PullRequest]:
    """Run a subagent to done, push its branch and open a ready pull request for it.

    Args:
        world: The world to run it in.

    Returns:
        The subagent's branch, and its pull request with every check passing.
    """
    await world.call("spawn_subagent", repo=REPO, name="omni-1", task="go")
    report = await world.pool.wait("omni-1")
    assert report.worktree is not None
    path, branch = report.worktree.path, report.worktree.branch
    await world.workspace.create_worktree(path, branch)
    world.workspace.edit(path, "src/a.py")
    pushed, _ = await world.call("push_branch", repo=REPO, branch=branch, message="fix")
    sha = json.loads(pushed)["sha"]
    pull_request = PullRequest(
        number=1,
        title="t",
        url="https://forge.invalid/pull/1",
        head_ref=branch,
        base_ref="staging",
        head_sha=sha,
        head_repo_id=7,
        base_repo_id=7,
        author=BOT,
    )
    world.forge.add_pull_request(pull_request)
    world.forge.files[1] = ("src/a.py",)
    world.forge.checks[sha] = [CheckRun("pytest", CheckStatus.COMPLETED, CheckConclusion.SUCCESS)]
    return branch, pull_request


async def test_opening_a_subagents_pull_request_links_it_to_the_subagent() -> None:
    """The pool's observer hears which pull request the subagent's branch became."""
    world = World(Autonomy.PROPOSE)
    await world.call("spawn_subagent", repo=REPO, name="omni-1", task="go")
    report = await world.pool.wait("omni-1")
    assert report.worktree is not None
    path, branch = report.worktree.path, report.worktree.branch
    await world.workspace.create_worktree(path, branch)
    world.workspace.edit(path, "src/a.py")
    await world.call("push_branch", repo=REPO, branch=branch, message="fix")

    output, error = await world.call(
        "open_pull_request",
        repo=REPO,
        issue=ISSUE,
        title="OMNI-1: Fix it",
        body="Fixes OMNI-1",
        head=branch,
        base="staging",
    )

    assert not error, output
    number = json.loads(output)["pull_request"]["number"]
    assert world.observer.links == [("omni-1", number, f"https://forge.invalid/pull/{number}")]


async def test_merging_a_subagents_pull_request_releases_its_worktree() -> None:
    """The App's own merge frees the subagent's worktree, with no forge event needed."""
    world = World(Autonomy.ACT)
    branch, _ = await _pushed_subagent_pull_request(world)
    assert branch in world.backend.branches

    output, error = await world.call("merge_pull_request", repo=REPO, number=1, issue=ISSUE)

    assert not error, output
    assert json.loads(output)["released"] == "omni-1"
    assert world.forge.pull_requests[1].state is PullRequestState.MERGED
    assert world.pool.reports == ()
    assert world.backend.worktrees == {}
    assert world.backend.branches == {}


async def test_merging_a_branch_no_subagent_holds_releases_nothing() -> None:
    """A merge of a branch the pool does not hold leaves the pool alone."""
    world = World(Autonomy.ACT)
    _, pull_request = await _pushed_subagent_pull_request(world)
    other = worktree_path(ROOT, "tw/other")
    await world.workspace.create_worktree(other, "tw/other")
    world.workspace.edit(other, "src/a.py")
    pushed, _ = await world.call("push_branch", repo=REPO, branch="tw/other", message="fix")
    sha = json.loads(pushed)["sha"]
    world.forge.pull_requests[1] = replace(pull_request, head_ref="tw/other", head_sha=sha)
    world.forge.checks[sha] = [CheckRun("pytest", CheckStatus.COMPLETED, CheckConclusion.SUCCESS)]

    output, error = await world.call("merge_pull_request", repo=REPO, number=1, issue=ISSUE)

    assert not error, output
    assert "released" not in json.loads(output)
    assert [report.name for report in world.pool.reports] == ["omni-1"]
