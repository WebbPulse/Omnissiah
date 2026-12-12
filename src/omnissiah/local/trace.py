"""One time-ordered timeline of what the local deployment did for a thread, issue or SME.

`omnissiah trace` joins the local stores by event ID. A chat thread's asks are the events
that woke the root; each delegation's ID is the event that woke its target, and its cause
holds the events that woke the turn that sent it; each reply delivered to a caller is an
event of its own tied to its delegation; and each follow-up re-wake is tied to the asks it
follows up on. Starting from a thread's asks, or from the events about an issue, the
trace follows those links until no new event turns up, so a chat thread's trace takes in
every downstream SME's turns. It then reads the chat history, the delegations, the
journal of wakes and turns, and the audited tool calls for that event set, and sorts them
by time. An SME's trace reads that SME's rows directly instead.

`errors` groups the failed tool calls in the audit trail by tool and error message.
"""

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final, cast

from omnissiah.core.models import AuditOutcome, TurnOutcome, WakeReason
from omnissiah.local.audit_store import AuditEntry, AuditReader
from omnissiah.local.chat_chain import reach
from omnissiah.local.chat_store import ChatMessage, SqliteChatStore
from omnissiah.local.config_service import View
from omnissiah.local.delegation_store import DelegationEntry, SqliteDelegationStore
from omnissiah.local.journal_store import JournalEntry, JournalKind, JournalReader

ISSUE_KEY: Final = re.compile(r"^[A-Z][A-Z0-9]*-\d+$")
SINCE_PATTERN: Final = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$")
SINCE_UNITS: Final = {
    "s": timedelta(seconds=1),
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
}
TEXT_LIMIT: Final = 160
SUBAGENT_TOOL: Final = "spawn_subagent"
PULL_REQUEST_TOOL: Final = "open_pull_request"
OPERATOR: Final = "operator"
MICRO_USD: Final = 1_000_000


class TargetKind(StrEnum):
    """What a trace target names.

    Attributes:
        THREAD: A chat thread.
        ISSUE: A tracker issue.
        AGENT: An SME.
    """

    THREAD = "thread"
    ISSUE = "issue"
    AGENT = "agent"


class TraceKind(StrEnum):
    """What one timeline item records.

    Attributes:
        CHAT_ASKED: The operator asked in a chat thread.
        CHAT_REPLIED: An SME's message in a chat thread.
        DELEGATION_OPENED: An SME delegated to another.
        DELEGATION_ANSWERED: A delegation's reply came back.
        WAKE_QUEUED: A wake was enqueued.
        WAKE_CLAIMED: A wake was leased to run a turn.
        WAKE_COMPLETED: A leased wake was handled and dropped.
        WAKE_RELEASED: A leased wake went back to the queue.
        WAKE_DEFERRED: A failed wake's own events were held back until a retry time.
        TURN_STARTED: A turn began.
        TURN_SETTLED: A turn ended.
        TOOL_CALL: An audited tool call.
        SUBAGENT_SPAWNED: An SME started a subagent.
        SUBAGENT_FINISHED: A subagent finished and woke its SME.
        PR_OPENED: An SME opened a pull request.
    """

    CHAT_ASKED = "chat.asked"
    CHAT_REPLIED = "chat.replied"
    DELEGATION_OPENED = "delegation.opened"
    DELEGATION_ANSWERED = "delegation.answered"
    WAKE_QUEUED = "wake.queued"
    WAKE_CLAIMED = "wake.claimed"
    WAKE_COMPLETED = "wake.completed"
    WAKE_RELEASED = "wake.released"
    WAKE_DEFERRED = "wake.deferred"
    TURN_STARTED = "turn.started"
    TURN_SETTLED = "turn.settled"
    TOOL_CALL = "tool.call"
    SUBAGENT_SPAWNED = "subagent.spawned"
    SUBAGENT_FINISHED = "subagent.finished"
    PR_OPENED = "pr.opened"


JOURNAL_KINDS: Final = {
    JournalKind.WAKE_QUEUED: TraceKind.WAKE_QUEUED,
    JournalKind.WAKE_CLAIMED: TraceKind.WAKE_CLAIMED,
    JournalKind.WAKE_COMPLETED: TraceKind.WAKE_COMPLETED,
    JournalKind.WAKE_RELEASED: TraceKind.WAKE_RELEASED,
    JournalKind.WAKE_DEFERRED: TraceKind.WAKE_DEFERRED,
    JournalKind.TURN_STARTED: TraceKind.TURN_STARTED,
    JournalKind.TURN_SETTLED: TraceKind.TURN_SETTLED,
}


