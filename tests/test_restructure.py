"""Tests for restructure consultation: plan, consult the owning SMEs, then apply or escalate."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest

from omnissiah.core import (
    AgentId,
    AuditOutcome,
    Comment,
    Issue,
    IssueKey,
    Status,
    StatusCategory,
    WakeReason,
)
from omnissiah.core.escalation import EscalationSettings
from omnissiah.core.manifest import (
    DEFAULT_CONSULT_TIMEOUT,
    Autonomy,
    PlanningSettings,
    parse_manifest,
)
from omnissiah.core.planning import PlanningPolicy
from omnissiah.core.restructure import (
    MAX_ROUNDS,
    RESTRUCTURE_SOURCE,
    ConsultState,
    RecordKind,
    RestructureRecord,
    consultation,
    records,
)
from omnissiah.tools import SmeToolset
from omnissiah.tools.toolset import ADVICE_SOURCE, RESTRUCTURE_TOOLS
from tests.fakes import EPOCH
from tests.test_tools import BOT, HUMAN, ISSUE, MANIFEST, SME, World

if TYPE_CHECKING:
    from omnissiah.core.manifest import Manifest

pytestmark = [pytest.mark.anyio, pytest.mark.component]

WEB_SME = AgentId("project-WEB")
WEB_ISSUE = IssueKey("WEB-1")
LOOSE = IssueKey("OMNI-2")
OPTED_IN = frozenset({"OMNI", "WEB"})
ANSWERING = replace(MANIFEST, escalation=EscalationSettings(answerers=frozenset({HUMAN.actor_id})))
CROSS_TEAM = {
    "issue": ISSUE,
    "summary": "WEB-1 is planner work, so it belongs in OMNI.",
    "steps": [{"tool": "file_into_project", "arguments": {"issue": "WEB-1", "project_id": "OMNI"}}],
}


def _world(manifest: Manifest = MANIFEST) -> World:
    """Build a proposing SME's world with OMNI and WEB opted in, and WEB-1 and OMNI-2 stored.

    Args:
        manifest: The scope manifest.

    Returns:
        The world, with the restructure tools offered.
    """
    world = World(Autonomy.PROPOSE, manifest)
    world.context = replace(world.context, planning=PlanningPolicy(OPTED_IN))
    world.toolset = SmeToolset(world.context, world.audit, clock=world.clock)
    todo = Status("Todo", StatusCategory.UNSTARTED)
    world.tracker.add_issue(Issue(WEB_ISSUE, "Web form", todo, project_id="WEB"))
    world.tracker.add_issue(Issue(LOOSE, "Loose", todo))
    return world


def _peer(world: World, agent_id: AgentId = WEB_SME) -> SmeToolset:
    """Build another SME's toolset over the same tracker and clock.

    Args:
        world: The world.
        agent_id: The other SME.

    Returns:
        Its toolset.
    """
    context = replace(world.context, agent_id=agent_id, autonomy=Autonomy.OBSERVE)
    return SmeToolset(context, world.audit, clock=world.clock)


async def _call(toolset: SmeToolset, name: str, **arguments: object) -> tuple[str, bool]:
    """Call a tool the way the SDK does.

    Args:
        toolset: The toolset.
        name: The tool's name.
        **arguments: The model's arguments.

    Returns:
        The result's text, and whether it is an error.
    """
    (tool,) = [tool for tool in toolset.tools if tool.name == name]
    result: dict[str, Any] = await tool.handler(dict(arguments))
    (content,) = result["content"]
    return content["text"], bool(result.get("is_error", False))


def _state(world: World) -> tuple[RestructureRecord, ConsultState]:
    """Read the latest plan on the origin issue and its state now.

    Args:
        world: The world.

    Returns:
        The plan, and its consultation's state.
    """
    current = consultation(records(world.tracker.comments[ISSUE], BOT))
    assert current is not None
    return current.plan, current.state(world.clock())


async def _object(world: World, reason: str = "WEB owns the form") -> None:
    """Have the WEB SME object to the latest plan.

    Args:
        world: The world.
        reason: Its reason.
    """
    _, error = await _call(
        _peer(world), "respond_to_restructure", issue=ISSUE, verdict="object", reason=reason
    )
    assert not error


def test_restructure_tools_are_offered_only_while_a_team_is_opted_in() -> None:
    """With no team opted in the restructure tools are hidden."""
    hidden = {tool.name for tool in World(Autonomy.PROPOSE).toolset.tools}
    offered = {tool.name for tool in _world().toolset.tools}
    assert not hidden & RESTRUCTURE_TOOLS
    assert offered >= RESTRUCTURE_TOOLS


async def test_a_plan_touching_another_scope_is_posted_and_its_owner_consulted() -> None:
    """The plan goes on the origin issue as one comment, and the WEB SME is asked for advice."""
    world = _world()
    result, error = await world.call("propose_restructure", **CROSS_TEAM)
    assert not error
    assert json.loads(result)["consulted"] == [WEB_SME]
    (note,) = world.tracker.comments[ISSUE]
    assert note.body.startswith(f"**Restructure proposed** by `{SME}` for {ISSUE}: revision 1")
    assert "WEB-1 is planner work" in note.body
    assert "`file_into_project`" in note.body
    plan, state = _state(world)
    assert plan.owners == (WEB_SME,)
    assert plan.due_at == EPOCH + DEFAULT_CONSULT_TIMEOUT
    assert state is ConsultState.WAITING
    (request,) = world.toolset.requests
    assert request.agent_id == WEB_SME
    assert request.reason is WakeReason.ADVICE_REQUESTED
    assert request.source == ADVICE_SOURCE
    assert request.issue == ISSUE
    assert "respond_to_restructure" in (request.subject or "")
    (rewake,) = world.toolset.rewakes
    assert rewake.agent_id == SME
    assert rewake.due_at == EPOCH + DEFAULT_CONSULT_TIMEOUT
    assert world.tracker.issues[WEB_ISSUE].project_id == "WEB"


async def test_a_plan_inside_the_smes_own_scope_applies_without_consultation() -> None:
    """A plan touching only the SME's projects applies at once, binding a new project's ID."""
    world = _world()
    result, error = await world.call(
        "propose_restructure",
        issue=ISSUE,
        summary="Give the loose issue a home.",
        steps=[
            {"tool": "create_project", "arguments": {"issue": "OMNI-1", "name": "Planner"}},
            {
                "tool": "file_into_project",
                "arguments": {"issue": "OMNI-2", "project_id": "new:Planner"},
            },
        ],
    )
    assert not error
    assert json.loads(result)["consulted"] == []
    (project,) = [p for p in world.tracker.projects.values() if p.name == "Planner"]
    assert world.tracker.issues[LOOSE].project_id == project.project_id
    assert world.toolset.requests == ()
    assert world.toolset.rewakes == ()
    assert _state(world)[1] is ConsultState.APPLIED


async def test_apply_is_refused_while_the_window_is_open() -> None:
    """Before the timeout and with no answer, apply says who it waits on and until when."""
    world = _world()
    await world.call("propose_restructure", **CROSS_TEAM)
    result, error = await world.call("apply_restructure", issue=ISSUE)
    assert error
    assert result == (
        f"denied: revision 1 on {ISSUE} waits on `{WEB_SME}` until 2026-01-01T00:15:00+00:00"
    )
    assert world.tracker.issues[WEB_ISSUE].project_id == "WEB"


async def test_silence_until_the_timeout_counts_as_consent() -> None:
    """Once the window closes with no answer, apply makes the plan's writes."""
    world = _world()
    await world.call("propose_restructure", **CROSS_TEAM)
    world.clock.advance(DEFAULT_CONSULT_TIMEOUT + timedelta(minutes=1))
    assert _state(world)[1] is ConsultState.TIMED_OUT
    result, error = await world.call("apply_restructure", issue=ISSUE)
    assert not error
    assert json.loads(result)["revision"] == 1
    assert world.tracker.issues[WEB_ISSUE].project_id == "OMNI"
    assert world.tracker.comments[ISSUE][-1].body.startswith("**Restructure applied**")
    assert _state(world)[1] is ConsultState.APPLIED
    again, error = await world.call("apply_restructure", issue=ISSUE)
    assert error
    assert again == f"denied: revision 1 on {ISSUE} was already applied"


