"""A person's direct question to an SME, and the reply its turn gives back.

An ask is a manual event from the local operator with its own source, so it runs through
the same queue, lease, budget, kill switch and runtime as any wake, and lands in the SME's
own session. The turn's final message is the reply. These pieces are pure, so the local
CLI and MCP server share them through `omnissiah.local.ask`.

While a turn runs, a `TurnObserver` sees what it does as `TurnEvent`s: text as the model
writes it, each tool call, the policy's decision on it, and its result. A runtime that
supports observers opens one per turn through `TurnObservers`, so a caller can stream the
turn while it runs.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

from omnissiah.core.events import event_key
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AuditEvent,
    AuditOutcome,
    Event,
    TurnOutcome,
    WakeReason,
    capped,
)
from omnissiah.core.progress import closing_activity
from omnissiah.observability.redaction import redact_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Sequence

    from omnissiah.core.interfaces import AuditSink, Runtime
    from omnissiah.core.models import (
        AgentId,
        IssueKey,
        RuntimeStatus,
        SessionRef,
        TurnResult,
        Wake,
    )
    from omnissiah.observability.redaction import Redactor

logger = logging.getLogger(__name__)

ASK_SOURCE: Final = "omnissiah:ask"
ASK_TOOL: Final = "operator.ask"
REPLY_TOOL: Final = "operator.reply"
CONVERSATION_TOOLS: Final = (ASK_TOOL, REPLY_TOOL)
OPERATOR: Final = Actor(actor_id="local-operator", name="local operator", kind=ActorKind.HUMAN)
ASK_HEADING: Final = (
    "The operator running Omnissiah asked you directly in the events whose source is "
    f"`{ASK_SOURCE}`. Answer them in your final message, which is shown to the operator as "
    "your reply. Act only within your normal rules and autonomy. When you answer more "
    "than one ask in a turn, including asks delivered while it runs, each ask may come "
    "from a different conversation: write your final message as one "
    '`<reply ask="EVENT_ID">...</reply>` block per ask, naming its `event_id`, and keep '
    "each block about that ask alone, since each asker sees only their own block. When "
    "you delegate or ask another SME on behalf of some of those asks only, name them in "
    "the tool's `for_asks`, so its reply reaches only those conversations."
)
REPLY_OPEN: Final = re.compile(r'<reply\s+ask\s*=\s*"([^"]*)"\s*>')
REPLY_CLOSE: Final = "</reply>"
REPLY_BLOCK: Final = re.compile(r'<reply\s+ask\s*=\s*"([^"]*)"\s*>(.*?)</reply>', re.DOTALL)
MIN_ASK_PREFIX: Final = 8
MAX_OPEN_TAG: Final = 200
EXIT_COMMAND: Final = "/exit"
STOPPED_REPLY: Final = "The turn was stopped before it replied."


class TurnEventKind(StrEnum):
    """What a streamed turn event reports.

    Attributes:
        TEXT: A piece of the model's text, in the order written.
        TOOL_CALL: The model called a tool.
        TOOL_DECISION: The policy allowed or denied a tool call.
        TOOL_RESULT: A tool call's result reached the model.
        DELEGATION_STARTED: The SME handed a request to another SME and is waiting.
        DELEGATION_COMPLETED: A delegated request ended, answered or not.
    """

    TEXT = "text"
    TOOL_CALL = "tool_call"
    TOOL_DECISION = "tool_decision"
    TOOL_RESULT = "tool_result"
    DELEGATION_STARTED = "delegation.started"
    DELEGATION_COMPLETED = "delegation.completed"


@dataclass(frozen=True, slots=True)
class TurnEvent:
    """One thing a running turn did, already redacted.

    Attributes:
        kind: What it reports.
        text: The text piece, the call's input as JSON, the denial's reason, the result,
            or a delegation's caller, target and outcome as JSON.
        tool: The tool's name, for calls, decisions and delegations.
        tool_use_id: The call's ID, for calls and results, or an empty string.
        allowed: For a decision, whether the policy allowed the call.
        is_error: For a result, whether the tool reported an error.
    """

    kind: TurnEventKind
    text: str = ""
    tool: str = ""
    tool_use_id: str = ""
    allowed: bool | None = None
    is_error: bool = False


class TurnObserver(Protocol):
    """Sees what one running turn does."""

    async def emit(self, event: TurnEvent) -> None:
        """Take one event of the turn.

        Args:
            event: The event, already redacted.
        """
        ...


type TurnObservers = Callable[[Wake], Awaitable[TurnObserver | None]]


async def emit_safely(observer: TurnObserver | None, event: TurnEvent) -> None:
    """Hand an observer an event, logging rather than raising if it fails.

    Args:
        observer: The turn's observer, or None for none.
        event: The event.
    """
    if observer is None:
        return
    try:
        await observer.emit(event)
    except Exception:
        logger.exception("a turn observer failed to take an event")


def ask_event(
    agent_id: AgentId,
    at: datetime,
    message: str,
    operator: Actor = OPERATOR,
    issue: IssueKey | None = None,
) -> Event:
    """Build the event that carries an operator's message to an SME.

    Args:
        agent_id: The SME asked.
        at: When the operator asked. Must be timezone-aware.
        message: What the operator wrote.
        operator: Who asked.
        issue: The tracker issue the message is about, or None.

    Returns:
        A manual event from the operator, keyed by agent and time.
    """
    moment = at.astimezone(UTC)
    return Event(
        event_id=event_key(WakeReason.MANUAL, ASK_SOURCE, agent_id, moment.isoformat()),
        agent_id=agent_id,
        reason=WakeReason.MANUAL,
        occurred_at=moment,
        subject=message,
        actor=operator,
        issue=issue,
        source=ASK_SOURCE,
    )


def is_ask(event: Event) -> bool:
    """Tell whether an event is an operator's ask.

    Args:
        event: The event.

    Returns:
        True if the local operator asked it through `ask`.
    """
    return event.source == ASK_SOURCE


def ask_ids(wake: Wake) -> tuple[str, ...]:
    """List the asks a wake carries.

    Args:
        wake: The wake.

    Returns:
        The event IDs of its asks, in order; empty if it carries none.
    """
    return tuple(event.event_id for event in wake.events if is_ask(event))


def resolve_ask(ref: str, asks: Sequence[str]) -> str | None:
    """Find the ask a model named in a reply block or a delegation.

    Args:
        ref: The name the model gave: an ask's event ID, its hash, or a prefix of either
            at least `MIN_ASK_PREFIX` characters long.
        asks: The event IDs of the asks it may name.

    Returns:
        The one ask it names, or None if it names none or more than one.
    """
    name = ref.strip()
    if name in asks:
        return name
    if len(name) < MIN_ASK_PREFIX:
        return None
    matches = [
        ask for ask in asks if ask.startswith(name) or ask.partition(":")[2].startswith(name)
    ]
    return matches[0] if len(matches) == 1 else None


def served_asks(refs: Iterable[str], asks: Sequence[str]) -> tuple[str, ...]:
    """Resolve the asks a model named, dropping names that match none.

    Args:
        refs: The names the model gave.
        asks: The event IDs of the asks it may name.

    Returns:
        The asks named, each once, in the order named.
    """
    resolved = (resolve_ask(ref, asks) for ref in refs)
    return tuple(dict.fromkeys(ask for ask in resolved if ask is not None))


def split_reply(text: str, asks: Sequence[str]) -> dict[str, str]:
    """Read the `<reply ask="...">` blocks of a final message, one answer per ask.

    Args:
        text: The final message.
        asks: The event IDs of the asks the turn answered.

    Returns:
        Each named ask's answer, its blocks joined in order; asks without a block, and
        blocks naming no ask, are left out.
    """
    parts: dict[str, list[str]] = {}
    for match in REPLY_BLOCK.finditer(text):
        ask = resolve_ask(match.group(1), asks)
        body = match.group(2).strip()
        if ask is not None and body:
            parts.setdefault(ask, []).append(body)
    return {ask: "\n\n".join(bodies) for ask, bodies in parts.items()}


def together_note(others: int) -> str:
    """Say that a reply came from a turn that answered other requests too.

    Args:
        others: How many other asks the turn answered.

    Returns:
        The note.
    """
    noun = "request" if others == 1 else "requests"
    return f"(Answered in one turn together with {others} other {noun}.)"


def replies_by_ask(text: str, asks: Sequence[str]) -> dict[str, str]:
    """Give each ask of a turn its own part of the turn's final message.

    An ask with a `<reply ask="...">` block gets that block. An ask without one gets the
    text outside every block, or the whole message when there is none or no block named
    any ask. With more than one ask, each reply ends with a note that the turn answered
    the others too.

    Args:
        text: The final message.
        asks: The event IDs of the asks the turn answered.

    Returns:
        Each ask's reply, in the order of `asks`.
    """
    parts = split_reply(text, asks)
    outside = REPLY_BLOCK.sub("", text).strip() if parts else ""
    note = together_note(len(asks) - 1) if len(asks) > 1 else ""
    replies: dict[str, str] = {}
    for ask in asks:
        own = parts.get(ask) or outside or text
        replies[ask] = f"{own}\n\n{note}" if note else own
    return replies


class ReplyRouter:
    """Splits a turn's streamed text between the asks its `<reply>` blocks name.

    Text outside every block goes to every ask, text inside a block only to the ask it
    names, and a block naming none of the turn's asks to nobody. The tags themselves are
    dropped, and a piece that may be the start of one is held until the next arrives.
    """

    def __init__(self, asks: Sequence[str]) -> None:
        """Bind the router to a turn's asks.

        Args:
            asks: The event IDs of the asks the turn answers.
        """
        self._asks = tuple(asks)
        self._held = ""
        self._inside: tuple[str, ...] | None = None

    def feed(self, text: str) -> list[tuple[tuple[str, ...], str]]:
        """Route the next piece of streamed text.

        Args:
            text: The piece.

        Returns:
            The text ready to show, as the asks it goes to and the text, in order; text
            routed to no ask is left out.
        """
        pending = self._held + text
        self._held = ""
        routed: list[tuple[tuple[str, ...], str]] = []
        while pending:
            if self._inside is None:
                pending = self._outside(pending, routed)
            else:
                pending = self._within(pending, self._inside, routed)
        return [(asks, piece) for asks, piece in routed if asks and piece]

    def _outside(self, pending: str, routed: list[tuple[tuple[str, ...], str]]) -> str:
        """Route text outside every block up to the next opening tag.

        Args:
            pending: The text not routed yet.
            routed: Where routed text is added.

        Returns:
            The text still to route.
        """
        start = pending.find("<reply")
        if start == -1:
            keep = _partial(pending, "<reply")
            routed.append((self._asks, pending[: len(pending) - keep]))
            self._held = pending[len(pending) - keep :]
            return ""
        routed.append((self._asks, pending[:start]))
        rest = pending[start:]
        opened = REPLY_OPEN.match(rest)
        if opened is not None:
            ask = resolve_ask(opened.group(1), self._asks)
            self._inside = () if ask is None else (ask,)
            return rest[opened.end() :]
        if ">" not in rest and len(rest) < MAX_OPEN_TAG:
            self._held = rest
            return ""
        routed.append((self._asks, rest[0]))
        return rest[1:]

    def _within(
        self, pending: str, asks: tuple[str, ...], routed: list[tuple[tuple[str, ...], str]]
    ) -> str:
        """Route text inside a block up to its closing tag.

        Args:
            pending: The text not routed yet.
            asks: The asks the block goes to.
            routed: Where routed text is added.

        Returns:
            The text still to route.
        """
        end = pending.find(REPLY_CLOSE)
        if end == -1:
            keep = _partial(pending, REPLY_CLOSE)
            routed.append((asks, pending[: len(pending) - keep]))
            self._held = pending[len(pending) - keep :]
            return ""
        routed.append((asks, pending[:end]))
        self._inside = None
        return pending[end + len(REPLY_CLOSE) :]


def _partial(text: str, tag: str) -> int:
    """Measure how much of a text's end may be the start of a tag.

    Args:
        text: The text.
        tag: The tag.

    Returns:
        The length of the longest end of the text that begins the tag.
    """
    for size in range(min(len(text), len(tag) - 1), 0, -1):
        if tag.startswith(text[-size:]):
            return size
    return 0


def reply_of(result: TurnResult | None) -> tuple[AuditOutcome, str]:
    """Turn a turn's result into the reply an operator reads.

    Args:
        result: The turn's result, or None if the turn raised.

    Returns:
        DONE with the model's final message for a completed turn, otherwise FAILED with
        why the turn ended without one.
    """
    judged = None if result is None else capped(result)
    activity = closing_activity(judged)
    done = judged is not None and judged.outcome is TurnOutcome.COMPLETED
    return (AuditOutcome.DONE if done else AuditOutcome.FAILED), activity.body


def asked_record(event: Event) -> AuditEvent:
    """Build the audit record of an operator's ask.

    Args:
        event: The ask, from `ask_event`.

    Returns:
        A record under `ASK_TOOL` naming who asked and holding the redacted message,
        caused by the ask itself.
    """
    return AuditEvent(
        agent_id=event.agent_id,
        tool=ASK_TOOL,
        outcome=AuditOutcome.DONE,
        at=event.occurred_at,
        target=(event.actor or OPERATOR).name,
        detail=redact_text(event.subject),
        cause=(event.event_id,),
    )


def with_absorbed(wake: Wake, result: TurnResult) -> Wake:
    """Extend a turn's wake with the events delivered into the turn while it ran.

    Args:
        wake: The wake the turn started from.
        result: The turn's result.

    Returns:
        The wake with the absorbed events after its own, so a reply names them as cause.
    """
    if not result.absorbed:
        return wake
    return replace(wake, events=(*wake.events, *result.absorbed))


def _asker(wake: Wake) -> Actor:
    """Name who asked the first ask a wake carries.

    Args:
        wake: The wake.

    Returns:
        The first ask's actor, or the local operator if it names none.
    """
    for event in wake.events:
        if is_ask(event) and event.actor is not None:
            return event.actor
    return OPERATOR


def _system_now() -> datetime:
    """Read the current time.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


