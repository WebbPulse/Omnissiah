"""Escalating to the owner through the tracker, behind a pluggable `Notifier`.

Decision (Tyler, 2026-12-10): escalation works through the tracker, by replying on
tickets and filing new tickets; other channels, such as Slack, plug in later behind the
same `omnissiah.core.interfaces.Notifier` interface without changes to core. Nothing here
names a workspace's own conventions: the queue that human actions land in is a
`HumanActionQueue` the manifest configures, and with none configured they are filed in
the team of the issue they come from.

An SME escalates in one of two ways:

- A `DecisionRequest`: a question only the owner can settle, with the SME's recommended
  option first, with its reasoning, and one to three alternatives, plus what the question
  blocks and what the SME does meanwhile. `TrackerNotifier` posts it as a structured
  comment on the issue. The owner's reply in that comment's thread is a new comment on a
  watched issue, so it wakes the SME, which reads the chosen option back with
  `Notifier.read_answer`. Only a reply from one of the configured `answerers` counts; with
  none configured, no reply does.
- A `HumanActionRequest`: something only a person can physically do, with the exact steps
  and the issues it unblocks. `TrackerNotifier` files it as an issue in the configured
  queue, marks it as blocking each of those issues, and notes it on the issue it came from.

A decision comment carries the `DECISION_MARKER` and lists its options in a fixed shape,
so `parse_decision` reads them back from the comment alone, on any tracker.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from omnissiah.core.models import ActorKind, IssueDraft, IssueKey, IssuePriority, RelationKind

if TYPE_CHECKING:
    from collections.abc import Sequence

    from omnissiah.core.interfaces import Tracker
    from omnissiah.core.models import Actor, Comment

MIN_OPTIONS: Final = 2
MAX_OPTIONS: Final = 4
TRACKER_CHANNEL: Final = "tracker"
DECISION_MARKER: Final = "escalation:decision"
RECOMMENDED_SUFFIX: Final = " (recommended)"
RECOMMENDED_WORDS: Final = frozenset({"recommended", "the recommended option"})

_OPTION_LINE: Final = re.compile(
    r"^\s*(?P<number>\d+)[.)]\s+\*\*(?P<label>[^*\n]+?)\*\*"
    r"(?P<recommended>\s*\\?\(recommended\\?\))?(?:\s*:\s*(?P<reasoning>.*))?$",
    re.IGNORECASE,
)
_CHOSEN_NUMBER: Final = re.compile(r"(?:option\s*|#)?(?P<number>\d+)", re.IGNORECASE)
_WHITESPACE: Final = re.compile(r"\s+")
_ESCAPED: Final = re.compile(r"\\([!-/:-@\[-`{-~])")
_TRAILING: Final = ".,;:!"


class EscalationKind(StrEnum):
    """What an escalation asks of the owner.

    Attributes:
        DECISION: A question only the owner can settle, answered by a reply.
        HUMAN_ACTION: Something only a person can physically do, filed as an issue.
    """

    DECISION = "decision"
    HUMAN_ACTION = "human_action"


def _one_line(text: str) -> str:
    """Collapse a text's whitespace, newlines included, to single spaces.

    Args:
        text: The text.

    Returns:
        The text on one line, stripped.
    """
    return _WHITESPACE.sub(" ", text).strip()


@dataclass(frozen=True, slots=True)
class DecisionOption:
    """One answer the owner may choose.

    Attributes:
        label: The option, short and on one line.
        reasoning: Why the SME would pick it. Required for the recommended option.
        recommended: Whether this is the SME's recommendation.
    """

    label: str
    reasoning: str = ""
    recommended: bool = False

    def __post_init__(self) -> None:
        """Validate the option.

        Raises:
            ValueError: If the label is blank, spans lines or holds `**`, or the
                recommended option has no reasoning.
        """
        if not self.label.strip():
            msg = "a decision option needs a label"
            raise ValueError(msg)
        if "\n" in self.label or "**" in self.label:
            msg = "a decision option's label must be one line without `**`"
            raise ValueError(msg)
        if self.recommended and not self.reasoning.strip():
            msg = "the recommended option needs its reasoning"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class DecisionRequest:
    """A question for the owner, asked on an issue.

    Attributes:
        issue: The issue to ask on.
        question: The question, standing on its own.
        options: Two to four options, the SME's recommended one first and only that one
            marked as recommended.
        blocked: What waits on the answer.
        meanwhile: What the SME keeps doing while it waits.
    """

    issue: IssueKey
    question: str
    options: tuple[DecisionOption, ...]
    blocked: str
    meanwhile: str

    def __post_init__(self) -> None:
        """Validate the request.

        Raises:
            ValueError: If the question, `blocked` or `meanwhile` is blank, there are
                fewer than two or more than four options, two share a label, or the first
                option is not the only recommended one.
        """
        if not (self.question.strip() and self.blocked.strip() and self.meanwhile.strip()):
            msg = "a decision needs a question, what it blocks and what happens meanwhile"
            raise ValueError(msg)
        if not MIN_OPTIONS <= len(self.options) <= MAX_OPTIONS:
            msg = f"a decision needs {MIN_OPTIONS} to {MAX_OPTIONS} options"
            raise ValueError(msg)
        labels = {_one_line(option.label).casefold() for option in self.options}
        if len(labels) != len(self.options):
            msg = "a decision's options need distinct labels"
            raise ValueError(msg)
        if not self.options[0].recommended:
            msg = "a decision must lead with a recommended option"
            raise ValueError(msg)
        if any(option.recommended for option in self.options[1:]):
            msg = "a decision may recommend only one option"
            raise ValueError(msg)

    @property
    def recommended(self) -> DecisionOption:
        """The SME's recommended option."""
        return self.options[0]


