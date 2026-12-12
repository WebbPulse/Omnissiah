"""Post what an SME's follow-up turns find into the chat threads that started them.

An SME answering a chat message can ask to be woken again later with `wake_me_in`. The
re-woken turn has no ask, so its reply would reach no thread. `ChatFollowUps` ties each
re-wake a turn asked for to the chat asks that turn answered, and when a turn woken by
such a re-wake ends, it adds the turn's reply to each of their threads. A follow-up turn
that asks for another re-wake passes the same threads on.

A delegation a chat turn sent without waiting stays open in its thread until the
delegated SME replies; `answered` then records the reply there, and `replied` ties the
reply's wake to the thread, so the caller's turn that handles it posts what came of the
request there too. Work started from a chat turn, such as a subagent, carries the turn's
asks the same way, passed in as `inherited`.
"""

import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Final

from omnissiah.core.ask import ask_ids, reply_of, with_absorbed
from omnissiah.core.delegation import DelegationAnswer
from omnissiah.core.models import AuditOutcome, TurnResult, Wake, WakeReason
from omnissiah.core.rewake import Rewake
from omnissiah.local.chat_store import ChatMessage, SqliteChatStore, clip
from omnissiah.local.delegation_store import DelegationEntry

SUMMARY_LENGTH: Final = 2_000
HEADING_LENGTH: Final = 200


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

    async def origins(
        self, wake: Wake, result: TurnResult | None, inherited: Sequence[str] = ()
    ) -> tuple[str, ...]:
        """Find the chat asks a finished turn was answering, directly or as a follow-up.

        Args:
            wake: The wake the turn started from.
            result: The turn's result, or None if the turn raised.
            inherited: Asks the wake follows up on that the store does not link.

        Returns:
            The asks' event IDs, each once.
        """
        taken = wake if result is None else with_absorbed(wake, result)
        linked = await self._store.follow_up_origins(event.event_id for event in taken.events)
        return tuple(dict.fromkeys((*ask_ids(taken), *linked, *inherited)))

    async def settle(
        self,
        wake: Wake,
        result: TurnResult | None,
        rewakes: Sequence[Rewake],
        inherited: Sequence[str] = (),
    ) -> None:
        """Link a finished turn's re-wakes to its chat asks and post a follow-up's reply.

        Args:
            wake: The wake the turn started from.
            result: The turn's result, or None if the turn raised.
            rewakes: The re-wakes the turn asked for.
            inherited: Asks the wake follows up on that the store does not link, such as
                those of the turn that launched a finished subagent.
        """
        taken = wake if result is None else with_absorbed(wake, result)
        asks = ask_ids(taken)
        linked = await self._store.follow_up_origins(event.event_id for event in taken.events)
        carried = tuple(dict.fromkeys((*linked, *inherited)))
        origins = tuple(dict.fromkeys((*asks, *carried)))
        if rewakes and origins:
            rewoken = (rewake.event.event_id for rewake in rewakes)
            await self._store.link_follow_ups(rewoken, origins)
        if not carried:
            return
        answered: set[str] = set(await self._store.threads_of(asks)) if asks else set()
        threads = [
            thread for thread in await self._store.threads_of(carried) if thread not in answered
        ]
        outcome, reply = reply_of(result)
        if not threads or not reply:
            return
        follow_up = next(
            (event for event in taken.events if event.reason is WakeReason.TIMED_REWAKE),
            taken.events[0],
        )
        heading = clip(follow_up.subject, HEADING_LENGTH)
        text = f"Follow-up from {wake.agent_id}: {heading}\n\n{reply}"
        for thread_id in threads:
            await self._store.add_message(
                thread_id,
                ChatMessage(
                    id=uuid.uuid4().hex,
                    role="assistant" if outcome is AuditOutcome.DONE else "system",
                    text=text,
                    created_at=self._clock(),
                    turn_id=follow_up.event_id,
                    agent_id=wake.agent_id,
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

    async def replied(self, event_id: str, entry: DelegationEntry) -> None:
        """Tie a delegation reply's wake to the chat threads the delegation came from.

        The turn that handles the reply then posts its own reply into those threads: the
        thread the delegation was recorded in, and the threads of the asks the sending
        turn was answering, directly or as a follow-up. A reply to a turn that was itself
        handling another SME's delegation is not tied: that turn passes it on upstream,
        and the SME there reports it.

        Args:
            event_id: The ID of the reply's wake event.
            entry: The delegation.
        """
        if entry.parents:
            return
        inherited = await self._store.follow_up_origins(entry.cause)
        origins = dict.fromkeys((entry.delegation_id, *entry.cause, *inherited))
        await self._store.link_follow_ups((event_id,), origins)