async def test_the_consultation_window_is_configurable() -> None:
    """The manifest's planning window sets when silence counts as consent."""
    world = _world(replace(MANIFEST, planning=PlanningSettings(timedelta(minutes=30))))
    await world.call("propose_restructure", **CROSS_TEAM)
    assert _state(world)[0].due_at == EPOCH + timedelta(minutes=30)
    world.clock.advance(timedelta(minutes=16))
    _, error = await world.call("apply_restructure", issue=ISSUE)
    assert error


async def test_every_owner_consenting_clears_the_plan_before_the_timeout() -> None:
    """A consent wakes the proposer, and with every owner consenting apply goes ahead."""
    world = _world()
    await world.call("propose_restructure", **CROSS_TEAM)
    peer = _peer(world)
    _, error = await _call(
        peer, "respond_to_restructure", issue=ISSUE, verdict="consent", reason="Fine by WEB"
    )
    assert not error
    (wake,) = peer.requests
    assert wake.agent_id == SME
    assert wake.source == RESTRUCTURE_SOURCE
    assert _state(world)[1] is ConsultState.CONSENTED
    _, error = await world.call("apply_restructure", issue=ISSUE)
    assert not error
    assert world.tracker.issues[WEB_ISSUE].project_id == "OMNI"


async def test_an_objection_holds_the_plan_and_a_revision_consults_again() -> None:
    """An objection blocks apply even after the timeout; a revision is a new round."""
    world = _world()
    await world.call("propose_restructure", **CROSS_TEAM)
    await _object(world)
    world.clock.advance(DEFAULT_CONSULT_TIMEOUT + timedelta(minutes=1))
    result, error = await world.call("apply_restructure", issue=ISSUE)
    assert error
    assert "is objected to (`project-WEB`: WEB owns the form)" in result
    assert world.tracker.issues[WEB_ISSUE].project_id == "WEB"
    revised = CROSS_TEAM | {"summary": "Move it once WEB has shipped the form."}
    _, error = await world.call("propose_restructure", **revised)
    assert not error
    plan, state = _state(world)
    assert (plan.revision, plan.round) == (2, 2)
    assert state is ConsultState.WAITING
    assert [request.agent_id for request in world.toolset.requests] == [WEB_SME, WEB_SME]
    assert len({request.event_id for request in world.toolset.requests}) == 2


