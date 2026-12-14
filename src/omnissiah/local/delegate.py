"""Delegation in local mode: an SME's request runs another SME's turn inside `omnissiah up`.

`LocalDelegator` sends a delegated request the way `OperatorChannel` sends an operator's
ask: it is recorded in the turn stream and the audit trail and queued as a wake the
supervisor claims at once, and the delegation is kept open in `SqliteDelegationStore`.
When the target's turn ends, `settle` records its final message as the reply and, unless
the caller is still waiting for it within its own turn, queues it back to the caller as a
`delegation_replied` wake. When the caller was passing on a request another SME sent it,
the turn that handles the reply passes its own final message on to that SME as a further
reply: each delegation records as its parents only the upstream requests it was sent for,
which a turn handling several names in `for_asks`, and the further reply goes to those
alone. A delegation recorded before parents were narrowed keeps the parents it has, and
one with none passes nothing on. While a caller waits, `WaitingTurns` frees its slot of the supervisor's concurrency
cap.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from omnissiah.core.ask import (
    ask_event,
    ask_ids,
    asked_record,
    replies_by_ask,
    reply_of,
    served_asks,
    with_absorbed,
)
from omnissiah.core.delegation import (
    MAX_DELEGATION_WAIT,
    Delegation,
    DelegationAnswer,
    DelegationChain,
    DelegationDirectory,
    DelegationKind,
    DelegationRefusedError,
    DirectoryReader,
    WaitingTurns,
    delegating_sme,
    delegation_directory,
    delegator_actor,
    reply_event,
)
from omnissiah.core.manifest import TrackerScopeKind
from omnissiah.core.models import AuditOutcome, Scope, Wake
from omnissiah.core.registry import SmeStatus
from omnissiah.core.sme_tree import build_sme_tree, with_issue_teams
from omnissiah.local.delegation_store import DelegationEntry, DelegationStatus

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from omnissiah.core.ask import TurnObservers
    from omnissiah.core.interfaces import (
        AuditSink,
        AutonomyOverrides,
        KillSwitch,
        LockQueue,
        RegistryStore,
        Tracker,
    )
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import AgentId, IssueKey, TurnResult
    from omnissiah.core.registry import TrackerProject
    from omnissiah.local.delegation_store import SqliteDelegationStore
    from omnissiah.local.turn_stream import SqliteTurnStream

logger = logging.getLogger(__name__)

DIRECTORY_TTL: Final = timedelta(minutes=5)
THREAD_PREFIX: Final = "delegation-"


def _now() -> datetime:
    """Read the current time.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class QueuedReply:
    """A reply queued back to a delegation's caller as a `delegation_replied` wake.

    Attributes:
        entry: The delegation, answered.
        event_id: The ID of the wake's event.
        further: Whether it passes on more after the delegation's first reply.
    """

    entry: DelegationEntry
    event_id: str
    further: bool