@dataclass(frozen=True, slots=True)
class HumanActionRequest:
    """Something only a person can physically do, such as signing in or paying.

    Attributes:
        origin: The issue the SME was working when it found the need.
        title: What the person has to do, as an issue title.
        steps: The exact steps, in order.
        why: Why it is needed and what finishing it unblocks.
        unblocks: The issues that wait on it. The new issue blocks each of them.
    """

    origin: IssueKey
    title: str
    steps: tuple[str, ...]
    why: str
    unblocks: tuple[IssueKey, ...]

    def __post_init__(self) -> None:
        """Validate the request.

        Raises:
            ValueError: If the title or `why` is blank, there is no step or a blank one,
                or no issue is unblocked.
        """
        if not (self.title.strip() and self.why.strip()):
            msg = "a human action needs a title and why it is needed"
            raise ValueError(msg)
        if not self.steps or any(not step.strip() for step in self.steps):
            msg = "a human action needs its exact steps"
            raise ValueError(msg)
        if not self.unblocks:
            msg = "a human action must name the issues it unblocks"
            raise ValueError(msg)


type Escalation = DecisionRequest | HumanActionRequest


@dataclass(frozen=True, slots=True)
class HumanActionQueue:
    """Where human-action issues are filed: configuration, never a built-in convention.

    Attributes:
        team_key: The team to file into, or None for the team of the issue the action
            comes from.
        title_prefix: Text put before every title, such as `Owner: `.
        project_id: The project to file into, or None. With no team configured, None
            keeps the origin issue's project.
        labels: The labels every human-action issue gets.
        priority: The priority every human-action issue gets.
    """

    team_key: str | None = None
    title_prefix: str = ""
    project_id: str | None = None
    labels: tuple[str, ...] = ()
    priority: IssuePriority = IssuePriority.NONE

    def __post_init__(self) -> None:
        """Validate the queue.

        Raises:
            ValueError: If the team key or the project is given but blank.
        """
        if self.team_key is not None and not self.team_key.strip():
            msg = "a human-action queue's team must not be blank"
            raise ValueError(msg)
        if self.project_id is not None and not self.project_id.strip():
            msg = "a human-action queue's project must not be blank"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class EscalationSettings:
    """How a workspace escalates to its owner, from the manifest's `escalation` section.

    Attributes:
        human_action_queue: Where human-action issues are filed.
        answerers: The tracker actor ids whose replies answer a decision. Empty, no
            reply answers, so a workspace must name its owners for answers to count.
    """

    human_action_queue: HumanActionQueue = HumanActionQueue()
    answerers: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class EscalationReceipt:
    """Where an escalation was delivered, so its answer can be read back.

    Attributes:
        kind: What the escalation asked for.
        channel: The notifier that delivered it, such as `tracker`.
        issue: The issue it lives on: the issue a decision was asked on, or the filed
            human-action issue.
        comment_id: The decision comment, or None for a human action.
    """

    kind: EscalationKind
    channel: str
    issue: IssueKey
    comment_id: str | None = None


@dataclass(frozen=True, slots=True)
class DecisionAnswer:
    """The owner's reply to a decision.

    Attributes:
        comment_id: The reply.
        author: Who replied.
        text: The reply's text, stripped.
        option: The option the reply chose, or None for an answer in the owner's own words.
    """

    comment_id: str
    author: Actor
    text: str
    option: DecisionOption | None


