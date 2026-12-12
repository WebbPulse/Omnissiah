"""Restructure plans, and the owning SMEs' verdicts on them, kept on the origin issue.

A restructure is a batch of planning writes: moves into projects, new projects, sub-issues,
duplicates and edits. When it touches a project another SME owns, or an initiative another
SME owns that holds a touched project or that a step names, the acting SME does not apply
it at once. It posts the plan as one comment on the origin issue and asks each owning SME
for advice; each owner answers with a consent or an objection. The plan is applied once
every owner consented, or once the consultation window has passed with no objection, since
consultation advises and silence counts as consent. An objection holds the plan until the
acting SME revises it, which consults the owners again, or escalates the disagreement to
the human with a recommendation. A plan that touches only the acting SME's own projects is
applied with no consultation.

The plan, each verdict, the escalation and the application are kept as `RestructureRecord`
marker lines in comments on the origin issue, so the state survives restarts and needs no
store of its own. A record counts only in a comment the tool layer's own tracker identity
wrote, and a verdict only from an owner the plan consulted; the tool layer refuses any
model-written text that carries the marker, so neither a model nor a person can forge one.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from omnissiah.core.models import Actor, Comment

RESTRUCTURE_TAG = "omnissiah:restructure"
RESTRUCTURE_SOURCE = "omnissiah:restructure"
MAX_ROUNDS = 3
NEW_PROJECT_PREFIX = "new:"
APPLY_OPTION = "Apply the plan as proposed"
DROP_OPTION = "Drop the restructure"
STEP_TOOLS = (
    "file_into_project",
    "pull_into_project",
    "decompose",
    "create_project",
    "link_initiative",
    "mark_duplicate",
    "edit_issue",
)

_RECORD = re.compile(r"^<!-- omnissiah:restructure (\{.*\}) -->$", re.MULTILINE)


class RecordKind(StrEnum):
    """What a restructure record marks.

    Attributes:
        PLAN: A plan the acting SME proposed.
        VERDICT: An owning SME's consent or objection to a plan.
        ESCALATED: The acting SME asked the human to settle a disputed plan.
        APPLIED: The plan's writes were made.
    """

    PLAN = "plan"
    VERDICT = "verdict"
    ESCALATED = "escalated"
    APPLIED = "applied"


class Verdict(StrEnum):
    """An owning SME's answer to a plan.

    Attributes:
        CONSENT: The owner agrees to the plan.
        OBJECT: The owner objects, holding the plan until it is revised or escalated.
    """

    CONSENT = "consent"
    OBJECT = "object"


class Recommendation(StrEnum):
    """What the acting SME recommends when it escalates a disputed plan.

    Attributes:
        APPLY: Apply the plan as proposed despite the objections.
        DROP: Drop the restructure.
    """

    APPLY = "apply"
    DROP = "drop"


class ConsultState(StrEnum):
    """Where a plan's consultation stands.

    Attributes:
        WAITING: Some owner has not answered and the window is still open.
        CONSENTED: Every consulted owner consented.
        TIMED_OUT: The window passed with no objection; silence counts as consent.
        OBJECTED: An owner objected, so the plan waits for a revision or escalation.
        ESCALATED: The human was asked to settle the plan.
        APPLIED: The plan was applied.
    """

    WAITING = "waiting"
    CONSENTED = "consented"
    TIMED_OUT = "timed_out"
    OBJECTED = "objected"
    ESCALATED = "escalated"
    APPLIED = "applied"


@dataclass(frozen=True, slots=True)
class PlanStep:
    """One planning write of a plan, made by the planning tool of the same name.

    Attributes:
        tool: The planning tool, one of `STEP_TOOLS`.
        arguments: The tool's arguments.
    """

    tool: str
    arguments: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class RestructureRecord:
    """One restructure record, as the tool layer writes it into an origin issue comment.

    Attributes:
        kind: What the record marks.
        revision: The plan revision it concerns, counted per origin issue from 1.
        agent: The SME that wrote it: the acting SME, or for a verdict the owner.
        round: For a plan, how many revisions in a row it is since one was last applied,
            settled by the human or dropped.
        owners: For a plan, the owning SMEs it consults.
        due_at: For a plan, when the consultation window closes.
        steps: For a plan, its planning writes in order.
        consent: For a verdict, True for consent and False for an objection.
        reason: For a verdict, why.
        comment_id: For an escalation, the comment that asks the human.
    """

    kind: RecordKind
    revision: int
    agent: str
    round: int = 1
    owners: tuple[str, ...] = ()
    due_at: datetime | None = None
    steps: tuple[PlanStep, ...] = ()
    consent: bool | None = None
    reason: str = ""
    comment_id: str | None = None

    def render(self) -> str:
        """Render the record as the marker line that ends a comment.

        Returns:
            An HTML comment holding the record as JSON, with `<` and `>` escaped so text
            inside it cannot close the comment.
        """
        payload: dict[str, object] = {
            "agent": self.agent,
            "kind": self.kind.value,
            "revision": self.revision,
        }
        if self.kind is RecordKind.PLAN:
            payload["round"] = self.round
            payload["owners"] = list(self.owners)
            payload["due_at"] = None if self.due_at is None else self.due_at.isoformat()
            payload["steps"] = [
                {"tool": step.tool, "arguments": dict(step.arguments)} for step in self.steps
            ]
        if self.consent is not None:
            payload["consent"] = self.consent
        if self.reason:
            payload["reason"] = self.reason
        if self.comment_id is not None:
            payload["comment_id"] = self.comment_id
        text = json.dumps(payload, sort_keys=True).replace("<", "\\u003c").replace(">", "\\u003e")
        return f"<!-- {RESTRUCTURE_TAG} {text} -->"


def parse_record(payload: str) -> RestructureRecord | None:
    """Read a record back from the JSON of its marker line.

    Args:
        payload: The JSON.

    Returns:
        The record, or None if the JSON is not a well-formed record.
    """
    try:
        loaded: object = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(loaded, dict):
        return None
    data = cast("dict[str, object]", loaded)
    try:
        return _record(data)
    except (KeyError, TypeError, ValueError):
        return None


def _record(data: Mapping[str, object]) -> RestructureRecord:
    """Build a record from its decoded JSON.

    Args:
        data: The decoded marker payload.

    Returns:
        The record.

    Raises:
        TypeError: If a field has the wrong type.
    """
    revision, agent, round_ = data["revision"], data["agent"], data.get("round", 1)
    if not isinstance(revision, int) or not isinstance(agent, str) or not isinstance(round_, int):
        msg = "revision, round and agent must be an integer, an integer and a string"
        raise TypeError(msg)
    due_at = data.get("due_at")
    consent = data.get("consent")
    comment_id = data.get("comment_id")
    return RestructureRecord(
        kind=RecordKind(str(data["kind"])),
        revision=revision,
        agent=agent,
        round=round_,
        owners=tuple(str(owner) for owner in _list(data.get("owners", []))),
        due_at=datetime.fromisoformat(due_at) if isinstance(due_at, str) else None,
        steps=tuple(_step(step) for step in _list(data.get("steps", []))),
        consent=consent if isinstance(consent, bool) else None,
        reason=str(data.get("reason", "")),
        comment_id=comment_id if isinstance(comment_id, str) else None,
    )


def _list(value: object) -> list[object]:
    """Read a JSON list.

    Args:
        value: The decoded value.

    Returns:
        The list.

    Raises:
        TypeError: If the value is not a list.
    """
    if not isinstance(value, list):
        msg = "expected a list"
        raise TypeError(msg)
    return cast("list[object]", value)


def _step(value: object) -> PlanStep:
    """Read one plan step from its decoded JSON.

    Args:
        value: The decoded step.

    Returns:
        The step.

    Raises:
        TypeError: If the step is not an object with a tool and arguments.
    """
    if not isinstance(value, dict):
        msg = "a step must be an object"
        raise TypeError(msg)
    step = cast("dict[str, object]", value)
    arguments = step.get("arguments")
    if not isinstance(arguments, dict):
        msg = "a step's arguments must be an object"
        raise TypeError(msg)
    return PlanStep(str(step["tool"]), dict(cast("dict[str, object]", arguments)))


def records(comments: Iterable[Comment], identity: Actor) -> list[RestructureRecord]:
    """Read the restructure records from an issue's comments.

    Args:
        comments: The issue's comments, oldest first.
        identity: The tool layer's own tracker identity; other authors' records are
            ignored.

    Returns:
        The records, oldest first.
    """
    found: list[RestructureRecord] = []
    for comment in comments:
        if comment.author.actor_id != identity.actor_id:
            continue
        for match in _RECORD.finditer(comment.body):
            record = parse_record(match.group(1))
            if record is not None:
                found.append(record)
    return found


@dataclass(frozen=True, slots=True)
class Consultation:
    """The latest plan on an origin issue, with what became of it.

    Attributes:
        plan: The latest plan.
        verdicts: Each consulted owner's latest verdict on it, by agent.
        escalation: The escalation of it to the human, if any.
        applied: Whether it was applied.
    """

    plan: RestructureRecord
    verdicts: Mapping[str, RestructureRecord]
    escalation: RestructureRecord | None
    applied: bool

    @property
    def objections(self) -> tuple[RestructureRecord, ...]:
        """The owners' objections, in owner order."""
        return tuple(
            verdict
            for owner in self.plan.owners
            if (verdict := self.verdicts.get(owner)) is not None and verdict.consent is False
        )

    @property
    def awaiting(self) -> tuple[str, ...]:
        """The consulted owners that have not answered, in owner order."""
        return tuple(owner for owner in self.plan.owners if owner not in self.verdicts)

    def state(self, now: datetime) -> ConsultState:
        """Tell where the consultation stands.

        Args:
            now: The current time.

        Returns:
            The state, the first that holds of applied, escalated, objected, consented,
            timed out and waiting.
        """
        if self.applied:
            return ConsultState.APPLIED
        if self.escalation is not None:
            return ConsultState.ESCALATED
        if self.objections:
            return ConsultState.OBJECTED
        if not self.awaiting:
            return ConsultState.CONSENTED
        if self.plan.due_at is not None and self.plan.due_at <= now:
            return ConsultState.TIMED_OUT
        return ConsultState.WAITING