class LocalDelegator:
    """A `Delegator` over the local queue, turn stream, audit trail, registry and store."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        registry: RegistryStore,
        queue: LockQueue,
        stream: SqliteTurnStream,
        audit: AuditSink,
        store: SqliteDelegationStore,
        kill_switch: KillSwitch | None = None,
        waiting: WaitingTurns | None = None,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        """Bind the delegator to a running `omnissiah up`.

        Args:
            registry: The SME registry, read for the target's status.
            queue: The queue the request and its reply are enqueued on.
            stream: The turn stream, which keeps the request's thread and caller.
            audit: Where the request is recorded.
            store: Keeps each delegation open until its reply comes back.
            kill_switch: The global kill switch, or None to skip that check.
            waiting: Counts turns blocked on an answer, or None to count none.
            clock: Returns the current time.
        """
        self._registry = registry
        self._queue = queue
        self._stream = stream
        self._audit = audit
        self._store = store
        self._kill_switch = kill_switch
        self._waiting = waiting
        self._clock = clock
        self._waiters: dict[str, asyncio.Future[DelegationAnswer]] = {}

    async def _check(self, target: AgentId) -> None:
        """Refuse if the target could not take a turn now.

        Args:
            target: The SME asked.

        Raises:
            DelegationRefusedError: If it is unknown, retired or paused, or the kill switch
                is engaged.
        """
        try:
            sme = await self._registry.get(target)
        except KeyError:
            msg = f"unknown target {target!r}: the registry lists no SME with that id"
            raise DelegationRefusedError(msg) from None
        if sme.status is SmeStatus.RETIRED:
            msg = f"{target} is retired and takes no turns"
            raise DelegationRefusedError(msg)
        if sme.status is SmeStatus.PAUSED:
            msg = f"{target} is paused and takes no turns until a person resumes it"
            raise DelegationRefusedError(msg)
        if self._kill_switch is not None and await self._kill_switch.kill_switch() is not None:
            msg = "the kill switch is engaged, so no SME takes a turn"
            raise DelegationRefusedError(msg)

    async def send(  # noqa: PLR0913
        self,
        caller: AgentId,
        target: AgentId,
        request: str,
        chain: DelegationChain,
        kind: DelegationKind,
        *,
        issue: IssueKey | None = None,
        parents: Sequence[str] = (),
        cause: Sequence[str] = (),
    ) -> str:
        """Record a request, keep it open, and queue it as an ask from the caller.

        Args:
            caller: The delegating SME.
            target: The SME asked.
            request: What it is asked, already redacted.
            chain: The chain the target's turn runs under, the caller included.
            kind: What it asks of the target.
            issue: The tracker issue the request is about, carried on the ask, or None.
            parents: The delegations the caller's turn was handling, whose callers hear
                what came of this one.
            cause: The IDs of the events that woke the caller's turn.

        Returns:
            The ask's event ID, which is the delegation's ID.
        """
        await self._check(target)
        now = self._clock()
        actor = delegator_actor(caller)
        event = ask_event(target, now, request, actor, issue)
        entry = DelegationEntry(
            delegation_id=event.event_id,
            caller=caller,
            target=target,
            kind=kind,
            request=request,
            chain=chain,
            sent_at=now,
            parents=tuple(parents),
            cause=tuple(cause),
        )
        await self._store.open(entry)
        thread = f"{THREAD_PREFIX}{caller}"
        await self._stream.record_ask(target, event.event_id, thread, actor, now)
        await self._audit.record(asked_record(event))
        await self._queue.enqueue(Wake(agent_id=target, events=(event,)), not_before=now)
        return event.event_id

    async def answer(
        self, target: AgentId, ask_id: str, max_wait: timedelta
    ) -> DelegationAnswer | None:
        """Wait for the target's reply to an ask, freeing the caller's turn slot meanwhile.

        A reply that arrives while the caller waits is handed to it here instead of being
        queued back as a wake.

        Args:
            target: The SME asked.
            ask_id: The ask's event ID.
            max_wait: How long to wait.

        Returns:
            The reply, or None if none arrived in time, in which case it reaches the caller
            later as a wake.
        """
        entry = await self._store.get(ask_id)
        if entry is None or entry.target != target or entry.status is not DelegationStatus.OPEN:
            return None
        waiter: asyncio.Future[DelegationAnswer] = asyncio.get_running_loop().create_future()
        self._waiters[ask_id] = waiter
        if self._waiting is not None:
            self._waiting.enter()
        try:
            async with asyncio.timeout(max_wait.total_seconds()):
                return await waiter
        except TimeoutError:
            return None
        finally:
            self._waiters.pop(ask_id, None)
            if self._waiting is not None:
                self._waiting.leave()

    async def settle(
        self, wake: Wake, result: TurnResult | None, upstream: Sequence[str] = ()
    ) -> tuple[QueuedReply, ...]:
        """Give the reply of a finished turn to every delegation it was answering.

        Each delegated ask the turn took is answered with its final message: handed to a
        caller still waiting for it, otherwise queued back to the caller as a
        `delegation_replied` wake. When the turn handled replies to delegations it had
        sent while passing on another SME's request, or other work started while handling
        one, its final message also goes to that SME as a further reply: only to the
        requests each replied delegation recorded as its parents when it was sent, so a
        reply traced to no request passes nothing on. When several delegations share the
        message, each gets its own `<reply ask="...">` block, or the rest of the message
        with a note that the turn answered the others too, as `replies_by_ask` gives it.

        Args:
            wake: The wake the turn started from.
            result: The turn's result, or None if the turn raised.
            upstream: Further delegations the turn's work was started for, such as those
                a finished subagent's launching turn was handling.

        Returns:
            The replies queued back as wakes: to the delegations this turn answered whose
            callers were not waiting for them, then the further replies.
        """
        taken = wake if result is None else with_absorbed(wake, result)
        outcome, text = reply_of(result)
        ok = outcome is AuditOutcome.DONE
        delegated = tuple(
            dict.fromkeys(e.event_id for e in taken.events if delegating_sme(e) is not None)
        )
        firsts = replies_by_ask(text, delegated) if ok else {}
        now = self._clock()
        done: set[str] = set()
        queued: list[QueuedReply] = []
        for ask_id in delegated:
            answer = DelegationAnswer(ok=ok, text=firsts.get(ask_id, text))
            entry = await self._store.answer(ask_id, answer, now)
            if entry is None:
                continue
            done.add(entry.delegation_id)
            waiter = self._waiters.get(entry.delegation_id)
            if waiter is not None and not waiter.done():
                waiter.set_result(answer)
                continue
            event_id = await self._reply(entry, answer, now, further=False)
            queued.append(QueuedReply(entry, event_id, further=False))
        replied = await self._store.replied(event.event_id for event in taken.events)
        parent_ids = dict.fromkeys((*(p for entry in replied for p in entry.parents), *upstream))
        parents: list[DelegationEntry] = []
        for parent_id in parent_ids:
            if parent_id in done:
                continue
            parent = await self._store.get(parent_id)
            if parent is None or parent.target != wake.agent_id:
                continue
            if parent.status is DelegationStatus.ANSWERED:
                parents.append(parent)
        further = replies_by_ask(text, [p.delegation_id for p in parents]) if ok else {}
        for parent in parents:
            answer = DelegationAnswer(ok=ok, text=further.get(parent.delegation_id, text))
            event_id = await self._reply(parent, answer, now, further=True)
            queued.append(QueuedReply(parent, event_id, further=True))
        return tuple(queued)

    async def _reply(
        self, entry: DelegationEntry, answer: DelegationAnswer, at: datetime, *, further: bool
    ) -> str:
        """Queue a delegation's reply back to its caller as a wake.

        Args:
            entry: The delegation.
            answer: The reply.
            at: When it was given.
            further: Whether it passes on more after the delegation's first reply.

        Returns:
            The ID of the wake's event.
        """
        event = reply_event(
            caller=entry.caller,
            target=entry.target,
            handle=entry.delegation_id,
            kind=entry.kind,
            answer=answer,
            at=at,
            further=further,
        )
        await self._store.link_reply(event.event_id, entry.delegation_id)
        await self._queue.enqueue(Wake(agent_id=entry.caller, events=(event,)), not_before=at)
        return event.event_id

    async def chain_for(self, wake: Wake) -> DelegationChain:
        """Find the chain a turn runs under from the delegations its wake carries.

        Args:
            wake: The turn's wake.

        Returns:
            The longest chain among its delegated asks and the replies it brings back: an
            ask's own chain, or just its caller when the store does not know it; a reply's
            caller's chain. Empty for a wake that carries neither.
        """
        chains = [DelegationChain()]
        for event in wake.events:
            caller = delegating_sme(event)
            if caller is None:
                continue
            entry = await self._store.get(event.event_id)
            chains.append(DelegationChain((caller,)) if entry is None else entry.chain)
        replied = await self._store.replied(event.event_id for event in wake.events)
        chains.extend(DelegationChain(entry.chain.waiting[:-1]) for entry in replied)
        return max(chains, key=lambda chain: chain.depth)

    async def parents_for(self, wake: Wake) -> tuple[str, ...]:
        """Find the delegations a turn is handling, whose callers hear what it sends on.

        Args:
            wake: The turn's wake.

        Returns:
            The delegated asks it carries, then the upstream delegations of the replies it
            brings back, each once.
        """
        upstream = await self.upstream_of(wake)
        return tuple(dict.fromkeys(parent for ids in upstream.values() for parent in ids))

    async def upstream_of(self, wake: Wake) -> dict[str, tuple[str, ...]]:
        """Map what a turn may name in `for_asks` to the delegations it stands for.

        Args:
            wake: The turn's wake.

        Returns:
            Each delegated ask the wake carries, standing for itself, then each delegation
            whose reply it brings back, standing for the upstream delegations that one was
            sent for, which may be none.
        """
        found: dict[str, tuple[str, ...]] = {
            event.event_id: (event.event_id,)
            for event in wake.events
            if delegating_sme(event) is not None
        }
        for entry in await self._store.replied(event.event_id for event in wake.events):
            found.setdefault(entry.delegation_id, entry.parents)
        return found


class _TurnDelegator:
    """A `Delegator` for one turn, which ties what the turn sends to what it was handling."""

    def __init__(
        self,
        delegator: LocalDelegator,
        upstream: Mapping[str, Sequence[str]],
        cause: Sequence[str] = (),
        asks: Sequence[str] = (),
    ) -> None:
        """Bind the turn's delegator.

        Args:
            delegator: The process's delegator.
            upstream: What the turn may name in `for_asks`, each mapped to the
                delegations it stands for, as `LocalDelegator.upstream_of` gives them.
            cause: The IDs of the events that woke the turn.
            asks: The operator asks among them.
        """
        self._delegator = delegator
        self._upstream = {name: tuple(ids) for name, ids in upstream.items()}
        self._parents = tuple(dict.fromkeys(p for ids in self._upstream.values() for p in ids))
        self._cause = tuple(cause)
        self._asks = tuple(asks)

    def _parents_for(self, serves: Sequence[str]) -> tuple[str, ...]:
        """Choose the delegations upstream whose callers hear what comes of a request.

        Args:
            serves: What the model named in `for_asks`, if anything.

        Returns:
            The delegations the names stand for when the model named any of the turn's
            asks or delegations, which is none when it named only operator asks;
            otherwise the one delegation the turn is handling, or none.

        Raises:
            DelegationRefusedError: If the turn handles several delegations and the model
                named none of them, so the request cannot be traced to one.
        """
        names = tuple(self._upstream)
        named = served_asks(serves, tuple(dict.fromkeys((*names, *self._asks))))
        if named:
            chosen = (p for name in named for p in self._upstream.get(name, ()))
            return tuple(dict.fromkeys(chosen))
        if len(self._parents) <= 1:
            return self._parents
        listed = ", ".join(names)
        msg = (
            f"this turn is handling {len(self._parents)} requests from other SMEs, so "
            "name in for_asks the ones this is for, and what comes of it goes back only "
            f"to them. Name any of: {listed}"
        )
        raise DelegationRefusedError(msg)

    def _cause_for(self, serves: Sequence[str]) -> tuple[str, ...]:
        """Narrow the turn's cause to the asks a request is sent for.

        Args:
            serves: The asks the model named, if any.

        Returns:
            The asks named and the turn's other events, or the whole cause when it named
            none of the turn's asks.
        """
        served = served_asks(serves, self._asks)
        if not served:
            return self._cause
        return (*served, *(event_id for event_id in self._cause if event_id not in self._asks))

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
        """Send a request from the turn, recording the asks it is for as its cause.

        Args:
            caller: The delegating SME.
            target: The SME asked.
            request: What it is asked, already redacted.
            chain: The chain the target's turn runs under, the caller included.
            kind: What it asks of the target.
            issue: The tracker issue the request is about, or None.
            serves: The asks and delegations of the turn it is for, as the model named
                them, or empty for all of them.

        Returns:
            The delegation's ID.

        Raises:
            DelegationRefusedError: If the request cannot be traced to one of several
                delegations the turn handles, as `_parents_for` decides.
        """
        return await self._delegator.send(
            caller,
            target,
            request,
            chain,
            kind,
            issue=issue,
            parents=self._parents_for(serves),
            cause=self._cause_for(serves),
        )

    async def answer(
        self, target: AgentId, ask_id: str, max_wait: timedelta
    ) -> DelegationAnswer | None:
        """Wait briefly for a reply within the turn.

        Args:
            target: The SME asked.
            ask_id: The ask's event ID.
            max_wait: How long to wait.

        Returns:
            The reply, or None if none arrived in time.
        """
        return await self._delegator.answer(target, ask_id, max_wait)


class TreeDirectory:
    """Reads the SME tree from the manifest and the tracker, at most once per interval."""

    def __init__(  # noqa: PLR0913
        self,
        manifest: Manifest,
        tracker: Tracker,
        *,
        registry: RegistryStore | None = None,
        overrides: AutonomyOverrides | None = None,
        ttl: timedelta = DIRECTORY_TTL,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        """Bind the directory.

        Args:
            manifest: The manifest whose scopes are the tree's nodes.
            tracker: The tracker, read for projects and initiatives.
            registry: The SME registry, read so the directory lists only the SMEs that
                could take a turn, or None to list every node of the tree.
            overrides: The runtime autonomy overrides, read so each SME is listed at the
                autonomy its tools enforce, or None for the manifest's levels.
            ttl: How long a tree read stays fresh.
            clock: Returns the current time.
        """
        self._manifest = manifest
        self._tracker = tracker
        self._registry = registry
        self._overrides = overrides
        self._ttl = ttl
        self._clock = clock
        self._cached: tuple[datetime, DelegationDirectory] | None = None

    async def __call__(self) -> DelegationDirectory:
        """Read the SMEs a delegation may name.

        Returns:
            The directory, from the cache while it is fresh.
        """
        now = self._clock()
        if self._cached is not None and now - self._cached[0] < self._ttl:
            return self._cached[1]
        projects = await self._issue_teamed(await self._tracker.list_projects())
        initiatives = await self._tracker.list_initiatives()
        tree = build_sme_tree(self._manifest, projects, initiatives)
        smes = None if self._registry is None else await self._registry.list_smes()
        levels = None if self._overrides is None else await self._overrides.levels()
        directory = delegation_directory(tree, self._manifest, smes, levels)
        self._cached = (now, directory)
        return directory

    async def _issue_teamed(self, projects: Sequence[TrackerProject]) -> list[TrackerProject]:
        """Give each manifest project without teams the teams of its open issues.

        Args:
            projects: The tracker projects.

        Returns:
            The projects, those the manifest scopes and the tracker gives no team carrying
            the teams of their open issues.
        """
        scoped = {
            scope.tracker.id
            for scope in self._manifest.scopes
            if scope.tracker.kind is TrackerScopeKind.PROJECT
        }
        issue_teams: dict[str, set[str]] = {}
        for project in projects:
            if project.team_keys or project.project_id not in scoped:
                continue
            scope = Scope(project_ids=frozenset({project.project_id}))
            issues = await self._tracker.list_scope(scope)
            issue_teams[project.project_id] = {issue.team_key for issue in issues}
        return with_issue_teams(projects, issue_teams)


class LocalDelegations:
    """Gives each SME turn in `omnissiah up` what it delegates through."""

    def __init__(
        self,
        delegator: LocalDelegator,
        directory: DirectoryReader,
        observers: TurnObservers | None = None,
        max_wait: timedelta = MAX_DELEGATION_WAIT,
    ) -> None:
        """Bind the factory.

        Args:
            delegator: Sends requests and settles their replies.
            directory: Reads the SMEs a delegation may name.
            observers: Opens the turn's observer, which sees each delegation, or None.
            max_wait: The longest a caller may wait for an answer within its turn.
        """
        self._delegator = delegator
        self._directory = directory
        self._observers = observers
        self._max_wait = max_wait

    async def __call__(self, wake: Wake | None) -> Delegation:
        """Build what one turn delegates through.

        Args:
            wake: The turn's wake, if known.

        Returns:
            The delegation, under the chain the wake's delegations carry.
        """
        chain = DelegationChain()
        upstream: dict[str, tuple[str, ...]] = {}
        cause: tuple[str, ...] = ()
        asks: tuple[str, ...] = ()
        if wake is not None:
            chain = await self._delegator.chain_for(wake)
            upstream = await self._delegator.upstream_of(wake)
            cause = tuple(event.event_id for event in wake.events)
            asks = ask_ids(wake)
        observer = None
        if wake is not None and self._observers is not None:
            try:
                observer = await self._observers(wake)
            except Exception:
                logger.exception("opening a turn observer for delegation failed")
        return Delegation(
            delegator=_TurnDelegator(self._delegator, upstream, cause, asks),
            directory=self._directory,
            chain=chain,
            observer=observer,
            max_wait=self._max_wait,
        )