def render_decision(request: DecisionRequest) -> str:
    """Write a decision as the comment that asks it.

    Args:
        request: The decision.

    Returns:
        The comment, as Markdown, carrying the `DECISION_MARKER`.
    """
    lines = [f"**Decision needed:** {request.question.strip()}", "", "**Options**"]
    for number, option in enumerate(request.options, start=1):
        suffix = RECOMMENDED_SUFFIX if option.recommended else ""
        reasoning = _escape(_one_line(option.reasoning))
        tail = f": {reasoning}" if reasoning else ""
        lines.append(f"{number}. **{_escape(_one_line(option.label))}**{suffix}{tail}")
    lines += [
        "",
        f"**Blocked until answered:** {_one_line(request.blocked)}",
        f"**Meanwhile:** {_one_line(request.meanwhile)}",
        "",
        "Reply in this thread with the option's number or name, or with your own answer.",
        f"`{DECISION_MARKER}`",
    ]
    return "\n".join(lines)


def parse_decision(body: str) -> tuple[DecisionOption, ...] | None:
    """Read a decision's options back from the comment that asks it.

    Args:
        body: The comment's text.

    Returns:
        The options in order, or None if the comment is not a decision.
    """
    if DECISION_MARKER not in body:
        return None
    options: list[DecisionOption] = []
    for line in body.splitlines():
        match = _OPTION_LINE.match(line)
        if match is None or int(match["number"]) != len(options) + 1:
            continue
        options.append(
            DecisionOption(
                label=_unescape(match["label"]).strip(),
                reasoning=_unescape(match["reasoning"] or "").strip(),
                recommended=match["recommended"] is not None and bool(match["reasoning"]),
            )
        )
    return tuple(options) or None


def _escape(text: str) -> str:
    """Escape the backslashes in text, so `_unescape` reads it back unchanged.

    Args:
        text: An option's label or reasoning.

    Returns:
        The text with each backslash doubled.
    """
    return text.replace("\\", "\\\\")


def _unescape(text: str) -> str:
    """Undo the Markdown backslash escapes a tracker may add to punctuation.

    Args:
        text: Text read back from a tracker.

    Returns:
        The text with each escaped punctuation character unescaped.
    """
    return _ESCAPED.sub(r"\1", text)


def choose(options: Sequence[DecisionOption], reply: str) -> DecisionOption | None:
    """Find the option a reply chose.

    The reply's first non-blank line decides: an option's number on its own, such as `2`,
    `2.`, `#2` or `option 2`; an option's label, alone or followed by more words; or
    `recommended`. A line that merely starts with a number, such as `3 weeks is too long`,
    names no option.

    Args:
        options: The decision's options, in order.
        reply: The reply's text.

    Returns:
        The chosen option, or None if the reply names none of them.
    """
    first = next((line for line in reply.splitlines() if line.strip()), "")
    said = _one_line(first).strip("*_`> ").rstrip(_TRAILING).casefold()
    if not said:
        return None
    number = _CHOSEN_NUMBER.fullmatch(said)
    if number is not None:
        index = int(number["number"]) - 1
        return options[index] if 0 <= index < len(options) else None
    if said in RECOMMENDED_WORDS:
        return next((option for option in options if option.recommended), None)
    named = [
        option
        for option in options
        if _names(said, _one_line(option.label).rstrip(_TRAILING).casefold())
    ]
    return max(named, key=lambda option: len(option.label), default=None)


def _names(said: str, label: str) -> bool:
    """Report whether a reply's first line names a label, alone or leading more words.

    Args:
        said: The reply's first line, normalized.
        label: The option's label, normalized.

    Returns:
        True if the line is the label, or starts with it followed by a word break.
    """
    if not label or said == label:
        return bool(label)
    return said.startswith(label) and not said[len(label)].isalnum()


def render_human_action(request: HumanActionRequest) -> str:
    """Write a human action as the description of the issue that asks for it.

    Args:
        request: The human action.

    Returns:
        The description, as Markdown.
    """
    steps = [f"{number}. {_one_line(step)}" for number, step in enumerate(request.steps, 1)]
    return "\n".join(
        [
            f"**Human action needed** for {request.origin}",
            "",
            request.why.strip(),
            "",
            "**Steps**",
            *steps,
            "",
            f"**Unblocks:** {', '.join(request.unblocks)}",
        ]
    )


