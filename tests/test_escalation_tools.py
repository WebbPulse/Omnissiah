"""Tests for the SME's escalation tools, through its SDK tools, against in-memory fakes."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from omnissiah.core import (
    AuditOutcome,
    Comment,
    Issue,
    IssueKey,
    RelationKind,
    Status,
    StatusCategory,
)
from omnissiah.core.escalation import (
    DecisionAnswer,
    DecisionRequest,
    EscalationKind,
    EscalationReceipt,
    EscalationSettings,
    HumanActionQueue,
    HumanActionRequest,
    parse_decision,
)
from omnissiah.core.manifest import Autonomy
from omnissiah.tools import SmeToolset
from tests.fakes import RecordingNotifier
from tests.test_tools import HUMAN, ISSUE, MANIFEST, SME, World

pytestmark = [pytest.mark.anyio, pytest.mark.component]

DECISION = {
    "issue": ISSUE,
    "question": "Which queue backs the importer?",
    "recommended": "SQS",
    "recommended_reasoning": "Serverless and near zero at rest",
    "alternatives": ["Kinesis", "A DynamoDB stream"],
    "blocked": "The importer's deploy",
    "meanwhile": "Writing the parser",
}
ACTION = {
    "issue": ISSUE,
    "title": "Accept the vendor's terms",
    "steps": ["Open the vendor console", "Accept the terms"],
    "why": "The API key cannot be issued until the terms are accepted.",
}
QUEUE = HumanActionQueue(team_key="OWN", title_prefix="Owner: ")
ANSWERING = replace(MANIFEST, escalation=EscalationSettings(answerers=frozenset({HUMAN.actor_id})))


def elsewhere(world: World) -> IssueKey:
    """Store an issue in the WEB project, outside the OMNI SME's tracker scope."""
    key = IssueKey("WEB-1")
    world.tracker.add_issue(
        Issue(key, "Elsewhere", Status("Todo", StatusCategory.UNSTARTED), project_id="WEB")
    )
    return key


def with_notifier(world: World, notifier: RecordingNotifier) -> None:
    """Rebuild a world's toolset to escalate through a given notifier."""
    world.context = replace(world.context, notifier=notifier)
    world.toolset = SmeToolset(world.context, world.audit, clock=world.clock)


async def test_escalate_decision_comments_and_keeps_watching_the_issue() -> None:
    """A decision is a comment on the issue, which stays watched so the reply wakes the SME."""
    world = World(Autonomy.OBSERVE)
    result, error = await world.call("escalate_decision", **DECISION)
    assert not error
    (posted,) = world.tracker.comments[ISSUE]
    assert json.loads(result)["comment_id"] == posted.comment_id
    options = parse_decision(posted.body)
    assert options is not None
    assert [(option.label, option.recommended) for option in options] == [
        ("SQS", True),
        ("Kinesis", False),
        ("A DynamoDB stream", False),
    ]
    assert await world.ledger.summoned(SME) == frozenset({ISSUE})
    assert world.outcomes == [("escalate_decision", AuditOutcome.DONE)]


@pytest.mark.parametrize(
    "change",
    [
        {"recommended_reasoning": " "},
        {"alternatives": []},
        {"alternatives": ["SQS"]},
        {"alternatives": ["a", "b", "c", "d"]},
    ],
)
async def test_escalate_decision_rejects_a_malformed_decision(change: dict[str, object]) -> None:
    """A decision without reasoning or with the wrong options is refused unposted."""
    world = World(Autonomy.OBSERVE)
    _, error = await world.call("escalate_decision", **(DECISION | change))
    assert error
    assert world.tracker.comments[ISSUE] == []


async def test_escalate_decision_outside_scope_is_denied() -> None:
    """The SME only asks on issues it may touch."""
    world = World(Autonomy.OBSERVE)
    foreign = elsewhere(world)
    _, error = await world.call("escalate_decision", **(DECISION | {"issue": foreign}))
    assert error
    assert world.tracker.comments[foreign] == []