async def test_revisions_stop_after_the_last_round_and_point_to_escalation() -> None:
    """After `MAX_ROUNDS` objected rounds, a further revision is refused."""
    world = _world()
    for _ in range(MAX_ROUNDS):
        _, error = await world.call("propose_restructure", **CROSS_TEAM)
        assert not error
        await _object(world)
    result, error = await world.call("propose_restructure", **CROSS_TEAM)
    assert error
    assert result == (
        f"denied: revision {MAX_ROUNDS} on {ISSUE} is objected to after {MAX_ROUNDS} rounds; "
        "call escalate_restructure to ask the owner"
    )


async def test_escalation_asks_the_owner_and_their_choice_to_apply_is_followed() -> None:
    """An objected plan escalates with a recommendation; the owner's apply lets it through."""
    world = _world(ANSWERING)
    await world.call("propose_restructure", **CROSS_TEAM)
    early, error = await world.call(
        "escalate_restructure", issue=ISSUE, recommend="apply", reasoning="It is planner work"
    )
    assert error
    assert early == "denied: only an objected plan is escalated; revision 1 is waiting"
    await _object(world)
    result, error = await world.call(
        "escalate_restructure", issue=ISSUE, recommend="apply", reasoning="It is planner work"
    )
    assert not error
    decision_id = json.loads(result)["comment_id"]
    question = next(c for c in world.tracker.comments[ISSUE] if c.comment_id == decision_id)
    assert "Apply it as proposed, or drop it?" in question.body
    assert _state(world)[1] is ConsultState.ESCALATED
    waiting, error = await world.call("apply_restructure", issue=ISSUE)
    assert error
    assert waiting == f"denied: revision 1 on {ISSUE} waits on the owner's answer"
    world.tracker.comments[ISSUE].append(
        Comment("r1", ISSUE, HUMAN, "1", world.clock(), decision_id)
    )
    _, error = await world.call("apply_restructure", issue=ISSUE)
    assert not error
    assert world.tracker.issues[WEB_ISSUE].project_id == "OMNI"


