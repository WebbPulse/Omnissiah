"""Synchronous delegation: one SME hands a request to another and uses its answer.

The root SME a person talks to answers as one agent by passing work and questions down the
SME tree (`omnissiah.core.sme_tree`) with the `delegate` tool and using each answer within
the same turn. A delegated request travels the ask path (`omnissiah.core.ask`): it is an
ask from the calling SME, queued as a wake for the target, whose final message is the
answer. A `Delegator` sends it and waits, for a bounded time, for that answer.

Delegation down the tree goes one level at a time: an SME below the caller is reached
through the caller's child that stands over it, so the root hands a team's work to the team
hub, the team hub to the initiative or project SME under it, and so on down. Naming an SME
further below is refused with the child to go through, unless no SME between them takes
work. SMEs outside the caller's subtree stay open to it for consults. Read with the
registry, the directory lists only the SMEs that are registered and could take a turn, so
a hub never offers or names a target that has no SME running.

Every delegation carries its chain: the SMEs upstream whose turns wait on it. Delegating
to the caller itself, to an SME already in the chain, or past `MAX_DELEGATION_DEPTH` is
refused before anything is sent, so delegation never loops or runs away. Each delegation
that is sent shows on the caller's turn stream as a `delegation.started` event carrying the
request and a `delegation.completed` event carrying the answer, both naming the caller and
the target, the latter also the duration and the outcome.

`request_advice` stays the asynchronous counterpart: it posts on an issue and wakes the
other SME later, without waiting.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

from omnissiah.core.ask import TurnEvent, TurnEventKind, emit_safely, is_ask
from omnissiah.core.models import Actor, ActorKind, AgentId
from omnissiah.core.registry import SmeStatus, sme_id
from omnissiah.core.sme_tree import NodeKind, NodeState

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Sequence

    from omnissiah.core.ask import TurnObserver
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import Event, Wake
    from omnissiah.core.registry import Sme
    from omnissiah.core.sme_tree import SmeNode, SmeTree

DELEGATE_TOOL: Final = "delegate"
MAX_DELEGATION_DEPTH: Final = 4
DEFAULT_DELEGATION_TIMEOUT: Final = timedelta(minutes=10)
DELEGATABLE: Final = frozenset({NodeState.ACTIVE, NodeState.CONSULTANT})
DELEGATOR_PREFIX: Final = "omnissiah-sme:"
MAX_LISTED_TARGETS: Final = 25
TURNLESS: Final = frozenset({SmeStatus.RETIRED, SmeStatus.PAUSED})
MAX_EVENT_TEXT: Final = 4_000
DELEGATION_HEADING: Final = (
    "Another SME delegated a request to you in the events whose source is `omnissiah:ask` "
    "and whose actor is that SME. It is waiting for your answer within its own turn. "
    "Answer fully in your final message, which is returned to it as your answer; it "
    "cannot reply with follow-up questions. Act only within your normal rules and autonomy."
)


class DelegationOutcome(StrEnum):
    """How a delegation ended.

    Attributes:
        ANSWERED: The target's turn completed and its final message is the answer.
        FAILED: The target's turn ended without completing.
        TIMED_OUT: No answer arrived within the timeout.
        REFUSED: The target could not take a turn, so nothing was asked.
    """

    ANSWERED = "answered"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    REFUSED = "refused"


class DelegationRefusedError(Exception):
    """A delegation was refused before an answer could come back."""


class DelegationFailedError(Exception):
    """A delegation was sent but brought back no answer."""


@dataclass(frozen=True, slots=True)
class DelegationChain:
    """The SMEs upstream of a turn whose own turns wait on its answer.

    Attributes:
        waiting: The waiting SMEs, outermost first. Empty for a turn nobody delegated.
    """

    waiting: tuple[AgentId, ...] = ()

    @property
    def depth(self) -> int:
        """How many delegations deep the turn already is."""
        return len(self.waiting)

    def extend(self, caller: AgentId) -> DelegationChain:
        """Build the chain the target of a delegation from `caller` runs under.

        Args:
            caller: The SME delegating.

        Returns:
            This chain with the caller appended.
        """
        return DelegationChain((*self.waiting, caller))


@dataclass(frozen=True, slots=True)
class DelegationTarget:
    """An SME of the tree that a delegation may name.

    Attributes:
        agent_id: The SME's agent ID.
        scope_id: The manifest scope the SME serves at this node.
        name: The node's display name.
        kind: What the node stands for.
        state: Whether the SME takes work.
        parent_id: The parent node's id, or None for the root.
    """

    agent_id: AgentId
    scope_id: str
    name: str
    kind: NodeKind
    state: NodeState
    parent_id: str | None

    def line(self) -> str:
        """Render the target for a list of valid targets.

        Returns:
            The scope id, then the agent ID, kind and name.
        """
        return f"{self.scope_id} ({self.agent_id}, {self.kind}: {self.name})"


@dataclass(frozen=True, slots=True)
class DelegationDirectory:
    """Every SME of the tree a delegation may name, in tree order.

    Attributes:
        targets: Every node a scope's SME serves, the root first, depth first.
    """

    targets: tuple[DelegationTarget, ...] = ()

    def find(self, name: str) -> DelegationTarget | None:
        """Look up a target by scope id or agent ID.

        Args:
            name: The scope id or agent ID.

        Returns:
            The first node matching, or None.
        """
        wanted = name.strip()
        for target in self.targets:
            if wanted in {target.scope_id, target.agent_id}:
                return target
        return None

    def via(self, caller: AgentId, target: DelegationTarget) -> DelegationTarget | None:
        """Find the SME a target below the caller must be reached through.

        Args:
            caller: The delegating SME.
            target: The SME it names.

        Returns:
            The SME nearest the caller that takes work and stands between the caller's node
            and the target, or None when the target is not below the caller or no SME
            between them takes work.
        """
        own = {item.scope_id for item in self.targets if item.agent_id == caller}
        by_scope = {item.scope_id: item for item in self.targets}
        between: list[DelegationTarget] = []
        node_id = target.parent_id
        while node_id is not None and node_id in by_scope and len(between) < len(by_scope):
            if node_id in own:
                return next((item for item in reversed(between) if item.state in DELEGATABLE), None)
            node = by_scope[node_id]
            between.append(node)
            node_id = node.parent_id
        return None

    def valid_for(self, caller: AgentId) -> tuple[DelegationTarget, ...]:
        """List what an SME may delegate to, its own children first.

        Args:
            caller: The delegating SME.

        Returns:
            Every SME that takes work other than the caller and is not reached through
            another SME below the caller, once each: those directly below the caller's
            nodes first, then the rest in tree order.
        """
        own = {target.scope_id for target in self.targets if target.agent_id == caller}
        open_ = [
            target
            for target in self.targets
            if target.state in DELEGATABLE
            and target.agent_id != caller
            and self.via(caller, target) is None
        ]
        children = [target for target in open_ if target.parent_id in own]
        ordered: dict[AgentId, DelegationTarget] = {}
        for target in (*children, *open_):
            ordered.setdefault(target.agent_id, target)
        return tuple(ordered.values())


type DirectoryReader = Callable[[], Awaitable[DelegationDirectory]]


def delegation_directory(
    tree: SmeTree, manifest: Manifest, smes: Iterable[Sme] | None = None
) -> DelegationDirectory:
    """List the SMEs of a tree with the agent ID each runs as.

    Args:
        tree: The SME tree.
        manifest: The manifest the tree was built from, which maps scopes to SMEs.
        smes: The registry's SMEs, or None to list every node without checking them.

    Returns:
        Every node a manifest scope's SME serves, depth first from the root. With the
        registry's SMEs, a node whose SME is not registered, is retired or is paused is
        left out, since it could not take a turn.
    """
    running: set[AgentId] | None = None
    if smes is not None:
        running = {sme.agent_id for sme in smes if sme.status not in TURNLESS}
    found: list[DelegationTarget] = []
    pending: list[SmeNode] = [tree.root]
    while pending:
        node = pending.pop()
        pending.extend(reversed(node.children))
        if node.scope_id is None:
            continue
        try:
            scope = manifest.scope(node.scope_id)
        except KeyError:
            continue
        agent_id = sme_id(scope.tracker)
        if running is not None and agent_id not in running:
            continue
        found.append(
            DelegationTarget(
                agent_id=agent_id,
                scope_id=node.scope_id,
                name=node.name,
                kind=node.kind,
                state=node.state,
                parent_id=node.parent_id,
            )
        )
    return DelegationDirectory(tuple(found))


def _listing(targets: Sequence[DelegationTarget]) -> str:
    """Render valid targets for a refusal.

    Args:
        targets: The valid targets, children first.

    Returns:
        One line per target, capped at `MAX_LISTED_TARGETS`, or a note that there are none.
    """
    if not targets:
        return "There are no SMEs you can delegate to."
    lines = [f"- {target.line()}" for target in targets[:MAX_LISTED_TARGETS]]
    hidden = len(targets) - MAX_LISTED_TARGETS
    if hidden > 0:
        lines.append(f"- and {hidden} more")
    return "Valid targets, your children first:\n" + "\n".join(lines)


def choose_target(
    directory: DelegationDirectory, chain: DelegationChain, caller: AgentId, target: str
) -> DelegationTarget:
    """Resolve a delegation's target and hold it to the guardrails.

    Args:
        directory: The SMEs of the tree.
        chain: The chain the caller's turn runs under.
        caller: The delegating SME.
        target: The scope id or agent ID the caller named.

    Returns:
        The target to ask.

    Raises:
        DelegationRefusedError: If the target is unknown, opted out or the caller itself,
            sits below an SME under the caller that must be asked instead, already waits
            upstream in the chain, or the chain is already at `MAX_DELEGATION_DEPTH`.
    """
    valid = directory.valid_for(caller)
    found = directory.find(target)
    if found is None:
        msg = f"{target!r} is not an SME of the tree. {_listing(valid)}"
        raise DelegationRefusedError(msg)
    if found.agent_id == caller:
        msg = f"{target!r} is this SME; answer it yourself. {_listing(valid)}"
        raise DelegationRefusedError(msg)
    if found.state not in DELEGATABLE:
        msg = f"{target!r} is {found.state.value} and takes no requests. {_listing(valid)}"
        raise DelegationRefusedError(msg)
    through = directory.via(caller, found)
    if through is not None:
        msg = (
            f"{target!r} sits below {through.scope_id} ({through.kind}: {through.name}), "
            f"so delegate to {through.scope_id} and ask it to pass the request down. "
            f"{_listing(valid)}"
        )
        raise DelegationRefusedError(msg)
    if found.agent_id in chain.waiting:
        path = " -> ".join((*chain.waiting, caller))
        msg = (
            f"{found.agent_id} is already waiting on this delegation ({path}), so "
            "delegating to it would loop. Answer with what you know."
        )
        raise DelegationRefusedError(msg)
    if chain.depth + 1 > MAX_DELEGATION_DEPTH:
        path = " -> ".join((*chain.waiting, caller))
        msg = (
            f"this request is already {chain.depth} delegations deep ({path}); at most "
            f"{MAX_DELEGATION_DEPTH} are allowed. Answer with what you know."
        )
        raise DelegationRefusedError(msg)
    return found


def delegator_actor(caller: AgentId) -> Actor:
    """Name a delegating SME as the actor of the ask it sends.

    Args:
        caller: The delegating SME.

    Returns:
        An app actor whose ID carries the SME's agent ID.
    """
    return Actor(actor_id=f"{DELEGATOR_PREFIX}{caller}", name=f"{caller} SME", kind=ActorKind.APP)


def delegating_sme(event: Event) -> AgentId | None:
    """Read which SME delegated an ask, if one did.

    Args:
        event: The event.

    Returns:
        The delegating SME's agent ID, or None for an operator's ask or any other event.
    """
    actor = event.actor
    if not is_ask(event) or actor is None or actor.kind is not ActorKind.APP:
        return None
    if not actor.actor_id.startswith(DELEGATOR_PREFIX):
        return None
    return AgentId(actor.actor_id.removeprefix(DELEGATOR_PREFIX))


def is_delegated(wake: Wake) -> bool:
    """Tell whether a wake carries a request another SME delegated.

    Args:
        wake: The wake.

    Returns:
        True if any of its events is a delegated ask.
    """
    return any(delegating_sme(event) is not None for event in wake.events)


def is_operator_asked(wake: Wake) -> bool:
    """Tell whether a wake carries an ask from a person rather than from an SME.

    Args:
        wake: The wake.

    Returns:
        True if any of its events is an ask no SME delegated.
    """
    return any(is_ask(event) and delegating_sme(event) is None for event in wake.events)


@dataclass(frozen=True, slots=True)
class DelegationEnd:
    """How a delegation ended, for its completed event.

    Attributes:
        outcome: How it ended.
        answer: The target's answer, or why there is none.
    """

    outcome: DelegationOutcome
    answer: str = ""


@dataclass(frozen=True, slots=True)
class DelegationAnswer:
    """What came back from a delegated request.

    Attributes:
        ok: Whether the target's turn completed, so `text` is its final message.
        text: The answer, or why the turn ended without one.
    """

    ok: bool
    text: str


class Delegator(Protocol):
    """Sends a delegated request to an SME and waits for its answer."""

    async def send(
        self, caller: AgentId, target: AgentId, request: str, chain: DelegationChain
    ) -> str:
        """Queue a request as an ask from the caller for the target's next turn.

        Args:
            caller: The delegating SME.
            target: The SME asked.
            request: What it is asked, already redacted.
            chain: The chain the target's turn runs under, the caller included.

        Returns:
            The ask's event ID.

        Raises:
            DelegationRefusedError: If the target cannot take a turn now.
        """
        ...

    async def answer(
        self, target: AgentId, ask_id: str, max_wait: timedelta
    ) -> DelegationAnswer | None:
        """Wait for the target's answer to an ask.

        Args:
            target: The SME asked.
            ask_id: The ask's event ID.
            max_wait: How long to wait.

        Returns:
            The answer, or None if none arrived in time.
        """
        ...


@dataclass(frozen=True, slots=True)
class Delegation:
    """What one SME's turn delegates through.

    Attributes:
        delegator: Sends requests and waits for answers.
        directory: Reads the SMEs of the tree when a delegation names one.
        chain: The SMEs upstream waiting on this turn.
        observer: The turn's observer, which sees each delegation start and complete,
            or None when nobody watches the turn.
        timeout: How long to wait for each answer.
        clock: Reads a monotonic time in seconds, for durations.
    """

    delegator: Delegator
    directory: DirectoryReader
    chain: DelegationChain = field(default_factory=DelegationChain)
    observer: TurnObserver | None = None
    timeout: timedelta = DEFAULT_DELEGATION_TIMEOUT
    clock: Callable[[], float] = field(default=time.monotonic)


def _event(
    kind: TurnEventKind, caller: AgentId, target: DelegationTarget, fields: dict[str, object]
) -> TurnEvent:
    """Build a delegation event for the caller's turn stream.

    Args:
        kind: Started or completed.
        caller: The delegating SME.
        target: The SME asked.
        fields: What else the event carries.

    Returns:
        The event, its text a JSON object naming the caller and the target.
    """
    body: dict[str, object] = {
        "caller": caller,
        "target": target.agent_id,
        "scope": target.scope_id,
        "name": target.name,
        "kind": target.kind.value,
        **fields,
    }
    return TurnEvent(kind=kind, text=json.dumps(body), tool=DELEGATE_TOOL)


def started_event(
    caller: AgentId, target: DelegationTarget, ask_id: str, request: str = ""
) -> TurnEvent:
    """Build the event that a delegation started.

    Args:
        caller: The delegating SME.
        target: The SME asked.
        ask_id: The ask's event ID, whose turn streams under the target, or an empty
            string if none was sent.
        request: What was asked, already redacted.

    Returns:
        A `delegation.started` event.
    """
    fields: dict[str, object] = {"ask_id": ask_id, "request": request[:MAX_EVENT_TEXT]}
    return _event(TurnEventKind.DELEGATION_STARTED, caller, target, fields)


def completed_event(
    caller: AgentId,
    target: DelegationTarget,
    ask_id: str,
    duration: timedelta,
    end: DelegationEnd,
) -> TurnEvent:
    """Build the event that a delegation completed.

    Args:
        caller: The delegating SME.
        target: The SME asked.
        ask_id: The ask's event ID, or an empty string if none was sent.
        duration: How long the delegation took.
        end: How it ended, with the answer or why there is none.

    Returns:
        A `delegation.completed` event.
    """
    fields: dict[str, object] = {
        "ask_id": ask_id,
        "duration_ms": int(duration.total_seconds() * 1000),
        "outcome": end.outcome.value,
        "answer": end.answer[:MAX_EVENT_TEXT],
    }
    return _event(TurnEventKind.DELEGATION_COMPLETED, caller, target, fields)


async def delegate(
    delegation: Delegation, caller: AgentId, target: str, request: str
) -> DelegationAnswer:
    """Hand a request to another SME and wait for its answer.

    Args:
        delegation: What the caller's turn delegates through.
        caller: The delegating SME.
        target: The scope id or agent ID of the SME to ask.
        request: What to ask, already redacted.

    Returns:
        The target's completed answer.

    Raises:
        DelegationRefusedError: If a guardrail refuses the target, or it cannot take a
            turn now.
        DelegationFailedError: If its turn ended without completing or no answer came in
            time.
    """
    chosen = choose_target(await delegation.directory(), delegation.chain, caller, target)
    started = delegation.clock()

    async def complete(ask_id: str, outcome: DelegationOutcome, answer: str) -> None:
        """Emit the completed event.

        Args:
            ask_id: The ask's event ID, or an empty string.
            outcome: How the delegation ended.
            answer: The answer, or why there is none.
        """
        duration = timedelta(seconds=max(delegation.clock() - started, 0.0))
        event = completed_event(caller, chosen, ask_id, duration, DelegationEnd(outcome, answer))
        await emit_safely(delegation.observer, event)

    chain = delegation.chain.extend(caller)
    try:
        ask_id = await delegation.delegator.send(caller, chosen.agent_id, request, chain)
    except DelegationRefusedError as error:
        await emit_safely(delegation.observer, started_event(caller, chosen, "", request))
        await complete("", DelegationOutcome.REFUSED, str(error))
        raise
    await emit_safely(delegation.observer, started_event(caller, chosen, ask_id, request))
    try:
        answer = await delegation.delegator.answer(chosen.agent_id, ask_id, delegation.timeout)
    except asyncio.CancelledError:
        await complete(ask_id, DelegationOutcome.FAILED, "the delegating turn was stopped")
        raise
    if answer is None:
        seconds = int(delegation.timeout.total_seconds())
        msg = (
            f"{chosen.agent_id} did not answer within {seconds}s. Its turn is still queued "
            "or running and its answer will appear in its own chat; carry on without it."
        )
        await complete(ask_id, DelegationOutcome.TIMED_OUT, msg)
        raise DelegationFailedError(msg)
    if not answer.ok:
        msg = f"{chosen.agent_id}'s turn ended without an answer: {answer.text}"
        await complete(ask_id, DelegationOutcome.FAILED, msg)
        raise DelegationFailedError(msg)
    await complete(ask_id, DelegationOutcome.ANSWERED, answer.text)
    return answer


class WaitingTurns:
    """Counts turns blocked waiting on a delegated answer, so they free their turn slot.

    A turn waiting on another SME holds a slot of the supervisor's concurrency cap the
    target's turn needs; the supervisor discounts waiting turns so a chain cannot stall.
    """

    def __init__(self) -> None:
        """Start with no turn waiting."""
        self._count = 0
        self._generation = 0
        self._changed = asyncio.Event()

    @property
    def count(self) -> int:
        """How many turns are waiting now."""
        return self._count

    @property
    def generation(self) -> int:
        """A number that changes whenever the count does."""
        return self._generation

    def enter(self) -> None:
        """Count a turn that starts waiting."""
        self._count += 1
        self._bump()

    def leave(self) -> None:
        """Stop counting a turn that stopped waiting."""
        self._count = max(self._count - 1, 0)
        self._bump()

    async def changed(self, generation: int) -> None:
        """Wait until the count changes after a generation was read.

        Args:
            generation: The generation read before deciding to wait.
        """
        if generation != self._generation:
            return
        await self._changed.wait()

    def _bump(self) -> None:
        """Advance the generation and wake every waiter."""
        self._generation += 1
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()
