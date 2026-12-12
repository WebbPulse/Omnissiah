"""Tests for posting SME follow-up turns into the chat threads that started them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.core.ask import ask_event
from omnissiah.core.delegation import DelegationAnswer
from omnissiah.core.models import AgentId, TurnOutcome, TurnResult, Wake
from omnissiah.core.rewake import Rewake
from omnissiah.local.chat_follow_ups import ChatFollowUps
from omnissiah.local.chat_store import (
    ChatTurn,
    DelegationRecord,
    SmeRef,
    SqliteChatStore,
    ToolKey,
    TurnState,
)

if TYPE_CHECKING:
    from pathlib import Path

    from omnissiah.core.models import Event

pytestmark = [pytest.mark.anyio, pytest.mark.component]

ROOT: Final = AgentId("root")
PROJECT: Final = AgentId("project-OMNI")
NOW: Final = datetime(2026, 12, 11, 9, tzinfo=UTC)


def _completed(agent_id: AgentId, summary: str, absorbed: tuple[Event, ...] = ()) -> TurnResult:
    """Build a completed turn's result.

    Args:
        agent_id: The SME that ran it.
        summary: Its final message.
        absorbed: Events delivered into it while it ran.

    Returns:
        The result.
    """
    return TurnResult(
        agent_id=agent_id,
        outcome=TurnOutcome.COMPLETED,
        session=None,
        cost_micro_usd=0,
        summary=summary,
        absorbed=absorbed,
    )


async def _asked(store: SqliteChatStore, message: str, at: datetime) -> tuple[str, Event]:
    """Start a chat thread with one ask to the root.

    Args:
        store: The chat store.
        message: What was asked.
        at: When.

    Returns:
        The thread's ID and the ask.
    """
    thread = await store.create_thread(None)
    ask = ask_event(ROOT, at, message)
    await store.start_turn(
        ChatTurn(
            turn_id=ask.event_id,
            thread_id=thread.id,
            agent_id=ROOT,
            message=message,
            asked_at=at,
            state=TurnState.RUNNING,
            stream_seq=0,
        )
    )
    return thread.id, ask


async def _replies(store: SqliteChatStore, thread_id: str) -> list[str]:
    """Read the assistant and system messages of a thread.

    Args:
        store: The chat store.
        thread_id: The thread.

    Returns:
        Their texts, oldest first.
    """
    messages = await store.messages(thread_id)
    return [message.text for message in messages if message.role in {"assistant", "system"}]


async def test_a_rewake_from_a_chat_turn_posts_its_follow_up_into_the_thread(
    tmp_path: Path,
) -> None:
    """The reply of a turn woken by `wake_me_in` lands in the thread whose ask asked for it."""
    store = SqliteChatStore(tmp_path)
    follow_ups = ChatFollowUps(store, lambda: NOW)
    thread_id, ask = await _asked(store, "merge it once CI passes", NOW)
    rewake = Rewake(agent_id=ROOT, due_at=NOW + timedelta(hours=1), note="check CI")
    await follow_ups.settle(Wake(ROOT, (ask,)), _completed(ROOT, "watching CI"), (rewake,))
    assert await _replies(store, thread_id) == []
    later = rewake.due_at + timedelta(hours=1)
    second = Rewake(agent_id=ROOT, due_at=later, note="check again")
    await follow_ups.settle(rewake.wake, _completed(ROOT, "CI still running"), (second,))
    await follow_ups.settle(second.wake, _completed(ROOT, "CI is green, merged"), ())
    assert await _replies(store, thread_id) == [
        f"Follow-up from {ROOT}: check CI\n\nCI still running",
        f"Follow-up from {ROOT}: check again\n\nCI is green, merged",
    ]
    unlinked = Rewake(ROOT, later + timedelta(hours=1), "unlinked")
    await follow_ups.settle(unlinked.wake, _completed(ROOT, "x"), ())
    assert len(await _replies(store, thread_id)) == 2
    store.close()


async def test_a_delegated_rewake_reports_into_the_delegating_thread(tmp_path: Path) -> None:
    """A rewake asked for by a delegated SME finds the thread through its delegation."""
    store = SqliteChatStore(tmp_path)
    follow_ups = ChatFollowUps(store, lambda: NOW)
    thread_id, ask = await _asked(store, "ask OMNI to watch the deploy", NOW)
    delegated = ask_event(PROJECT, NOW + timedelta(seconds=1), "watch the deploy")
    record = DelegationRecord(
        delegation_id=delegated.event_id,
        sme=SmeRef(id=PROJECT, name="Omnissiah", kind="project"),
        task="watch the deploy",
    )
    await store.record_delegation(
        ToolKey(thread_id=thread_id, turn_id=ask.event_id, call_id=delegated.event_id),
        lambda _: record,
    )
    rewake = Rewake(agent_id=PROJECT, due_at=NOW + timedelta(minutes=30), note="deploy check")
    await follow_ups.settle(Wake(PROJECT, (delegated,)), _completed(PROJECT, "ok"), (rewake,))
    await follow_ups.settle(rewake.wake, None, ())
    messages = await store.messages(thread_id)
    (failed,) = [message for message in messages if message.role == "system"]
    assert failed.text.startswith(f"Follow-up from {PROJECT}: deploy check\n\n")
    assert failed.turn_id == rewake.event.event_id
    store.close()


async def test_a_follow_up_taken_with_a_new_ask_in_its_thread_is_not_posted_twice(
    tmp_path: Path,
) -> None:
    """When the follow-up rides along with a new ask from its thread, the ask's reply covers it."""
    store = SqliteChatStore(tmp_path)
    follow_ups = ChatFollowUps(store, lambda: NOW)
    thread_id, ask = await _asked(store, "check back in an hour", NOW)
    other_id, other = await _asked(store, "and tell me here too", NOW + timedelta(seconds=1))
    rewake = Rewake(agent_id=ROOT, due_at=NOW + timedelta(hours=1), note="hourly check")
    await follow_ups.settle(Wake(ROOT, (ask, other)), _completed(ROOT, "will do"), (rewake,))
    again = ask_event(ROOT, rewake.due_at, "anything yet?")
    await store.start_turn(
        ChatTurn(
            turn_id=again.event_id,
            thread_id=thread_id,
            agent_id=ROOT,
            message="anything yet?",
            asked_at=rewake.due_at,
            state=TurnState.RUNNING,
            stream_seq=0,
        )
    )
    absorbed = _completed(ROOT, "all clear", absorbed=(again,))
    await follow_ups.settle(rewake.wake, absorbed, ())
    assert await _replies(store, thread_id) == []
    posted = [f"Follow-up from {ROOT}: hourly check\n\nall clear"]
    assert await _replies(store, other_id) == posted
    store.close()