class TraceItem(View):
    """One step on the timeline.

    Attributes:
        at: When it happened.
        kind: What it records.
        agent_id: The SME it is about, or `operator` for the operator's own message.
        text: What happened, shortened.
        failed: Whether it went wrong, so the timeline highlights it.
        issue: The tracker issue it concerns, if known.
    """

    at: datetime
    kind: TraceKind
    agent_id: str
    text: str
    failed: bool = False
    issue: str | None = None


class Trace(View):
    """A target's timeline.

    Attributes:
        target: What was traced.
        target_kind: Whether the target is a thread, an issue or an SME.
        items: The steps, oldest first.
    """

    target: str
    target_kind: TargetKind
    items: tuple[TraceItem, ...]


class ErrorGroup(View):
    """The failed calls of one tool that failed the same way.

    Attributes:
        tool: The tool.
        error: How it failed.
        count: How many calls failed this way.
        latest_at: When the latest one did.
        agent_id: The SME that made the latest one.
        issue: The issue the latest one named, if any.
    """

    tool: str
    error: str
    count: int
    latest_at: datetime
    agent_id: str
    issue: str | None


class ErrorReport(View):
    """Failed tool calls, grouped.

    Attributes:
        since: The start of the window read.
        groups: The groups, the most frequent first.
    """

    since: datetime
    groups: tuple[ErrorGroup, ...]


@dataclass(frozen=True, slots=True)
class TraceSources:
    """The local stores a trace reads.

    Attributes:
        chat: Chat threads and their asks.
        delegations: Delegations and the reply events tied to them.
        journal: Wakes and turns.
        audit: Audited tool calls.
    """

    chat: SqliteChatStore
    delegations: SqliteDelegationStore
    journal: JournalReader
    audit: AuditReader


def parse_since(text: str) -> timedelta:
    """Read a window such as `30m`, `1h` or `2d`.

    Args:
        text: A whole number followed by `s`, `m`, `h`, `d` or `w`.

    Returns:
        The window.

    Raises:
        ValueError: If the text is not such a window.
    """
    match = SINCE_PATTERN.match(text)
    if match is None:
        msg = f"cannot read {text!r} as a window: use a number and s, m, h, d or w, like 1h"
        raise ValueError(msg)
    return int(match.group(1)) * SINCE_UNITS[match.group(2)]


def _clip(text: str) -> str:
    """Shorten text to one line of at most `TEXT_LIMIT` characters.

    Args:
        text: The text.

    Returns:
        The text, on one line, cut with an ellipsis if it was longer.
    """
    flat = " ".join(text.split())
    return flat if len(flat) <= TEXT_LIMIT else f"{flat[: TEXT_LIMIT - 1]}…"


async def target_kind(sources: TraceSources, target: str) -> TargetKind:
    """Decide what a trace target names.

    Args:
        sources: The stores.
        target: An issue key, a chat thread ID or an SME's agent ID.

    Returns:
        An issue for an issue key, a thread for a known thread ID, and an SME otherwise.
    """
    if ISSUE_KEY.match(target):
        return TargetKind.ISSUE
    if await sources.chat.thread(target) is not None:
        return TargetKind.THREAD
    return TargetKind.AGENT


async def expand(sources: TraceSources, seeds: Iterable[str]) -> frozenset[str]:
    """Follow delegations, replies and follow-ups out from some events until none are new.

    Args:
        sources: The stores.
        seeds: The events to start from.

    Returns:
        The seeds and every event and delegation reached from them.
    """
    return await reach(sources.chat, sources.delegations, seeds)


def _chat_items(
    messages: Iterable[ChatMessage], agents: Mapping[str, str], since: datetime | None
) -> list[TraceItem]:
    """Turn a thread's operator asks and SME replies into timeline items.

    Args:
        messages: The thread's history.
        agents: The SME each ask went to, and the SME each wake woke, by turn or event ID;
            a reply that names its SME is credited to it instead.
        since: Drop messages older than this, if given.

    Returns:
        The items.
    """
    items: list[TraceItem] = []
    for message in messages:
        if since is not None and message.created_at < since:
            continue
        if message.role == "user":
            items.append(
                TraceItem(
                    at=message.created_at,
                    kind=TraceKind.CHAT_ASKED,
                    agent_id=OPERATOR,
                    text=f"to {agents.get(message.turn_id, '?')}: {_clip(message.text)}",
                )
            )
        elif message.role == "assistant" and message.text:
            cost = "" if message.cost_usd is None else f" (${message.cost_usd:.4f})"
            items.append(
                TraceItem(
                    at=message.created_at,
                    kind=TraceKind.CHAT_REPLIED,
                    agent_id=message.agent_id or agents.get(message.turn_id, "?"),
                    text=f"{_clip(message.text)}{cost}",
                )
            )
    return items


