"""Delegation: one SME hands a request or a question to another and carries on.

The root SME a person talks to answers as one agent by passing work and questions down the
SME tree (`omnissiah.core.sme_tree`) with the `delegate` and `ask` tools. A delegated
request travels the ask path (`omnissiah.core.ask`): it is an ask from the calling SME,
queued as a wake for the target, whose final message is the reply. The caller does not
wait for it: the tool returns a handle naming the delegation and the target, the caller's
turn may end, and when the target's turn ends its reply comes back to the caller as a
`delegation_replied` wake carrying the handle, the target and the reply text. A caller may
wait briefly, at most `MAX_DELEGATION_WAIT`, to use a quick reply within its own turn.
`delegate` hands over work; `ask` puts a question only, whose target answers without
taking on work or producing a deliverable.

A delegation goes straight to the SME that owns the work, however deep in the tree it
sits, so the root files a ticket in a named project with one delegation instead of relaying
it through the team hub. A target is named by its agent ID or scope id, or, case
insensitively, by its tracker key, name or slug; a unique prefix or substring of a name
also resolves, and a name matching several SMEs resolves to none and lists them. Read with
the registry, the directory lists only the SMEs that are registered and could take a turn.
A name given to an SME's scope whose node is opted out resolves to a node where the same
SME takes work, if it has one.

`id_rank` is the one rule for an SME's ids, shared by every tool that names another SME:
an agent ID such as `team-OMNI` or `project-<ULID>`, a manifest scope id such as `omni` or
`omni--<project id>`, a team key such as `OMNI` and a project id in any case. The directory
resolves delegations with it, and `resolve_scope` resolves the manifest scope for
`request_advice`, `request_signoff` and `send_advice`, whose refusal `unknown_sme` lists
the valid ids.

Every delegation carries its chain: the SMEs upstream it was passed down through.
Delegating to the caller itself, to an SME already in the chain, or past
`MAX_DELEGATION_DEPTH` is refused before anything is sent, so delegation never loops or
runs away. Each delegation that is sent shows on the caller's turn stream as a
`delegation.started` event carrying the request and a `delegation.completed` event, both
naming the caller and the target, the latter also the duration and the outcome: `sent`
when the caller carried on without the reply, which arrives later as a wake.

Each SME in the directory carries the autonomy its tools enforce, from the manifest with
any runtime overrides applied, so the root's tree and every delegation's result say how far
that SME acts alone, merging included, and the caller never reads its own level onto it.

`request_advice` stays the issue-based counterpart: it posts on an issue and wakes the
other SME to consent or object there.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

from omnissiah.core.ask import TurnEvent, TurnEventKind, emit_safely, is_ask
from omnissiah.core.events import event_key
from omnissiah.core.manifest import Autonomy
from omnissiah.core.models import Actor, ActorKind, AgentId, Event, WakeReason
from omnissiah.core.registry import SmeStatus, combined_autonomy, effective_autonomy, sme_id
from omnissiah.core.sme_tree import NodeKind, NodeState

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

    from omnissiah.core.ask import TurnObserver
    from omnissiah.core.manifest import Manifest, Scope
    from omnissiah.core.models import IssueKey, Wake
    from omnissiah.core.registry import Sme
    from omnissiah.core.sme_tree import SmeNode, SmeTree

DELEGATE_TOOL: Final = "delegate"
ASK_SME_TOOL: Final = "ask"
DELEGATION_SOURCE: Final = "omnissiah:delegations"
QUESTION_PREFIX: Final = "Question: "
MAX_DELEGATION_DEPTH: Final = 4
MAX_DELEGATION_WAIT: Final = timedelta(seconds=60)
DELEGATABLE: Final = frozenset({NodeState.ACTIVE, NodeState.CONSULTANT})
DELEGATOR_PREFIX: Final = "omnissiah-sme:"
MAX_LISTED_TARGETS: Final = 25
MAX_CLOSEST_TARGETS: Final = 5
EXACT_ID: Final = 0
FOLDED_ID: Final = 1
TURNLESS: Final = frozenset({SmeStatus.RETIRED, SmeStatus.PAUSED})
MAX_EVENT_TEXT: Final = 4_000
DELEGATION_HEADING: Final = (
    "Another SME sent you a request in the events whose source is `omnissiah:ask` and "
    "whose actor is that SME. It does not wait for you: when your turn ends, your final "
    "message goes back to it as its reply, so answer fully there; it cannot ask follow-up "
    "questions within this turn. A request whose subject starts with `Question:` is a "
    "question only: answer it from what you know or can read, and do not take on work or "
    "produce a deliverable for it. Any other request may be work to take on or a question "
    "to answer; reply with what you did or found. Act only within your normal rules and "
    "autonomy. Your autonomy is the one your system prompt states, not the caller's: an "
    "SME that may not merge cannot stop you merging, so when your autonomy lets you merge "
    "your own pull requests, say you will merge once the checks and any sign-offs pass. "
    "When you answer more than one request, write one "
    '`<reply ask="EVENT_ID">...</reply>` block per request, since each caller sees only '
    "its own block, and when you delegate or ask another SME for some of them, name "
    "those in the tool's `for_asks`, so what comes of it goes back only to them."
)
MERGE_AUTHORITY: Final[dict[Autonomy, str]] = {
    Autonomy.SHADOW: ("its writes are recorded for review and not performed, and it never merges"),
    Autonomy.OBSERVE: ("it reads and comments; it does not push, open pull requests or merge"),
    Autonomy.PROPOSE: (
        "it pushes branches and opens pull requests but never merges them; a human or "
        "another process merges"
    ),
    Autonomy.ACT: (
        "it merges its own pull requests once the required checks pass; one that also "
        "changes another scope's paths waits for that scope's sign-off first, which is a "
        "pending review, not a limit on its autonomy"
    ),
}


def describe_autonomy(level: Autonomy) -> str:
    """Say what an autonomy level lets an SME do, merging included.

    Args:
        level: The level.

    Returns:
        The level's name, then what it lets the SME do.
    """
    return f"{level.value}: {MERGE_AUTHORITY[level]}"


def autonomy_note(target: AgentId, level: Autonomy) -> str:
    """Tell a caller how far the SME it delegated to acts alone.

    Args:
        target: The SME delegated to.
        level: That SME's autonomy.

    Returns:
        A sentence naming the SME's own level and what it means, apart from the caller's.
    """
    return (
        f"{target} runs at autonomy {describe_autonomy(level)}. That is its own level, "
        "not yours: describe what happens to its work from it."
    )


DELEGATION_REPLY_HEADING: Final = (
    "An SME you delegated to or asked has replied, in the events whose reason is "
    "`delegation_replied`; each subject names the delegation, the SME and its reply. "
    "Carry on the work the delegation was for. When you passed on a request another SME "
    "sent you, your final message goes back as a further reply only to the request that "
    "delegation was sent for, so say there what came of it; nothing goes to your other "
    "open requests. To delegate onward from here, name in `for_asks` the delegation ID "
    "whose request the new one serves."
)


class DelegationKind(StrEnum):
    """What a delegation asks of its target.

    Attributes:
        DELEGATE: Work or a question, whatever the request says.
        ASK: A question only, answered without taking on work.
    """

    DELEGATE = "delegate"
    ASK = "ask"

    @property
    def tool(self) -> str:
        """The tool that sends this kind."""
        return DELEGATE_TOOL if self is DelegationKind.DELEGATE else ASK_SME_TOOL

    @property
    def noun(self) -> str:
        """What a delegation of this kind is called to the SMEs."""
        return "delegation" if self is DelegationKind.DELEGATE else "question"


class DelegationOutcome(StrEnum):
    """How a delegation ended.

    Attributes:
        SENT: The request was sent and the caller carried on; the reply arrives as a wake.
        ANSWERED: The target's turn completed and its final message is the answer.
        FAILED: The target's turn ended without completing.
        TIMED_OUT: No answer arrived within the timeout.
        REFUSED: The target could not take a turn, so nothing was asked.
    """

    SENT = "sent"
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
    """The SMEs upstream of a turn that passed its request down to it.

    Attributes:
        waiting: The upstream SMEs, outermost first. Empty for a turn nobody delegated.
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