async def test_read_decision_returns_the_owners_choice() -> None:
    """The owner's reply in the decision's thread reads back as the chosen option."""
    world = World(Autonomy.OBSERVE, ANSWERING)
    result, _ = await world.call("escalate_decision", **DECISION)
    comment_id = json.loads(result)["comment_id"]
    unanswered, error = await world.call("read_decision", issue=ISSUE, comment_id=comment_id)
    assert not error
    assert json.loads(unanswered) == {"answered": False}
    world.tracker.comments[ISSUE].append(
        Comment("r1", ISSUE, HUMAN, "2\nWe already run Kinesis", world.clock(), comment_id)
    )
    answered, error = await world.call("read_decision", issue=ISSUE, comment_id=comment_id)
    assert not error
    answer = json.loads(answered)
    assert answer["answered"] is True
    assert answer["answer"]["option"]["label"] == "Kinesis"
    assert answer["answer"]["text"] == "2\nWe already run Kinesis"


async def test_read_decision_ignores_a_reply_without_configured_answerers() -> None:
    """With no answerers in the manifest, even a human reply leaves the decision open."""
    world = World(Autonomy.OBSERVE)
    result, _ = await world.call("escalate_decision", **DECISION)
    comment_id = json.loads(result)["comment_id"]
    world.tracker.comments[ISSUE].append(
        Comment("r1", ISSUE, HUMAN, "2", world.clock(), comment_id)
    )
    unanswered, error = await world.call("read_decision", issue=ISSUE, comment_id=comment_id)
    assert not error
    assert json.loads(unanswered) == {"answered": False}


async def test_request_human_action_files_in_the_configured_queue() -> None:
    """A human action lands in the manifest's queue and blocks the issue it came from."""
    world = World(
        Autonomy.PROPOSE,
        manifest=replace(MANIFEST, escalation=EscalationSettings(QUEUE)),
    )
    result, error = await world.call("request_human_action", **ACTION)
    assert not error
    filed = IssueKey("OWN-1")
    assert json.loads(result)["issue"] == filed
    assert world.tracker.issues[filed].title == "Owner: Accept the vendor's terms"
    assert world.tracker.relations[ISSUE] == {(RelationKind.BLOCKED_BY, filed)}
    assert world.audit.events[-1].detail == f"created {filed}"
    assert await world.ledger.summoned(SME) == frozenset({filed})


async def test_request_human_action_needs_propose_autonomy() -> None:
    """Filing an issue is a proposal, so an observing SME may not."""
    world = World(Autonomy.OBSERVE)
    _, error = await world.call("request_human_action", **ACTION)
    assert error
    assert world.tracker.drafts == []


async def test_request_human_action_only_blocks_issues_in_reach() -> None:
    """The SME cannot block another team's issue on a human action."""
    world = World(Autonomy.PROPOSE)
    foreign = elsewhere(world)
    _, error = await world.call("request_human_action", **(ACTION | {"unblocks": [foreign]}))
    assert error
    assert world.tracker.drafts == []


async def test_tools_escalate_through_the_context_notifier() -> None:
    """A notifier on the context replaces the tracker, so other channels plug in."""
    world = World(Autonomy.PROPOSE)
    notifier = RecordingNotifier()
    with_notifier(world, notifier)
    decided, _ = await world.call("escalate_decision", **DECISION)
    filed, _ = await world.call("request_human_action", **ACTION)
    decision, action = notifier.escalations
    assert isinstance(decision, DecisionRequest)
    assert decision.recommended.label == "SQS"
    assert isinstance(action, HumanActionRequest)
    assert action.unblocks == (ISSUE,)
    assert json.loads(decided)["channel"] == RecordingNotifier.CHANNEL
    assert json.loads(filed)["issue"] == "HUMAN-2"
    assert world.tracker.comments[ISSUE] == []
    receipt = EscalationReceipt(EscalationKind.DECISION, "any", ISSUE, "n1")
    notifier.answer(receipt, DecisionAnswer("r1", HUMAN, "1", decision.recommended))
    answered, _ = await world.call("read_decision", issue=ISSUE, comment_id="n1")
    assert json.loads(answered)["answer"]["option"]["label"] == "SQS"