def _delegation_items(
    entries: Iterable[DelegationEntry], since: datetime | None
) -> list[TraceItem]:
    """Turn delegations into an opened item and, once answered, an answered item.

    Args:
        entries: The delegations.
        since: Drop steps older than this, if given.

    Returns:
        The items.
    """
    items: list[TraceItem] = []
    for entry in entries:
        if since is None or entry.sent_at >= since:
            items.append(
                TraceItem(
                    at=entry.sent_at,
                    kind=TraceKind.DELEGATION_OPENED,
                    agent_id=entry.caller,
                    text=f"{entry.kind.value} to {entry.target}: {_clip(entry.request)}",
                )
            )
        answered = entry.answered_at
        if answered is None or entry.answer is None or (since is not None and answered < since):
            continue
        verdict = "ok" if entry.answer.ok else "failed"
        items.append(
            TraceItem(
                at=answered,
                kind=TraceKind.DELEGATION_ANSWERED,
                agent_id=entry.target,
                text=f"{verdict} to {entry.caller}: {_clip(entry.answer.text)}",
                failed=not entry.answer.ok,
            )
        )
    return items


def _settled_text(detail: Mapping[str, object]) -> tuple[str, bool]:
    """Describe how a turn ended.

    Args:
        detail: The journal row's detail.

    Returns:
        The text, and whether the turn ended in anything but completion.
    """
    outcome = str(detail.get("outcome", "?"))
    parts = [outcome]
    cost = detail.get("cost_micro_usd")
    if isinstance(cost, int):
        parts.append(f"${cost / MICRO_USD:.4f}")
    error = detail.get("error")
    if error:
        parts.append(str(error))
    notes = detail.get("notes")
    if isinstance(notes, list) and notes:
        parts.append(_clip("; ".join(str(note) for note in cast("list[object]", notes))))
    return ", ".join(parts), outcome != TurnOutcome.COMPLETED.value


def _strings(value: object) -> list[str]:
    """Read a JSON list of strings, tolerating anything else as empty.

    Args:
        value: The decoded JSON value.

    Returns:
        The strings.
    """
    if not isinstance(value, list):
        return []
    return [str(item) for item in cast("list[object]", value)]


def _journal_item(entry: JournalEntry) -> TraceItem:
    """Turn one journal row into a timeline item.

    Args:
        entry: The row.

    Returns:
        The item.
    """
    kind = JOURNAL_KINDS[entry.kind]
    detail = entry.detail
    failed = False
    if entry.kind is JournalKind.WAKE_QUEUED:
        reasons = _strings(detail.get("reasons"))
        subjects = _strings(detail.get("subjects"))
        if WakeReason.SUBAGENT_FINISHED.value in reasons:
            kind = TraceKind.SUBAGENT_FINISHED
        text = ", ".join(
            f"{reason}: {subject}" if subject else reason
            for reason, subject in zip(reasons, subjects or [""] * len(reasons), strict=False)
        )
        if detail.get("not_before"):
            text = f"{text} (not before {detail['not_before']})"
    elif entry.kind is JournalKind.WAKE_CLAIMED:
        text = f"by {detail.get('holder', '?')}"
    elif entry.kind is JournalKind.WAKE_RELEASED:
        retry = detail.get("retry_at")
        text = "retry now" if retry is None else f"retry at {retry}"
    elif entry.kind is JournalKind.WAKE_DEFERRED:
        text = f"failed; retry at {detail.get('retry_at', '?')}"
    elif entry.kind is JournalKind.TURN_STARTED:
        session = detail.get("session")
        text = "new session" if session is None else f"session {session}"
    elif entry.kind is JournalKind.TURN_SETTLED:
        text, failed = _settled_text(detail)
    else:
        text = ""
    events = ", ".join(entry.event_ids)
    return TraceItem(
        at=entry.at,
        kind=kind,
        agent_id=entry.agent_id,
        text=_clip(f"{text} [{events}]" if text else f"[{events}]"),
        failed=failed,
        issue=entry.issues[0] if entry.issues else None,
    )


def _audit_item(entry: AuditEntry) -> TraceItem:
    """Turn one audited tool call into a timeline item.

    Args:
        entry: The call.

    Returns:
        The item, failed when the call failed.
    """
    kind = TraceKind.TOOL_CALL
    if entry.tool == SUBAGENT_TOOL:
        kind = TraceKind.SUBAGENT_SPAWNED
    elif entry.tool == PULL_REQUEST_TOOL:
        kind = TraceKind.PR_OPENED
    text = f"{entry.tool} {entry.outcome.value}"
    if entry.target:
        text = f"{text} {entry.target}"
    if entry.detail:
        text = f"{text}: {entry.detail}"
    return TraceItem(
        at=entry.at,
        kind=kind,
        agent_id=entry.agent_id,
        text=_clip(text),
        failed=entry.outcome is AuditOutcome.FAILED,
        issue=entry.issue,
    )


