"""Tests for a burst of chat threads whose asks the root answers in one combined turn."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.core.ask import (
    OperatorReplyRuntime,
    ReplyRouter,
    TurnEvent,
    TurnEventKind,
    ask_event,
    ask_ids,
    replies_by_ask,
    resolve_ask,
    together_note,
)
from omnissiah.core.delegation import DelegationChain, delegate
from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import AgentId, TurnOutcome, TurnResult, Wake
from omnissiah.core.registry import ChangeKind, Sme, SmeChange, SmeStatus
from omnissiah.local.audit_store import SqliteAuditSink
from omnissiah.local.chat_follow_ups import ChatFollowUps
from omnissiah.local.chat_store import ChatTurn, MessageDelta, SqliteChatStore, TurnState
from omnissiah.local.delegate import LocalDelegations, LocalDelegator
from omnissiah.local.delegation_store import SqliteDelegationStore
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.turn_stream import SqliteTurnStream, StreamObservers
from tests.fakes import InMemoryAuditSink
from tests.test_delegation import DIRECTORY, MODULES
from tests.test_delegation import ROOT as WORKSPACE
from tests.test_local_chat import FAST, NOW, ScriptedRuntime, fast_chat, install, logged

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from omnissiah.core.delegation import DelegationDirectory
    from omnissiah.core.models import Event

pytestmark = [pytest.mark.anyio, pytest.mark.component]

QUESTIONS: Final = ("when does v2 ship?", "who owns billing?", "is CI green?")
ANSWERS: Final = ("v2 ships Friday.", "Billing belongs to the shop team.", "CI is green.")
DELEGATION_KINDS: Final = frozenset(
    {TurnEventKind.DELEGATION_STARTED, TurnEventKind.DELEGATION_COMPLETED}
)

type Script = Callable[[tuple[str, ...]], tuple[tuple[TurnEvent, ...], str]]


def _blocks(asks: tuple[str, ...], answers: tuple[str, ...]) -> str:
    """Write a final message with one reply block per ask.

    Args:
        asks: The asks' event IDs.
        answers: Each ask's answer.

    Returns:
        The final message.
    """
    return "".join(
        f'<reply ask="{ask}">{answer}</reply>' for ask, answer in zip(asks, answers, strict=True)
    )


def _pieces(text: str, size: int) -> tuple[TurnEvent, ...]:
    """Cut text into streamed text events.

    Args:
        text: The text.
        size: The length of each piece.

    Returns:
        The events, in order.
    """
    return tuple(
        TurnEvent(kind=TurnEventKind.TEXT, text=text[start : start + size])
        for start in range(0, len(text), size)
    )


async def _serve_burst(data_dir: Path, script: Script) -> Wake:
    """Act as `omnissiah up` for one combined wake: claim it, stream it and answer it.

    Args:
        data_dir: The data directory.
        script: Given the wake's asks, what the turn streams and its final message.

    Returns:
        The wake the turn handled.
    """
    queue = SqliteLockQueue(data_dir)
    stream = SqliteTurnStream(data_dir)
    audit = SqliteAuditSink(data_dir)
    try:
        lease = None
        while lease is None:
            lease = await queue.claim("worker", timedelta(minutes=1))
            if lease is None:
                await asyncio.sleep(FAST.total_seconds())
        events, reply = script(ask_ids(lease.wake))
        observer = await StreamObservers(stream)(lease.wake)
        assert observer is not None
        for event in events:
            await observer.emit(event)
        await OperatorReplyRuntime(ScriptedRuntime(reply), audit).run_turn(lease.wake, None)
        await queue.complete(lease)
        return lease.wake
    finally:
        queue.close()
        stream.close()
        audit.close()


async def test_a_burst_of_threads_gets_one_reply_each_from_one_turn(tmp_path: Path) -> None:
    """Asks from several threads share one turn, yet each thread sees only its own reply."""
    chat = fast_chat(await install(tmp_path))
    try:
        threads = [await chat.create_thread(None) for _ in QUESTIONS]
        accepted = [
            await chat.post(thread.id, question)
            for thread, question in zip(threads, QUESTIONS, strict=True)
        ]

        def script(asks: tuple[str, ...]) -> tuple[tuple[TurnEvent, ...], str]:
            """Answer each ask in its own block, one named by its hash, in small pieces."""
            names = (asks[0], asks[1].partition(":")[2][:12], *asks[2:])
            final = _blocks(names, ANSWERS)
            return _pieces(final, 7), final

        wake = await _serve_burst(tmp_path / "data", script)
        await chat.drain()
        assert ask_ids(wake) == tuple(turn.turn_id for turn in accepted)
        note = together_note(len(QUESTIONS) - 1)
        for thread, answer in zip(threads, ANSWERS, strict=True):
            messages = (await chat.messages(thread.id)).messages
            replies = [message.text for message in messages if message.role == "assistant"]
            assert replies == [f"{answer}\n\n{note}"]
            streamed = [
                item.event.text
                for item in await logged(chat, thread.id)
                if isinstance(item.event, MessageDelta)
            ]
            assert "".join(streamed) == answer
    finally:
        await chat.aclose()


async def test_a_burst_reply_without_blocks_reaches_every_thread(tmp_path: Path) -> None:
    """A final message that names no ask is shown in full to every thread, with a note."""
    chat = fast_chat(await install(tmp_path))
    try:
        threads = [await chat.create_thread(None) for _ in QUESTIONS[:2]]
        for thread, question in zip(threads, QUESTIONS, strict=False):
            await chat.post(thread.id, question)

        def script(asks: tuple[str, ...]) -> tuple[tuple[TurnEvent, ...], str]:
            """Answer both asks in one message."""
            del asks
            return (), "Friday, and the shop team."

        await _serve_burst(tmp_path / "data", script)
        await chat.drain()
        for thread in threads:
            messages = (await chat.messages(thread.id)).messages
            [reply] = [message.text for message in messages if message.role == "assistant"]
            assert reply == f"Friday, and the shop team.\n\n{together_note(1)}"
    finally:
        await chat.aclose()


async def _register(registry: SqliteRegistryStore) -> None:
    """Register the project SME delegations go to.

    Args:
        registry: The SME registry.
    """
    sme = Sme(
        agent_id=MODULES,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "P1"),
        name="Modules",
        status=SmeStatus.DORMANT,
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        scope_ids=("modules",),
    )
    await registry.apply([SmeChange(kind=ChangeKind.CREATED, after=sme)])


async def _directory() -> DelegationDirectory:
    """Read the delegation tree.

    Returns:
        The tree of the delegation tests.
    """
    return DIRECTORY


async def _asked(store: SqliteChatStore, message: str, offset: int) -> tuple[str, Event]:
    """Start a chat thread with one ask to the workspace SME.

    Args:
        store: The chat store.
        message: What was asked.
        offset: Seconds after `NOW` it was asked.

    Returns:
        The thread's ID and the ask.
    """
    at = NOW + timedelta(seconds=offset)
    thread = await store.create_thread(None)
    ask = ask_event(WORKSPACE, at, message)
    await store.start_turn(
        ChatTurn(
            turn_id=ask.event_id,
            thread_id=thread.id,
            agent_id=WORKSPACE,
            message=message,
            asked_at=at,
            state=TurnState.RUNNING,
            stream_seq=0,
        )
    )
    return thread.id, ask


def _completed(agent_id: AgentId, summary: str) -> TurnResult:
    """Build a completed turn's result.

    Args:
        agent_id: The SME that ran it.
        summary: Its final message.

    Returns:
        The result.
    """
    return TurnResult(
        agent_id=agent_id,
        outcome=TurnOutcome.COMPLETED,
        session=None,
        cost_micro_usd=0,
        summary=summary,
    )


async def _claim(queue: SqliteLockQueue, agent_id: AgentId) -> Wake:
    """Claim and complete the wake of one SME.

    Args:
        queue: The queue.
        agent_id: The SME.

    Returns:
        Its wake.
    """
    lease = await queue.claim("worker", timedelta(minutes=1))
    assert lease is not None
    assert lease.wake.agent_id == agent_id
    await queue.complete(lease)
    return lease.wake


async def _follow_ups_of_a_burst(
    tmp_path: Path, serves: Callable[[tuple[str, ...]], tuple[str, ...]]
) -> tuple[list[list[str]], list[list[str]]]:
    """Run a burst turn that delegates once, then the turn that takes the reply.

    Args:
        tmp_path: Where the stores live.
        serves: Given the burst's asks, what the delegation names in `for_asks`.

    Returns:
        Each thread's posted follow-ups, and the kinds of the events each thread's ask
        streamed, in thread order.
    """
    registry = SqliteRegistryStore(tmp_path)
    queue = SqliteLockQueue(tmp_path)
    stream = SqliteTurnStream(tmp_path)
    delegations = SqliteDelegationStore(tmp_path)
    store = SqliteChatStore(tmp_path)
    try:
        await _register(registry)
        delegator = LocalDelegator(
            registry=registry,
            queue=queue,
            stream=stream,
            audit=InMemoryAuditSink(),
            store=delegations,
        )
        follow_ups = ChatFollowUps(store, lambda: NOW)
        asked = [await _asked(store, question, offset) for offset, question in enumerate(QUESTIONS)]
        burst = Wake(agent_id=WORKSPACE, events=tuple(ask for _, ask in asked))
        turn = await LocalDelegations(delegator, _directory, StreamObservers(stream))(burst)
        assert turn.chain == DelegationChain()
        await delegate(turn, WORKSPACE, "modules", "ship v2", serves=serves(ask_ids(burst)))
        target = await _claim(queue, MODULES)
        for reply in await delegator.settle(target, _completed(MODULES, "v2 is merged")):
            await follow_ups.replied(reply.event_id, reply.entry)
        back = await _claim(queue, WORKSPACE)
        await follow_ups.settle(back, _completed(WORKSPACE, "Modules merged v2."), ())
        posted = [
            [message.text for message in await store.messages(thread_id) if message.role != "user"]
            for thread_id, _ in asked
        ]
        kinds = [
            [
                str(item.event.kind)
                for item in await stream.events_for(WORKSPACE, ask.event_id)
                if item.event.kind in DELEGATION_KINDS
            ]
            for _, ask in asked
        ]
        return posted, kinds
    finally:
        registry.close()
        queue.close()
        stream.close()
        delegations.close()
        store.close()


async def test_a_delegation_for_one_ask_of_a_burst_follows_up_only_there(
    tmp_path: Path,
) -> None:
    """A delegation sent for one ask of a burst posts its follow-up into that thread alone."""

    def second(asks: tuple[str, ...]) -> tuple[str, ...]:
        """Name the second ask by the start of its hash."""
        return (asks[1].partition(":")[2][:12],)

    posted, kinds = await _follow_ups_of_a_burst(tmp_path, second)
    started, completed = TurnEventKind.DELEGATION_STARTED, TurnEventKind.DELEGATION_COMPLETED
    assert posted[0] == posted[2] == []
    [follow_up] = posted[1]
    assert follow_up.startswith(f"Follow-up from {WORKSPACE}: ")
    assert follow_up.endswith("\n\nModules merged v2.")
    assert kinds == [[], [str(started), str(completed)], []]


async def test_a_delegation_naming_no_ask_of_a_burst_follows_up_in_every_thread(
    tmp_path: Path,
) -> None:
    """A delegation that names none of the burst's asks reports back to all of them."""

    def unnamed(asks: tuple[str, ...]) -> tuple[str, ...]:
        """Name no ask."""
        del asks
        return ()

    posted, kinds = await _follow_ups_of_a_burst(tmp_path, unnamed)
    assert all(len(thread) == 1 for thread in posted)
    assert all(len(thread) == 2 for thread in kinds)