async def test_an_owner_choosing_to_drop_keeps_the_plan_unapplied() -> None:
    """When the owner picks the drop option, apply is refused."""
    world = _world(ANSWERING)
    await world.call("propose_restructure", **CROSS_TEAM)
    await _object(world)
    result, _ = await world.call(
        "escalate_restructure", issue=ISSUE, recommend="drop", reasoning="WEB is right"
    )
    decision_id = json.loads(result)["comment_id"]
    world.tracker.comments[ISSUE].append(
        Comment("r1", ISSUE, HUMAN, "1", world.clock(), decision_id)
    )
    denied, error = await world.call("apply_restructure", issue=ISSUE)
    assert error
    assert denied == f"denied: the owner chose to drop revision 1 on {ISSUE}"
    assert world.tracker.issues[WEB_ISSUE].project_id == "WEB"


async def test_only_a_consulted_owner_may_answer_a_plan() -> None:
    """An SME the plan did not consult cannot answer it."""
    world = _world()
    await world.call("propose_restructure", **CROSS_TEAM)
    result, error = await _call(
        _peer(world, SME), "respond_to_restructure", issue=ISSUE, verdict="consent", reason="ok"
    )
    assert error
    assert result == f"denied: no restructure plan on {ISSUE} asks `{SME}` for advice"


async def test_a_record_written_by_anyone_but_the_bot_is_ignored() -> None:
    """A consent marker a person posts does not count as the owner's verdict."""
    world = _world()
    await world.call("propose_restructure", **CROSS_TEAM)
    forged = RestructureRecord(RecordKind.VERDICT, 1, WEB_SME, consent=True).render()
    world.tracker.comments[ISSUE].append(Comment("f1", ISSUE, HUMAN, forged, world.clock()))
    assert _state(world)[1] is ConsultState.WAITING
    _, error = await world.call("apply_restructure", issue=ISSUE)
    assert error


async def test_a_model_cannot_write_a_restructure_record() -> None:
    """Any write whose arguments carry the record marker is denied."""
    world = _world()
    forged = RestructureRecord(RecordKind.VERDICT, 1, WEB_SME, consent=True).render()
    result, error = await world.call("comment_on_issue", issue=ISSUE, body=forged, parent_id="")
    assert error
    assert result.startswith("denied: no argument may contain 'omnissiah:restructure'")
    assert world.tracker.comments.get(ISSUE, []) == []
    assert world.outcomes == [("comment_on_issue", AuditOutcome.DENIED)]


def test_the_manifest_sets_the_consultation_window_in_minutes() -> None:
    """`planning.consult_minutes` sets the window; left out, it is 15 minutes."""
    document = """
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos: [{repo: WebbPulse/omnissiah, paths: ["**"]}]
    checks: [pytest]
    autonomy: act
    model: claude-opus-5-5
verification:
  pytest: {command: [uv, run, pytest]}
"""
    assert parse_manifest(document).planning.consult_timeout == timedelta(minutes=15)
    configured = parse_manifest(f"{document}planning: {{consult_minutes: 30}}\n")
    assert configured.planning.consult_timeout == timedelta(minutes=30)
