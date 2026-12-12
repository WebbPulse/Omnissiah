"""What is still under way in the delegation chain a chat thread started.

A thread's asks wake the root. Each delegation the root sends names those asks as its
cause, each delegation sent onward names the delegations its turn was handling as its
parents, each reply delivered to a caller is an event tied to its delegation, and each
follow-up re-wake is tied to the asks it follows up on. `reach` follows those links out
from some events until no new one turns up, the way `omnissiah trace` does.

`chain_state` reads what of that chain is still under way: the delegations whose reply is
still to come, at any depth, and the replies queued back to a caller whose turn has not
yet handled them, such as the root's turn that relays a further reply into the thread.
A reply counts as handled once the journal shows a turn that took it settling without
raising; a reply the journal no longer knows of counts as handled.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from omnissiah.local.chat_store import SqliteChatStore
from omnissiah.local.delegation_store import DelegationStatus, SqliteDelegationStore
from omnissiah.local.journal_store import JournalKind, JournalReader

RAISED = "raised"


@dataclass(frozen=True, slots=True)
class ChainState:
    """What is still under way in a thread's delegation chain.

    Attributes:
        open_delegations: The delegations whose reply is still to come, oldest first.
        pending_replies: The reply events queued back to a caller whose turn has not yet
            handled them, in the order they were linked.
    """

    open_delegations: tuple[str, ...] = ()
    pending_replies: tuple[str, ...] = ()


async def reach(
    chat: SqliteChatStore, delegations: SqliteDelegationStore, seeds: Iterable[str]
) -> frozenset[str]:
    """Follow delegations, replies and follow-ups out from some events until none are new.

    Args:
        chat: The chat store, for the follow-up re-wakes.
        delegations: The delegation store.
        seeds: The events to start from.

    Returns:
        The seeds and every event and delegation reached from them.
    """
    known = set(seeds)
    frontier = set(known)
    while frontier:
        found = {entry.delegation_id for entry in await delegations.involving(frontier)}
        found.update(await delegations.reply_events(frontier))
        found.update(await chat.follow_ups_of(frontier))
        frontier = found - known
        known |= frontier
    return frozenset(known)


async def _handled(journal: JournalReader, replies: tuple[str, ...]) -> set[str]:
    """Find the replies the journal shows handled or does not know of.

    Args:
        journal: The journal.
        replies: The reply events.

    Returns:
        The replies whose wake a turn took and settled without raising, and those with
        no journal row at all.
    """
    queued: set[str] = set()
    settled: set[str] = set()
    for entry in await journal.entries(events=replies):
        if entry.kind is JournalKind.WAKE_QUEUED:
            queued.update(entry.event_ids)
        elif entry.kind is JournalKind.TURN_SETTLED and entry.detail.get("outcome") != RAISED:
            settled.update(entry.event_ids)
    return {reply for reply in replies if reply in settled or reply not in queued}


async def chain_state(
    chat: SqliteChatStore,
    delegations: SqliteDelegationStore,
    journal: JournalReader,
    thread_id: str,
) -> ChainState:
    """Read what is still under way in the delegation chain a thread started.

    Args:
        chat: The chat store.
        delegations: The delegation store.
        journal: The journal of wakes and turns.
        thread_id: The thread.

    Returns:
        The open delegations and the replies still waiting on their caller's turn.
    """
    seeds = [turn.turn_id for turn in await chat.turns_of(thread_id)]
    if not seeds:
        return ChainState()
    reached = await reach(chat, delegations, seeds)
    entries = await delegations.involving(reached)
    open_ids = tuple(
        entry.delegation_id for entry in entries if entry.status is DelegationStatus.OPEN
    )
    replies = await delegations.reply_events(entry.delegation_id for entry in entries)
    if not replies:
        return ChainState(open_delegations=open_ids)
    handled = await _handled(journal, replies)
    pending = tuple(reply for reply in dict.fromkeys(replies) if reply not in handled)
    return ChainState(open_delegations=open_ids, pending_replies=pending)
