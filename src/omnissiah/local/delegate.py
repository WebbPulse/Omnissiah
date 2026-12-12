"""Delegation in local mode: an SME's request runs another SME's turn inside `omnissiah up`.

`LocalDelegator` sends a delegated request the way `OperatorChannel` sends an operator's
ask: it is recorded in the turn stream and the audit trail and queued as a wake the
supervisor claims at once, and `OperatorReplyRuntime` records the target's final message
under `REPLY_TOOL`, where the delegator finds it. Each request's chain is kept in memory
by its ask's event ID, so the target's toolset delegates under it. While a caller waits,
`WaitingTurns` frees its slot of the supervisor's concurrency cap.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from omnissiah.core.ask import REPLY_TOOL, ask_event, asked_record
from omnissiah.core.delegation import (
    DEFAULT_DELEGATION_TIMEOUT,
    Delegation,
    DelegationAnswer,
    DelegationChain,
    DelegationDirectory,
    DelegationRefusedError,
    DirectoryReader,
    WaitingTurns,
    delegating_sme,
    delegation_directory,
    delegator_actor,
)
from omnissiah.core.manifest import TrackerScopeKind
from omnissiah.core.models import AuditOutcome, Scope, Wake
from omnissiah.core.registry import SmeStatus
from omnissiah.core.sme_tree import build_sme_tree, with_issue_teams
from omnissiah.local.audit_store import AuditReader

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from pathlib import Path

    from omnissiah.core.ask import TurnObservers
    from omnissiah.core.interfaces import AuditSink, KillSwitch, LockQueue, RegistryStore, Tracker
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import AgentId
    from omnissiah.core.registry import TrackerProject
    from omnissiah.local.turn_stream import SqliteTurnStream

logger = logging.getLogger(__name__)

POLL_INTERVAL: Final = timedelta(seconds=1)
DIRECTORY_TTL: Final = timedelta(minutes=5)
THREAD_PREFIX: Final = "delegation-"

type ReplyLookup = Callable[[AgentId, str], Awaitable[DelegationAnswer | None]]
type Sleep = Callable[[float], Awaitable[None]]


def _now() -> datetime:
    """Read the current time.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


def audit_replies(data_dir: Path) -> ReplyLookup:
    """Find SMEs' replies to asks in the local audit store.

    Args:
        data_dir: The local-mode data directory.

    Returns:
        A lookup giving the reply recorded for an ask, or None while there is none.
    """
    reader = AuditReader(data_dir)

    async def lookup(agent_id: AgentId, ask_id: str) -> DelegationAnswer | None:
        """Read the reply to one ask.

        Args:
            agent_id: The SME asked.
            ask_id: The ask's event ID.

        Returns:
            The reply, or None if there is none yet.
        """
        entries = await reader.by_tool(agent_id, (REPLY_TOOL,))
        for entry in reversed(entries):
            if ask_id in entry.cause:
                return DelegationAnswer(ok=entry.outcome is AuditOutcome.DONE, text=entry.detail)
        return None

    return lookup


