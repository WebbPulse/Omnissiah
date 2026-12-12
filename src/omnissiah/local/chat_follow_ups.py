"""Post what an SME's follow-up turns find into the chat threads that started them.

An SME answering a chat message can ask to be woken again later with `wake_me_in`. The
re-woken turn has no ask, so its reply would reach no thread. `ChatFollowUps` ties each
re-wake a turn asked for to the chat asks that turn answered, and when a turn woken by
such a re-wake ends, it adds the turn's reply to each of their threads. A follow-up turn
that asks for another re-wake passes the same threads on.

A delegation a chat turn sent without waiting stays open in its thread until the
delegated SME replies; `answered` then records the reply there.
"""

import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Final

from omnissiah.core.ask import ask_ids, reply_of, with_absorbed
from omnissiah.core.delegation import DelegationAnswer
from omnissiah.core.models import AuditOutcome, TurnResult, Wake, WakeReason
from omnissiah.core.rewake import Rewake
from omnissiah.local.chat_store import ChatMessage, SqliteChatStore

SUMMARY_LENGTH: Final = 2_000


class ChatFollowUps:
    """Carries chat threads across the re-wakes SMEs ask for and posts the follow-ups."""

    def __init__(self, store: SqliteChatStore, clock: Callable[[], datetime]) -> None:
        """Use a chat store.

        Args:
            store: The chat store the UI reads.
            clock: Returns the current time.
        """
        self._store = store
        self._clock = clock

    async def settle(
        self, wake: Wake, result: TurnResult | None, rewakes: Sequence[Rewake]
    ) -> None:
        """Link a finished turn's re-wakes to its chat asks and post a follow-up's reply.

        Args:
            wake: The wake the turn started from.
            result: The turn's result, or None if the turn raised.
            rewakes: The re-wakes the turn asked for.
        """
        taken = wake if result is None else with_absorbed(wake, result)
        asks = ask_ids(taken)
        inherited = await self._store.follow_up_origins(event.event_id for event in taken.events)
        origins = tuple(dict.fromkeys((*asks, *inherited)))
        if rewakes and origins:
            linked = (rewake.event.event_id for rewake in rewakes)
            await self._store.link_follow_ups(linked, origins)
        if not inherited:
            return
        answered: set[str] = set(await self._store.threads_of(asks)) if asks else set()
        threads = [
            thread for thread in await self._store.threads_of(inherited) if thread not in answered
        ]
        outcome, reply = reply_of(result)
        if not threads or not reply:
            return
        follow_up = next(
            (event for event in taken.events if event.reason is WakeReason.TIMED_REWAKE),
            taken.events[0],
        )
        text = f"Follow-up from {wake.agent_id}: {follow_up.subject}\n\n{reply}"
        for thread_id in threads:
            await self._store.add_message(
                thread_id,
                ChatMessage(
                    id=uuid.uuid4().hex,
                    role="assistant" if outcome is AuditOutcome.DONE else "system",
                    text=text,
                    created_at=self._clock(),
                    turn_id=follow_up.event_id,
                ),
            )

    async def answered(self, delegation_id: str, answer: DelegationAnswer) -> None:
        """Record in its threads the reply that came back to an open delegation.

        Args:
            delegation_id: The delegation.
            answer: Its reply, or why its turn ended without one.
        """
        text = answer.text.strip()
        summary = text if len(text) <= SUMMARY_LENGTH else text[: SUMMARY_LENGTH - 1] + "…"
        await self._store.answer_delegation(delegation_id, summary, is_error=not answer.ok)