def id_forms(agent_id: str, scope_id: str, key: str) -> frozenset[str]:
    """List an SME's ids, case folded.

    Args:
        agent_id: The SME's agent ID, such as `team-OMNI` or `project-<ULID>`.
        scope_id: The manifest scope id, such as `omni` or `omni--<project id>`.
        key: The tracker key: a team key such as `OMNI`, or a project's or initiative's
            id. Empty when unknown.

    Returns:
        The non-empty ids.
    """
    return frozenset(name.casefold() for name in (agent_id, scope_id, key) if name)


def id_rank(name: str, agent_id: str, scope_id: str, key: str) -> int | None:
    """Rank how exactly a name gives one of an SME's ids.

    Args:
        name: What the caller named, stripped.
        agent_id: The SME's agent ID.
        scope_id: The manifest scope id.
        key: The tracker key, or empty when unknown.

    Returns:
        `EXACT_ID` for the agent ID or scope id as given, `FOLDED_ID` for any of the ids
        in another case, or None when the name gives none of them.
    """
    if not name:
        return None
    if name in {agent_id, scope_id}:
        return EXACT_ID
    if name.casefold() in id_forms(agent_id, scope_id, key):
        return FOLDED_ID
    return None


def by_id[T](name: str, candidates: Iterable[tuple[T, str, str, str]]) -> list[T]:
    """Keep the candidates whose ids a name gives most exactly.

    Args:
        name: What the caller named.
        candidates: Each candidate with its SME's agent ID, scope id and tracker key.

    Returns:
        The candidates at the best `id_rank`, in order, or none when the name gives no
        candidate's ids.
    """
    wanted = name.strip()
    ranked = [
        (rank, item)
        for item, agent_id, scope_id, key in candidates
        if (rank := id_rank(wanted, agent_id, scope_id, key)) is not None
    ]
    best = min((rank for rank, _ in ranked), default=None)
    return [item for rank, item in ranked if rank == best]