def consultation(found: Sequence[RestructureRecord]) -> Consultation | None:
    """Find the latest plan among an issue's records and what became of it.

    Args:
        found: The issue's records, oldest first.

    Returns:
        The consultation on the latest plan, or None if the issue has no plan.
    """
    plans = [record for record in found if record.kind is RecordKind.PLAN]
    if not plans:
        return None
    plan = plans[-1]
    verdicts: dict[str, RestructureRecord] = {}
    escalation: RestructureRecord | None = None
    applied = False
    for record in found:
        if record.revision != plan.revision:
            continue
        if record.kind is RecordKind.VERDICT and record.agent in plan.owners:
            verdicts[record.agent] = record
        elif record.kind is RecordKind.ESCALATED and record.agent == plan.agent:
            escalation = record
        elif record.kind is RecordKind.APPLIED:
            applied = True
    return Consultation(plan=plan, verdicts=verdicts, escalation=escalation, applied=applied)


def carries_record(value: object) -> bool:
    """Tell whether an argument value, at any depth, carries the restructure marker tag.

    Args:
        value: A JSON-shaped argument value.

    Returns:
        True if any string inside it contains `RESTRUCTURE_TAG`.
    """
    if isinstance(value, str):
        return RESTRUCTURE_TAG in value
    if isinstance(value, list):
        return any(carries_record(item) for item in cast("list[object]", value))
    if isinstance(value, dict):
        return any(carries_record(item) for item in cast("dict[object, object]", value).values())
    return False