def answer_from(
    question: Comment,
    comments: Sequence[Comment],
    *,
    asker: str,
    answerers: frozenset[str],
) -> DecisionAnswer | None:
    """Read the owner's answer to a decision from its issue's comments.

    The answer is the latest reply in the decision's thread from a human named in
    `answerers`, other than the asker. Anyone else's reply, a teammate's, a guest's, a
    synced comment's or an agent's, never answers. With no answerers, nothing does.

    Args:
        question: The decision comment.
        comments: The issue's comments, oldest first.
        asker: The actor id the decision was asked as; the comment must be its own.
        answerers: The actor ids whose replies answer.

    Returns:
        The answer, or None while no answerer has answered.

    Raises:
        ValueError: If the comment is not a decision the asker posted.
    """
    options = parse_decision(question.body)
    if options is None or question.author.actor_id != asker:
        msg = f"comment {question.comment_id} is not a decision asked by {asker}"
        raise ValueError(msg)
    replies = [
        comment
        for comment in comments
        if comment.parent_id == question.comment_id
        and comment.author.kind is ActorKind.HUMAN
        and comment.author.actor_id in answerers
        and comment.author.actor_id != asker
        and comment.body.strip()
    ]
    if not replies:
        return None
    reply = replies[-1]
    return DecisionAnswer(
        comment_id=reply.comment_id,
        author=reply.author,
        text=reply.body.strip(),
        option=choose(options, reply.body),
    )


class TrackerNotifier:
    """The `Notifier` that escalates through the tracker itself, on Linear or Standupless.

    Attributes:
        tracker: The tracker to escalate through.
        queue: Where human-action issues are filed.
        answerers: The tracker actor ids whose replies answer a decision.
    """

    def __init__(
        self,
        tracker: Tracker,
        queue: HumanActionQueue | None = None,
        answerers: frozenset[str] = frozenset(),
    ) -> None:
        """Create the notifier.

        Args:
            tracker: The tracker to escalate through.
            queue: Where human-action issues are filed, or None for the origin's team.
            answerers: The tracker actor ids whose replies answer a decision. Empty, no
                reply answers.
        """
        self.tracker = tracker
        self.queue = queue if queue is not None else HumanActionQueue()
        self.answerers = answerers

    async def escalate(self, escalation: Escalation) -> EscalationReceipt:
        """Ask a decision on its issue, or file a human action in the queue.

        Args:
            escalation: What to ask the owner.

        Returns:
            Where it was delivered.

        Raises:
            KeyError: If the tracker has no issue the escalation names, or no queue team.
        """
        if isinstance(escalation, DecisionRequest):
            comment = await self.tracker.comment(escalation.issue, render_decision(escalation))
            return EscalationReceipt(
                EscalationKind.DECISION, TRACKER_CHANNEL, escalation.issue, comment.comment_id
            )
        return await self._file(escalation)

    async def _file(self, request: HumanActionRequest) -> EscalationReceipt:
        """File a human action, block the issues it unblocks on it, and note it.

        Args:
            request: The human action.

        Returns:
            The receipt naming the filed issue.
        """
        origin = await self.tracker.get_issue(request.origin)
        queue = self.queue
        project_id = queue.project_id
        if queue.team_key is None and project_id is None:
            project_id = origin.project_id
        draft = IssueDraft(
            team_key=queue.team_key or origin.team_key,
            title=f"{queue.title_prefix}{_one_line(request.title)}",
            body=render_human_action(request),
            labels=queue.labels,
            priority=queue.priority,
            project_id=project_id,
        )
        created = await self.tracker.create_issue(draft)
        for blocked in dict.fromkeys(request.unblocks):
            await self.tracker.relate_issues(created.key, blocked, RelationKind.BLOCKS)
        await self.tracker.comment(
            request.origin,
            f"**Waiting on a human action:** {created.key}, {_one_line(request.title)}",
        )
        return EscalationReceipt(EscalationKind.HUMAN_ACTION, TRACKER_CHANNEL, created.key)

    async def read_answer(self, receipt: EscalationReceipt) -> DecisionAnswer | None:
        """Read the owner's answer to a decision this notifier asked.

        Args:
            receipt: The decision's receipt.

        Returns:
            The answer, or None while unanswered or for a human action, which is answered
            by closing its issue.

        Raises:
            KeyError: If the tracker has no such issue or decision comment.
            ValueError: If the comment is not a decision this notifier's tracker identity
                posted.
        """
        if receipt.kind is not EscalationKind.DECISION or receipt.comment_id is None:
            return None
        comments = await self.tracker.list_comments(receipt.issue)
        question = next((c for c in comments if c.comment_id == receipt.comment_id), None)
        if question is None:
            msg = f"no comment {receipt.comment_id} on {receipt.issue}"
            raise KeyError(msg)
        me = await self.tracker.whoami()
        return answer_from(question, comments, asker=me.actor_id, answerers=self.answerers)
