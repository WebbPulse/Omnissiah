"""Human input goes to the root SME; machine events keep waking the SME that owns them.

People talk to one agent: the root SME of the SME tree (`omnissiah.core.sme_tree`), the
workspace hub. A comment, mention or delegation a person makes, on any ticket or pull
request, wakes the root instead of the SME whose scope it arrived in. The root answers as
one agent, handing work and questions down the tree with the `delegate` tool
(`omnissiah.core.delegation`), and its final message is the reply posted back on the
originating issue or agent session. A stop a person sends wakes the root, whose turn now
owns the session, as well as the SME it was first meant for.

Everything else is a machine event: CI results, pull request state, reviews, re-wakes and
asks between SMEs. Those keep their edge routing to the owning SME, so the root is never
woken for them.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Final

from omnissiah.core.models import ActorKind, WakeReason

if TYPE_CHECKING:
    from collections.abc import Sequence

    from omnissiah.core.models import Actor, AgentId, Event

HUMAN_INPUT: Final = frozenset({WakeReason.COMMENT, WakeReason.MENTION, WakeReason.DELEGATION})
SHARED_WITH_ROOT: Final = frozenset({WakeReason.STOP})


def is_human(actor: Actor | None) -> bool:
    """Report whether an actor is a person.

    Args:
        actor: The actor, if known.

    Returns:
        True for a human actor or an unknown one, False for an app.
    """
    return actor is None or actor.kind is ActorKind.HUMAN


def is_human_input(event: Event) -> bool:
    """Report whether an event is a person talking to Omnissiah.

    Args:
        event: The event.

    Returns:
        True for a comment, mention or delegation that a person, not an app, made.
    """
    return event.reason in HUMAN_INPUT and is_human(event.actor)


def to_root(events: Sequence[Event], root: AgentId | None) -> tuple[Event, ...]:
    """Send each event a person made to the root SME, leaving machine events where they are.

    Human input is retargeted to the root; a person's stop is kept for its SME and copied
    to the root. Retargeting can give the root the same upstream change twice, when it
    woke several SMEs, so each event id reaches each SME once.

    Args:
        events: Routed events, oldest first.
        root: The root SME, or None when there is none, which changes nothing.

    Returns:
        The events to deliver, in order.
    """
    if root is None:
        return tuple(events)
    routed: list[Event] = []
    for event in events:
        if is_human_input(event):
            routed.append(replace(event, agent_id=root))
        elif event.reason in SHARED_WITH_ROOT and is_human(event.actor):
            routed.extend((event, replace(event, agent_id=root)))
        else:
            routed.append(event)
    seen: set[tuple[AgentId, str]] = set()
    kept: list[Event] = []
    for event in routed:
        key = (event.agent_id, event.event_id)
        if key not in seen:
            seen.add(key)
            kept.append(event)
    return tuple(kept)
