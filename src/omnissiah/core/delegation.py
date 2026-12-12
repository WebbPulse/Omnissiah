"""Synchronous delegation: one SME hands a request to another and uses its answer.

The root SME a person talks to answers as one agent by passing work and questions down the
SME tree (`omnissiah.core.sme_tree`) with the `delegate` tool and using each answer within
the same turn. A delegated request travels the ask path (`omnissiah.core.ask`): it is an
ask from the calling SME, queued as a wake for the target, whose final message is the
answer. A `Delegator` sends it and waits, for a bounded time, for that answer.

A delegation goes straight to the SME that owns the work, however deep in the tree it
sits, so the root files a ticket in a named project with one delegation instead of relaying
it through the team hub. A target is named by its agent ID or scope id, or, case
insensitively, by its tracker key, name or slug; a unique prefix or substring of a name
also resolves, and a name matching several SMEs resolves to none and lists them. Read with
the registry, the directory lists only the SMEs that are registered and could take a turn.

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
import re
import time
from dataclasses import dataclass, field
from datetime import timedelta
from difflib import SequenceMatcher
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
MAX_CLOSEST_TARGETS: Final = 5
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


def slug(text: str) -> str:
    """Reduce a name to its slug: lower case, every run of other characters one hyphen.

    Args:
        text: The name.

    Returns:
        The slug, such as `foundations-and-repo-setup`.
    """
    return re.sub(r"[^0-9a-z]+", "-", text.casefold()).strip("-")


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
        key: The tracker's identifier for the node: the team key, or the project's or
            initiative's id or key. Empty when unknown.
    """

    agent_id: AgentId
    scope_id: str
    name: str
    kind: NodeKind
    state: NodeState
    parent_id: str | None
    key: str = ""

    def line(self) -> str:
        """Render the target for a list of valid targets.

        Returns:
            The scope id, then the agent ID, kind and name.
        """
        return f"{self.scope_id} ({self.agent_id}, {self.kind}: {self.name})"

    def exact_names(self) -> frozenset[str]:
        """List what names this target exactly, case folded.

        Returns:
            The agent ID, scope id, tracker key, name and the name's slug.
        """
        names = {self.agent_id, self.scope_id, self.key, self.name, slug(self.name)}
        return frozenset(name.casefold() for name in names if name)

    def loose_names(self) -> tuple[str, ...]:
        """List what a prefix or substring of a name may match, case folded.

        Returns:
            The name and its slug.
        """
        names = (self.name.casefold(), slug(self.name))
        return tuple(dict.fromkeys(name for name in names if name))


def _unique(targets: Iterable[DelegationTarget]) -> tuple[DelegationTarget, ...]:
    """Keep the first target of each SME.

    Args:
        targets: The targets, in order.

    Returns:
        One target per agent ID, in first-seen order.
    """
    found: dict[AgentId, DelegationTarget] = {}
    for target in targets:
        found.setdefault(target.agent_id, target)
    return tuple(found.values())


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

    def resolve(self, name: str) -> tuple[DelegationTarget, ...]:
        """Find the SMEs a name could mean, most specific match first.

        An exact agent ID or scope id wins; then a case-insensitive agent ID, scope id,
        tracker key, name or slug; then a prefix of a name or slug; then a substring of
        one. Only SMEs that take work are matched by prefix or substring.

        Args:
            name: What the caller named.

        Returns:
            One target when the name resolves, several when it is ambiguous, none when
            nothing matches.
        """
        wanted = name.strip()
        folded = wanted.casefold()
        if not folded:
            return ()
        exact = self.find(wanted)
        if exact is not None:
            return (exact,)
        named = _unique(target for target in self.targets if folded in target.exact_names())
        if named:
            return named
        working = [target for target in self.targets if target.state in DELEGATABLE]
        prefixed = _unique(
            target
            for target in working
            if any(loose.startswith(folded) for loose in target.loose_names())
        )
        if prefixed:
            return prefixed
        return _unique(
            target for target in working if any(folded in loose for loose in target.loose_names())
        )

    def valid_for(self, caller: AgentId) -> tuple[DelegationTarget, ...]:
        """List what an SME may delegate to, its own children first.

        Args:
            caller: The delegating SME.

        Returns:
            Every SME that takes work other than the caller, once each: those directly
            below the caller's nodes first, then the rest in tree order.
        """
        own = {target.scope_id for target in self.targets if target.agent_id == caller}
        open_ = [
            target
            for target in self.targets
            if target.state in DELEGATABLE and target.agent_id != caller
        ]
        children = [target for target in open_ if target.parent_id in own]
        return _unique((*children, *open_))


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
                key=scope.tracker.id,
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