async def test_an_open_delegation_is_marked_answered_when_its_reply_arrives(
    tmp_path: Path,
) -> None:
    """A delegation left open in a thread records its reply there once, with an event."""
    store = SqliteChatStore(tmp_path)
    follow_ups = ChatFollowUps(store, lambda: NOW)
    thread_id, ask = await _asked(store, "ask OMNI when v2 ships", NOW)
    delegated = ask_event(PROJECT, NOW + timedelta(seconds=1), "when does v2 ship?")
    record = DelegationRecord(
        delegation_id=delegated.event_id,
        sme=SmeRef(id=PROJECT, name="Omnissiah", kind="project"),
        task="when does v2 ship?",
        status="open",
    )
    await store.record_delegation(
        ToolKey(thread_id=thread_id, turn_id=ask.event_id, call_id=delegated.event_id),
        lambda _: record,
    )
    seq = await store.last_seq()
    await follow_ups.answered(delegated.event_id, DelegationAnswer(ok=True, text="Friday"))
    (message,) = [message for message in await store.messages(thread_id) if message.delegation]
    assert message.delegation is not None
    assert message.delegation.status == "answered"
    assert message.delegation.result_summary == "Friday"
    assert not message.delegation.is_error
    events = await store.events(thread_id, after=seq)
    assert [event.event.type for event in events] == ["delegation.completed"]
    await follow_ups.answered(delegated.event_id, DelegationAnswer(ok=True, text="again"))
    assert await store.events(thread_id, after=seq) == events
    store.close()