def _unique[T](entries: Iterable[T], key: Callable[[T], int]) -> list[T]:
    """Drop entries whose key was seen before.

    Args:
        entries: The entries.
        key: Names an entry.

    Returns:
        The entries, each once, in their first order.
    """
    seen: set[int] = set()
    kept: list[T] = []
    for entry in entries:
        if key(entry) not in seen:
            seen.add(key(entry))
            kept.append(entry)
    return kept


async def trace(sources: TraceSources, target: str, *, since: datetime | None = None) -> Trace:
    """Build a target's timeline.

    Args:
        sources: The stores.
        target: A chat thread ID, an issue key or an SME's agent ID.
        since: Keep only steps at or after this time, if given.

    Returns:
        The timeline, oldest first.
    """
    kind = await target_kind(sources, target)
    items: list[TraceItem] = []
    journal: list[JournalEntry] = []
    audit: list[AuditEntry] = []
    agents: dict[str, str] = {}
    if kind is TargetKind.AGENT:
        journal.extend(await sources.journal.entries(since=since, agent=target))
        audit.extend(await sources.audit.search(since=since, agent=target))
        delegations = await sources.delegations.of_agent(target, since=since)
    else:
        if kind is TargetKind.THREAD:
            turns = await sources.chat.turns_of(target)
            seeds: set[str] = {turn.turn_id for turn in turns}
            agents.update((turn.turn_id, turn.agent_id) for turn in turns)
        else:
            journal.extend(await sources.journal.entries(since=since, issue=target))
            audit.extend(await sources.audit.search(since=since, issue=target))
            seeds = {event for entry in journal for event in entry.event_ids}
            seeds.update(event for entry in audit for event in entry.cause)
        events = await expand(sources, seeds)
        journal.extend(await sources.journal.entries(since=since, events=events))
        audit.extend(await sources.audit.search(since=since, causes=events))
        delegations = await sources.delegations.involving(events)
        if kind is TargetKind.THREAD:
            for entry in journal:
                for event_id in entry.event_ids:
                    agents.setdefault(event_id, entry.agent_id)
            items.extend(_chat_items(await sources.chat.messages(target), agents, since))
    items.extend(_delegation_items(delegations, since))
    items.extend(_journal_item(entry) for entry in _unique(journal, lambda entry: entry.seq))
    items.extend(_audit_item(entry) for entry in _unique(audit, lambda entry: entry.seq))
    ordered = sorted(enumerate(items), key=lambda pair: (pair[1].at, pair[0]))
    return Trace(target=target, target_kind=kind, items=tuple(item for _, item in ordered))


async def errors(audit: AuditReader, since: datetime) -> ErrorReport:
    """Group the failed tool calls since a time by tool and error message.

    Args:
        audit: The audit trail.
        since: The start of the window.

    Returns:
        The groups, the most frequent first, then the most recent.
    """
    failed = await audit.search(since=since, outcome=AuditOutcome.FAILED)
    grouped: dict[tuple[str, str], list[AuditEntry]] = {}
    for entry in failed:
        grouped.setdefault((entry.tool, entry.detail), []).append(entry)
    groups = [
        ErrorGroup(
            tool=tool,
            error=error,
            count=len(entries),
            latest_at=entries[-1].at,
            agent_id=entries[-1].agent_id,
            issue=entries[-1].issue,
        )
        for (tool, error), entries in grouped.items()
    ]
    groups.sort(key=lambda group: (-group.count, -group.latest_at.timestamp()))
    return ErrorReport(since=since, groups=tuple(groups))


def format_trace(result: Trace) -> list[str]:
    """Render a timeline as text lines, marking failed steps with `!!`.

    Args:
        result: The timeline.

    Returns:
        A heading line, then one line per step.
    """
    lines = [f"trace of {result.target_kind.value} {result.target}: {len(result.items)} steps"]
    for item in result.items:
        mark = "!!" if item.failed else "  "
        issue = f" {item.issue}" if item.issue else ""
        lines.append(
            f"{item.at:%Y-%m-%d %H:%M:%S} {mark} {item.kind.value:<19} {item.agent_id}{issue}"
            f"  {item.text}"
        )
    return lines


def format_errors(report: ErrorReport) -> list[str]:
    """Render grouped failures as text lines.

    Args:
        report: The groups.

    Returns:
        A heading line, then one line per group.
    """
    if not report.groups:
        return [f"no failed tool calls since {report.since:%Y-%m-%d %H:%M:%S}"]
    lines = [f"failed tool calls since {report.since:%Y-%m-%d %H:%M:%S}"]
    for group in report.groups:
        issue = f" {group.issue}" if group.issue else ""
        lines.append(
            f"{group.count:>5}x {group.tool}: {_clip(group.error) or '(no message)'}"
            f"  latest {group.latest_at:%Y-%m-%d %H:%M:%S} {group.agent_id}{issue}"
        )
    return lines