def _closest(name: str, among: Sequence[DelegationTarget]) -> tuple[DelegationTarget, ...]:
    """Rank targets by how closely any of their names resembles a name.

    Args:
        name: What the caller named.
        among: The targets to rank.

    Returns:
        Up to `MAX_CLOSEST_TARGETS` targets, the closest first.
    """
    folded = name.strip().casefold()

    def score(target: DelegationTarget) -> float:
        """Score a target by its best-matching name.

        Args:
            target: The target.

        Returns:
            The highest similarity ratio of any of its names to the wanted one.
        """
        return max(
            (SequenceMatcher(None, folded, known).ratio() for known in target.exact_names()),
            default=0.0,
        )

    return tuple(sorted(among, key=score, reverse=True)[:MAX_CLOSEST_TARGETS])


def _unknown(target: str, valid: Sequence[DelegationTarget]) -> str:
    """Explain that a name matches no SME, with the closest it might have meant.

    Args:
        target: What the caller named.
        valid: The targets the caller may delegate to.

    Returns:
        The refusal, listing the closest valid targets.
    """
    if not valid:
        return f"unknown target {target!r}. There are no SMEs you can delegate to."
    lines = "\n".join(f"- {found.line()}" for found in _closest(target, valid))
    return (
        f"unknown target {target!r}. Name an SME by its id, or a team or project by its key "
        f"or name. Closest candidates:\n{lines}"
    )


def _ambiguous(target: str, matches: Sequence[DelegationTarget]) -> str:
    """Explain that a name matches several SMEs, so none was chosen.

    Args:
        target: What the caller named.
        matches: The SMEs it matches.

    Returns:
        The refusal, listing every match with its id and name.
    """
    lines = "\n".join(f"- {found.line()}" for found in matches[:MAX_LISTED_TARGETS])
    return f"target {target!r} is ambiguous; name one of these by its id:\n{lines}"


def choose_target(
    directory: DelegationDirectory, chain: DelegationChain, caller: AgentId, target: str
) -> DelegationTarget:
    """Resolve a delegation's target and hold it to the guardrails.

    Args:
        directory: The SMEs of the tree.
        chain: The chain the caller's turn runs under.
        caller: The delegating SME.
        target: The agent ID, scope id, tracker key, name or slug the caller named.

    Returns:
        The target to ask.

    Raises:
        DelegationRefusedError: If the target is unknown, ambiguous, opted out or the
            caller itself, already waits upstream in the chain, or the chain is already at
            `MAX_DELEGATION_DEPTH`.
    """
    valid = directory.valid_for(caller)
    matches = directory.resolve(target)
    if not matches:
        raise DelegationRefusedError(_unknown(target, valid))
    if len(matches) > 1:
        raise DelegationRefusedError(_ambiguous(target, matches))
    found = matches[0]
    if found.agent_id == caller:
        msg = f"{target!r} is this SME; answer it yourself. {_listing(valid)}"
        raise DelegationRefusedError(msg)
    if found.state not in DELEGATABLE:
        msg = f"{target!r} is {found.state.value} and takes no requests. {_listing(valid)}"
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