def resolve_scope(manifest: Manifest, name: str) -> Scope | None:
    """Find the manifest scope whose SME a name gives by any of its ids.

    Args:
        manifest: The manifest.
        name: A manifest scope id, an SME's agent ID, a team key or a project id, the
            last three in any case.

    Returns:
        The first enabled scope among those the name gives most exactly, else the first
        of them, or None when it gives no scope's ids.
    """
    named = by_id(
        name,
        ((scope, sme_id(scope.tracker), scope.id, scope.tracker.id) for scope in manifest.scopes),
    )
    return next((scope for scope in named if scope.enabled), named[0] if named else None)


def unknown_sme(name: str, manifest: Manifest, caller: AgentId) -> str:
    """Explain that a name gives no SME's ids, listing the valid ones.

    Args:
        name: What the caller named.
        manifest: The manifest.
        caller: The SME naming it, which is left out of the list.

    Returns:
        The refusal, listing each other SME's scope id and agent ID, at most
        `MAX_LISTED_TARGETS` of them.
    """
    lines = [
        f"- {scope.id} ({sme_id(scope.tracker)})"
        for scope in manifest.scopes
        if sme_id(scope.tracker) != caller
    ]
    hidden = len(lines) - MAX_LISTED_TARGETS
    lines = lines[:MAX_LISTED_TARGETS]
    if hidden > 0:
        lines.append(f"- and {hidden} more")
    listing = "\n".join(lines) if lines else "- none: there are no other SMEs"
    return (
        f"{name!r} is not an SME: no manifest scope has it as its scope id, agent ID, team "
        f"key or project id. Valid ids, as scope id (agent ID):\n{listing}"
    )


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
        autonomy: The autonomy the SME's tools enforce, or None when unknown.
    """

    agent_id: AgentId
    scope_id: str
    name: str
    kind: NodeKind
    state: NodeState
    parent_id: str | None
    key: str = ""
    autonomy: Autonomy | None = None

    def line(self) -> str:
        """Render the target for a list of valid targets.

        Returns:
            The scope id, then the agent ID, kind and name, and its autonomy when known.
        """
        level = "" if self.autonomy is None else f", autonomy {self.autonomy.value}"
        return f"{self.scope_id} ({self.agent_id}, {self.kind}: {self.name}{level})"

    def exact_names(self) -> frozenset[str]:
        """List what names this target exactly, case folded.

        Returns:
            The agent ID, scope id, tracker key, name and the name's slug.
        """
        return id_forms(self.agent_id, self.scope_id, self.key) | frozenset(self.loose_names())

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

        An exact agent ID or scope id wins; then a case-insensitive agent ID, scope id or
        tracker key, as `id_rank` ranks them; then a case-insensitive name or slug; then a
        prefix of a name or slug; then a substring of one. Only SMEs that take work are
        matched by prefix or substring. An id or name of a node that takes no work gives
        the node where the same SME does, if there is one.

        Args:
            name: What the caller named.

        Returns:
            One target when the name resolves, several when it is ambiguous, none when
            nothing matches.
        """
        folded = name.strip().casefold()
        if not folded:
            return ()
        identified = by_id(
            name,
            ((target, target.agent_id, target.scope_id, target.key) for target in self.targets),
        )
        named = identified or [target for target in self.targets if folded in target.loose_names()]
        if named:
            return _unique(self._serving(target) for target in named)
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

    def _serving(self, target: DelegationTarget) -> DelegationTarget:
        """Find the node where a target's SME takes work.

        Args:
            target: The node a name gave.

        Returns:
            The node itself when it takes work, else the first node of the same SME that
            does, else the node itself.
        """
        if target.state in DELEGATABLE:
            return target
        working = (
            other
            for other in self.targets
            if other.agent_id == target.agent_id and other.state in DELEGATABLE
        )
        return next(working, target)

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
    tree: SmeTree,
    manifest: Manifest,
    smes: Iterable[Sme] | None = None,
    overrides: Mapping[str, Autonomy] | None = None,
) -> DelegationDirectory:
    """List the SMEs of a tree with the agent ID and autonomy each runs with.

    Args:
        tree: The SME tree.
        manifest: The manifest the tree was built from, which maps scopes to SMEs.
        smes: The registry's SMEs, or None to list every node without checking them.
        overrides: Runtime autonomy levels by scope id, or None for the manifest's.

    Returns:
        Every node a manifest scope's SME serves, depth first from the root, each with
        the autonomy its SME's tools enforce. With the registry's SMEs, a node whose SME
        is not registered, is retired or is paused is left out, since it could not take a
        turn.
    """
    levels = overrides or {}
    running: set[AgentId] | None = None
    registered: dict[AgentId, Sme] = {}
    if smes is not None:
        registered = {sme.agent_id: sme for sme in smes}
        running = {sme.agent_id for sme in registered.values() if sme.status not in TURNLESS}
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
        sme = registered.get(agent_id)
        autonomy = (
            combined_autonomy((scope,), levels)
            if sme is None
            else effective_autonomy(sme, manifest, levels)
        )
        found.append(
            DelegationTarget(
                agent_id=agent_id,
                scope_id=node.scope_id,
                name=node.name,
                kind=node.kind,
                state=node.state,
                parent_id=node.parent_id,
                key=scope.tracker.id,
                autonomy=autonomy,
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
    if len(matches) != 1:
        reason = _ambiguous(target, matches) if matches else _unknown(target, valid)
        raise DelegationRefusedError(reason)
    (found,) = matches
    if found.agent_id == caller:
        msg = f"{target!r} is this SME; answer it yourself. {_listing(valid)}"
        raise DelegationRefusedError(msg)
    if found.state not in DELEGATABLE:
        msg = f"{target!r} is {found.state.value} and takes no requests. {_listing(valid)}"
        raise DelegationRefusedError(msg)
    if found.agent_id in chain.waiting:
        path = " -> ".join((*chain.waiting, caller))
        msg = (
            f"{found.agent_id} is already upstream of this delegation ({path}), so "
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


@dataclass(frozen=True, slots=True)
class DelegationHandle:
    """Names a delegation that was sent, for the caller to match its reply against.

    Attributes:
        delegation_id: The delegation's ID: the event ID of the ask that carries it.
        target: The SME asked.
        kind: What it asks of the target.
        autonomy: The target's autonomy, or None when unknown.
    """

    delegation_id: str
    target: AgentId
    kind: DelegationKind = DelegationKind.DELEGATE
    autonomy: Autonomy | None = None

    def note(self) -> str:
        """Say how far the target acts alone.

        Returns:
            The target's autonomy and what it means, or an empty string when unknown.
        """
        return "" if self.autonomy is None else autonomy_note(self.target, self.autonomy)

    def describe(self) -> str:
        """Tell the caller what was sent, how its reply comes back and the target's autonomy.

        Returns:
            The handle as the tool's result.
        """
        text = (
            f"Sent {self.kind.noun} {self.delegation_id} to {self.target}. Its reply arrives "
            f"as a new `delegation_replied` wake naming {self.delegation_id}, after this turn "
            "if this turn is still running. Carry on with other work or end your turn; do "
            "not wait or poll for it."
        )
        note = self.note()
        return f"{text} {note}" if note else text


@dataclass(frozen=True, slots=True)
class DelegationResult:
    """What the caller gets back from sending a delegation.

    Attributes:
        handle: The delegation sent.
        answer: The target's completed answer when it arrived within the caller's wait,
            or None when it arrives later as a wake.
    """

    handle: DelegationHandle
    answer: DelegationAnswer | None = None

    def describe(self) -> str:
        """Render the result for the caller.

        Returns:
            The answer when there is one, followed by the target's autonomy when known,
            otherwise the handle.
        """
        if self.answer is None:
            return self.handle.describe()
        note = self.handle.note()
        return f"{self.answer.text}\n\n{note}" if note else self.answer.text


class Delegator(Protocol):
    """Sends a delegated request to an SME and lets the caller wait briefly for its answer."""

    async def send(  # noqa: PLR0913
        self,
        caller: AgentId,
        target: AgentId,
        request: str,
        chain: DelegationChain,
        kind: DelegationKind,
        *,
        issue: IssueKey | None = None,
        serves: Sequence[str] = (),
    ) -> str:
        """Queue a request as an ask from the caller for the target's next turn.

        Args:
            caller: The delegating SME.
            target: The SME asked.
            request: What it is asked, already redacted.
            chain: The chain the target's turn runs under, the caller included.
            kind: What it asks of the target.
            issue: The tracker issue the request is about, carried on the ask so the
                target may read and comment on it while it answers, or None.
            serves: The asks of the caller's turn, or the delegations whose replies it
                brings back, that the request is for, as the model named them; empty
                when it is for all of them.

        Returns:
            The ask's event ID.

        Raises:
            DelegationRefusedError: If the target cannot take a turn now, or the caller's
                turn handles several requests from other SMEs and `serves` names none.
        """
        ...

    async def answer(
        self, target: AgentId, ask_id: str, max_wait: timedelta
    ) -> DelegationAnswer | None:
        """Wait for the target's answer to an ask, so it comes back within the caller's turn.

        Args:
            target: The SME asked.
            ask_id: The ask's event ID.
            max_wait: How long to wait.

        Returns:
            The answer, or None if none arrived in time, in which case it reaches the
            caller later as a `delegation_replied` wake.
        """
        ...


@dataclass(frozen=True, slots=True)
class Delegation:
    """What one SME's turn delegates through.

    Attributes:
        delegator: Sends requests and waits briefly for answers.
        directory: Reads the SMEs of the tree when a delegation names one.
        chain: The SMEs upstream that passed this turn's request down.
        observer: The turn's observer, which sees each delegation start and complete,
            or None when nobody watches the turn.
        max_wait: The longest a caller may wait for an answer within its turn.
        clock: Reads a monotonic time in seconds, for durations.
    """

    delegator: Delegator
    directory: DirectoryReader
    chain: DelegationChain = field(default_factory=DelegationChain)
    observer: TurnObserver | None = None
    max_wait: timedelta = MAX_DELEGATION_WAIT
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
    caller: AgentId,
    target: DelegationTarget,
    ask_id: str,
    request: str = "",
    serves: Sequence[str] = (),
) -> TurnEvent:
    """Build the event that a delegation started.

    Args:
        caller: The delegating SME.
        target: The SME asked.
        ask_id: The ask's event ID, whose turn streams under the target, or an empty
            string if none was sent.
        request: What was asked, already redacted.
        serves: The operator asks of the caller's turn the delegation is for, or empty
            for all of them.

    Returns:
        A `delegation.started` event.
    """
    fields: dict[str, object] = {"ask_id": ask_id, "request": request[:MAX_EVENT_TEXT]}
    if serves:
        fields["serves"] = list(serves)
    return _event(TurnEventKind.DELEGATION_STARTED, caller, target, fields)


def completed_event(  # noqa: PLR0913
    caller: AgentId,
    target: DelegationTarget,
    ask_id: str,
    duration: timedelta,
    end: DelegationEnd,
    *,
    serves: Sequence[str] = (),
) -> TurnEvent:
    """Build the event that a delegation completed.

    Args:
        caller: The delegating SME.
        target: The SME asked.
        ask_id: The ask's event ID, or an empty string if none was sent.
        duration: How long the delegation took.
        end: How it ended, with the answer or why there is none.
        serves: The operator asks of the caller's turn the delegation is for, or empty
            for all of them.

    Returns:
        A `delegation.completed` event.
    """
    fields: dict[str, object] = {
        "ask_id": ask_id,
        "duration_ms": int(duration.total_seconds() * 1000),
        "outcome": end.outcome.value,
        "answer": end.answer[:MAX_EVENT_TEXT],
    }
    if serves:
        fields["serves"] = list(serves)
    return _event(TurnEventKind.DELEGATION_COMPLETED, caller, target, fields)


async def delegate(  # noqa: PLR0913
    delegation: Delegation,
    caller: AgentId,
    target: str,
    request: str,
    *,
    kind: DelegationKind = DelegationKind.DELEGATE,
    wait: timedelta = timedelta(0),
    issue: IssueKey | None = None,
    serves: Sequence[str] = (),
) -> DelegationResult:
    """Hand a request or a question to another SME, waiting for its answer at most briefly.

    Args:
        delegation: What the caller's turn delegates through.
        caller: The delegating SME.
        target: The agent ID, scope id, tracker key, name or slug of the SME to ask.
        request: What to ask, already redacted.
        kind: Whether it hands over work or asks a question only.
        wait: How long to wait for the answer within the caller's turn, capped at the
            delegation's `max_wait`. Zero sends it and returns at once.
        issue: The tracker issue the request is about, which the target may read and
            comment on while it answers, or None.
        serves: The operator asks of the caller's turn the request is for, as the model
            named them, so its reply reaches only their conversations; empty for all.

    Returns:
        The handle, with the target's answer when it completed within the wait.

    Raises:
        DelegationRefusedError: If a guardrail refuses the target, or it cannot take a
            turn now.
        DelegationFailedError: If its turn ended without completing within the wait.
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
        end = DelegationEnd(outcome, answer)
        event = completed_event(caller, chosen, ask_id, duration, end, serves=serves)
        await emit_safely(delegation.observer, event)

    chain = delegation.chain.extend(caller)
    sent = request if kind is DelegationKind.DELEGATE else f"{QUESTION_PREFIX}{request}"
    try:
        ask_id = await delegation.delegator.send(
            caller, chosen.agent_id, sent, chain, kind, issue=issue, serves=serves
        )
    except DelegationRefusedError as error:
        await emit_safely(delegation.observer, started_event(caller, chosen, "", sent, serves))
        await complete("", DelegationOutcome.REFUSED, str(error))
        raise
    await emit_safely(delegation.observer, started_event(caller, chosen, ask_id, sent, serves))
    handle = DelegationHandle(ask_id, chosen.agent_id, kind, chosen.autonomy)
    waited = min(max(wait, timedelta(0)), delegation.max_wait)
    answer = None
    if waited > timedelta(0):
        try:
            answer = await delegation.delegator.answer(chosen.agent_id, ask_id, waited)
        except asyncio.CancelledError:
            await complete(ask_id, DelegationOutcome.SENT, "")
            raise
    if answer is None:
        await complete(ask_id, DelegationOutcome.SENT, "")
        return DelegationResult(handle)
    if not answer.ok:
        msg = f"{chosen.agent_id}'s turn ended without an answer: {answer.text}"
        await complete(ask_id, DelegationOutcome.FAILED, msg)
        raise DelegationFailedError(msg)
    await complete(ask_id, DelegationOutcome.ANSWERED, answer.text)
    return DelegationResult(handle, answer)


def reply_event(  # noqa: PLR0913
    *,
    caller: AgentId,
    target: AgentId,
    handle: str,
    kind: DelegationKind,
    answer: DelegationAnswer,
    at: datetime,
    further: bool = False,
) -> Event:
    """Build the wake event that brings a delegation's reply back to its caller.

    Args:
        caller: The SME that sent the delegation, which the event wakes.
        target: The SME that replied.
        handle: The delegation's ID.
        kind: What the delegation asked.
        answer: The reply, or why the target's turn ended without one.
        at: When the reply was given.
        further: Whether this passes on more from the target after its first reply, such
            as what came of a request it delegated onward.

    Returns:
        A `delegation_replied` event for the caller, keyed by the delegation alone for its
        first reply and by the delegation and time for a further one.
    """
    noun = kind.noun
    if further:
        parts: tuple[str, ...] = (handle, at.isoformat())
        subject = f"{target} sent more on {noun} {handle}: {answer.text}"
    elif answer.ok:
        parts = (handle,)
        subject = f"{target} replied to {noun} {handle}: {answer.text}"
    else:
        parts = (handle,)
        subject = f"{target}'s turn on {noun} {handle} ended without a reply: {answer.text}"
    return Event(
        event_id=event_key(WakeReason.DELEGATION_REPLIED, DELEGATION_SOURCE, *parts),
        agent_id=caller,
        reason=WakeReason.DELEGATION_REPLIED,
        occurred_at=at,
        subject=subject,
        actor=delegator_actor(target),
        source=DELEGATION_SOURCE,
    )


def is_delegation_reply(wake: Wake) -> bool:
    """Tell whether a wake brings back a delegation's reply.

    Args:
        wake: The wake.

    Returns:
        True if any of its events is a `delegation_replied` event.
    """
    return WakeReason.DELEGATION_REPLIED in wake.reasons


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