class LocalDelegator:
    """A `Delegator` over the local queue, turn stream, audit trail and registry."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        registry: RegistryStore,
        queue: LockQueue,
        stream: SqliteTurnStream,
        audit: AuditSink,
        replies: ReplyLookup,
        kill_switch: KillSwitch | None = None,
        waiting: WaitingTurns | None = None,
        clock: Callable[[], datetime] = _now,
        sleep: Sleep = asyncio.sleep,
        poll_interval: timedelta = POLL_INTERVAL,
    ) -> None:
        """Bind the delegator to a running `omnissiah up`.

        Args:
            registry: The SME registry, read for the target's status.
            queue: The queue the request is enqueued on.
            stream: The turn stream, which keeps the request's thread and caller.
            audit: Where the request is recorded.
            replies: Finds the target's reply to the request.
            kill_switch: The global kill switch, or None to skip that check.
            waiting: Counts turns blocked on an answer, or None to count none.
            clock: Returns the current time.
            sleep: Waits a number of seconds between looks for the reply.
            poll_interval: How often to look for the reply.
        """
        self._registry = registry
        self._queue = queue
        self._stream = stream
        self._audit = audit
        self._replies = replies
        self._kill_switch = kill_switch
        self._waiting = waiting
        self._clock = clock
        self._sleep = sleep
        self._poll = poll_interval.total_seconds()
        self._chains: dict[str, DelegationChain] = {}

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
            msg = f"{target} has no SME running; it may have been opted out or retired"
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

    async def send(
        self, caller: AgentId, target: AgentId, request: str, chain: DelegationChain
    ) -> str:
        """Record a request and queue it as an ask from the caller, claimable at once.

        Args:
            caller: The delegating SME.
            target: The SME asked.
            request: What it is asked, already redacted.
            chain: The chain the target's turn runs under, the caller included.

        Returns:
            The ask's event ID.
        """
        await self._check(target)
        now = self._clock()
        actor = delegator_actor(caller)
        event = ask_event(target, now, request, actor)
        self._chains[event.event_id] = chain
        thread = f"{THREAD_PREFIX}{caller}"
        await self._stream.record_ask(target, event.event_id, thread, actor, now)
        await self._audit.record(asked_record(event))
        await self._queue.enqueue(Wake(agent_id=target, events=(event,)), not_before=now)
        return event.event_id

    async def answer(
        self, target: AgentId, ask_id: str, max_wait: timedelta
    ) -> DelegationAnswer | None:
        """Wait for the target's reply to an ask, freeing the caller's turn slot meanwhile.

        Args:
            target: The SME asked.
            ask_id: The ask's event ID.
            max_wait: How long to wait.

        Returns:
            The reply, or None if none arrived in time.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_wait.total_seconds()
        if self._waiting is not None:
            self._waiting.enter()
        try:
            while True:
                found = await self._replies(target, ask_id)
                if found is not None:
                    self._chains.pop(ask_id, None)
                    return found
                left = deadline - loop.time()
                if left <= 0:
                    return None
                await self._sleep(min(self._poll, left))
        finally:
            if self._waiting is not None:
                self._waiting.leave()

    def chain_for(self, wake: Wake) -> DelegationChain:
        """Find the chain a turn runs under from the delegated asks its wake carries.

        Args:
            wake: The turn's wake.

        Returns:
            The longest chain of its delegated asks; for an ask sent before a restart,
            just its caller; empty for a wake no SME delegated.
        """
        chains = [DelegationChain()]
        for event in wake.events:
            caller = delegating_sme(event)
            if caller is None:
                continue
            chains.append(self._chains.get(event.event_id, DelegationChain((caller,))))
        return max(chains, key=lambda chain: chain.depth)


class TreeDirectory:
    """Reads the SME tree from the manifest and the tracker, at most once per interval."""

    def __init__(
        self,
        manifest: Manifest,
        tracker: Tracker,
        *,
        registry: RegistryStore | None = None,
        ttl: timedelta = DIRECTORY_TTL,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        """Bind the directory.

        Args:
            manifest: The manifest whose scopes are the tree's nodes.
            tracker: The tracker, read for projects and initiatives.
            registry: The SME registry, read so the directory lists only the SMEs that
                could take a turn, or None to list every node of the tree.
            ttl: How long a tree read stays fresh.
            clock: Returns the current time.
        """
        self._manifest = manifest
        self._tracker = tracker
        self._registry = registry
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
        directory = delegation_directory(tree, self._manifest, smes)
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
        timeout: timedelta = DEFAULT_DELEGATION_TIMEOUT,
    ) -> None:
        """Bind the factory.

        Args:
            delegator: Sends requests and waits for answers.
            directory: Reads the SMEs a delegation may name.
            observers: Opens the turn's observer, which sees each delegation, or None.
            timeout: How long each delegation waits for its answer.
        """
        self._delegator = delegator
        self._directory = directory
        self._observers = observers
        self._timeout = timeout

    async def __call__(self, wake: Wake | None) -> Delegation:
        """Build what one turn delegates through.

        Args:
            wake: The turn's wake, if known.

        Returns:
            The delegation, under the chain the wake's delegated asks carry.
        """
        chain = DelegationChain() if wake is None else self._delegator.chain_for(wake)
        observer = None
        if wake is not None and self._observers is not None:
            try:
                observer = await self._observers(wake)
            except Exception:
                logger.exception("opening a turn observer for delegation failed")
        return Delegation(
            delegator=self._delegator,
            directory=self._directory,
            chain=chain,
            observer=observer,
            timeout=self._timeout,
        )
