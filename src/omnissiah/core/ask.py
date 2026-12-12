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
    from collections.abc import Awaitable, Callable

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
    "your reply. Act only within your normal rules and autonomy."
)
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
    answered by that turn's reply in the same way.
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
        record = AuditEvent(
            agent_id=wake.agent_id,
            tool=REPLY_TOOL,
            outcome=outcome,
            at=self._clock(),
            target=_asker(wake).name,
            detail=redact_text(text, self._redactor),
            cause=tuple(event.event_id for event in wake.events),
        )
        try:
            await self._audit.record(record)
        except Exception:
            logger.exception("recording the reply to an operator ask failed")