def test_each_ask_gets_its_own_block_and_the_rest_falls_back() -> None:
    """Blocks go to the ask they name; an ask without one gets the text outside them."""
    asks = ("manual:" + "a" * 64, "manual:" + "b" * 64, "manual:" + "c" * 64)
    text = (
        "Here is where things stand.\n"
        f'<reply ask="{asks[0]}">First.</reply>\n'
        '<reply ask="bbbbbbbbbb">Second.</reply>\n'
        '<reply ask="unknown">Lost.</reply>'
    )
    replies = replies_by_ask(text, asks)
    note = together_note(2)
    assert replies == {
        asks[0]: f"First.\n\n{note}",
        asks[1]: f"Second.\n\n{note}",
        asks[2]: f"Here is where things stand.\n\n{note}",
    }
    assert replies_by_ask("Done.", asks[:1]) == {asks[0]: "Done."}


def test_an_ask_is_named_by_its_id_or_an_unambiguous_prefix() -> None:
    """Short or shared prefixes name no ask."""
    asks = ("manual:abcdef0123", "manual:abcdef9999")
    assert resolve_ask(" manual:abcdef0123 ", asks) == asks[0]
    assert resolve_ask("abcdef99", asks) == asks[1]
    assert resolve_ask("abcdef", asks) is None
    assert resolve_ask("manual:abcdef", asks) is None


def test_streamed_blocks_reach_only_their_ask_whatever_the_cut() -> None:
    """Tags cut across pieces are held back, and a block for another turn's ask is dropped."""
    asks = ("manual:" + "a" * 64, "manual:" + "b" * 64)
    text = (
        "Both noted. "
        f'<reply ask="{asks[0]}">One</reply>'
        f'<reply ask="{asks[1]}">Two</reply>'
        '<reply ask="manual:zzzzzzzzzz">Gone</reply> a <b>tag</b>'
    )
    for size in (1, 3, 7, len(text)):
        router = ReplyRouter(asks)
        seen: dict[str, str] = dict.fromkeys(asks, "")
        for start in range(0, len(text), size):
            for targets, piece in router.feed(text[start : start + size]):
                for ask in targets:
                    seen[ask] += piece
        assert seen == {
            asks[0]: "Both noted. One a <b>tag</b>",
            asks[1]: "Both noted. Two a <b>tag</b>",
        }