class OperatorReplyRuntime:
    """A `Runtime` that records the reply to every operator ask a turn answers.

    A turn whose wake carries an ask records the model's final message, or why the turn
    ended without one, under `REPLY_TOOL`, caused by the wake's events, so whoever asked
    can find the reply by the ask's event ID. An ask delivered into a running turn is
    answered by that turn's reply in the same way. A completed turn that answered several
    asks records one reply per ask, each caused by its own ask and the wake's other
    events and holding only that ask's part of the final message.
    """

    def __init__(
        self,
        inner: Runtime,
        audit: AuditSink,
        redactor: Redactor | None = None,
        *,
        clock: Callable[[], datetime] = _system_now,
    ) -> None:
        """Wrap a runtime.

        Args:
            inner: The runtime that runs each turn.
            audit: Where replies are recorded.
            redactor: Exact secret values to mask in each reply.
            clock: Returns the current time.
        """
        self._inner = inner
        self._audit = audit
        self._redactor = redactor
        self._clock = clock

    async def preflight(self) -> RuntimeStatus:
        """Check the inner runtime.

        Returns:
            The inner runtime's status.
        """
        return await self._inner.preflight()

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Run a turn, then record its reply if the wake or the turn's absorbed events ask.

        Args:
            wake: The wake to handle.
            session: The session to resume, or None to start one.

        Returns:
            The inner runtime's result.
        """
        if not ask_ids(wake):
            result = await self._inner.run_turn(wake, session)
            if any(is_ask(event) for event in result.absorbed):
                await self._reply(with_absorbed(wake, result), result)
            return result
        try:
            result = await self._inner.run_turn(wake, session)
        except asyncio.CancelledError:
            await self._reply(wake, None, STOPPED_REPLY)
            raise
        except BaseException:
            await self._reply(wake, None)
            raise
        await self._reply(with_absorbed(wake, result), result)
        return result

    async def _reply(
        self, wake: Wake, result: TurnResult | None, reason: str | None = None
    ) -> None:
        """Record the reply a turn gave, logging rather than raising if that fails.

        Args:
            wake: The wake the turn handled.
            result: The turn's result, or None if the turn raised or was cancelled.
            reason: Why the turn ended without a reply, in place of the usual account.
        """
        outcome, text = reply_of(result)
        if reason is not None:
            text = reason
        at = self._clock()
        asks = ask_ids(wake)
        cause = tuple(event.event_id for event in wake.events)
        if outcome is AuditOutcome.DONE and len(asks) > 1:
            others = tuple(event_id for event_id in cause if event_id not in asks)
            replies = replies_by_ask(text, asks)
            records = [
                self._record(wake, outcome, at, replies[ask], (ask, *others)) for ask in asks
            ]
        else:
            records = [self._record(wake, outcome, at, text, cause)]
        for record in records:
            try:
                await self._audit.record(record)
            except Exception:
                logger.exception("recording the reply to an operator ask failed")

    def _record(
        self,
        wake: Wake,
        outcome: AuditOutcome,
        at: datetime,
        text: str,
        cause: tuple[str, ...],
    ) -> AuditEvent:
        """Build the audit record of one reply.

        Args:
            wake: The wake the turn handled.
            outcome: Whether the turn completed.
            at: When the reply was given.
            text: The reply.
            cause: The asks it answers and the other events of the wake.

        Returns:
            A record under `REPLY_TOOL`, its text redacted.
        """
        return AuditEvent(
            agent_id=wake.agent_id,
            tool=REPLY_TOOL,
            outcome=outcome,
            at=at,
            target=_asker(wake).name,
            detail=redact_text(text, self._redactor),
            cause=cause,
        )
