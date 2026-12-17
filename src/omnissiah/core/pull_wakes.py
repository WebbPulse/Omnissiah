"""Keeping pull request wakes to one owner, and off pull requests that already finished.

A pull request wakes the single SME that owns it most specifically. When a project scope
derived from a team scope owns it, by a linked issue or a learned footprint, the team's
hub SME is not woken alongside it: `narrow_owners` drops the hub.

A pull request Omnissiah's App opened belongs first to the SME that opened it. Every SME
pushes from a subagent worktree branch named `<prefix><agent id>/<name>`
(`omnissiah.core.worktrees`), so the head branch names the opener: `pull_opener` reads
it back, and the opener joins the pull request's owners before they are narrowed, which
drops its team's hub.

Once a pull request merges or closes, nothing else about it wakes anyone. `FinishedPulls`
records each pull request seen finishing and whether Omnissiah's App opened it.
`FinishedPulls.live` drops every event about a finished pull request except its merge or
close, and keeps that only when the App opened the pull request, so an SME hears that its
own pull request finished and nothing about anyone else's. `FinishedPullQueue` applies it
to each wake as it is claimed, so events queued before the pull request finished are
dropped too.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace
from typing import TYPE_CHECKING

from omnissiah.core.models import AgentId, Wake, WakeReason
from omnissiah.core.registry import sme_id
from omnissiah.core.worktrees import DEFAULT_BRANCH_PREFIX

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from datetime import datetime, timedelta

    from omnissiah.core.interfaces import LockQueue
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import Event, Lease

type OwnerNarrower = Callable[[frozenset[AgentId]], frozenset[AgentId]]
type OpenerFinder = Callable[[str], AgentId | None]

GITHUB_SOURCE_PREFIX = "github:"
FINISHED_REASONS = frozenset({WakeReason.PR_MERGED, WakeReason.PR_CLOSED})
DEFAULT_FINISHED_LIMIT = 4096


def narrow_owners(manifest: Manifest, owners: frozenset[AgentId]) -> frozenset[AgentId]:
    """Drop each team hub SME whose own project SME already owns the pull request.

    Args:
        manifest: The scope manifest, with any derived scopes.
        owners: The SMEs routing found for a pull request.

    Returns:
        The owners less every team scope's SME when an SME of a scope derived from that
        team scope is among them.
    """
    teams = {scope.id: sme_id(scope.tracker) for scope in manifest.scopes}
    covered = {
        teams[scope.derived_from]
        for scope in manifest.scopes
        if scope.derived_from in teams and sme_id(scope.tracker) in owners
    }
    return owners - covered


def owner_narrower(manifest: Manifest) -> OwnerNarrower:
    """Bind `narrow_owners` to a manifest.

    Args:
        manifest: The scope manifest, with any derived scopes.

    Returns:
        A function narrowing a pull request's owners to the most specific ones.
    """

    def narrow(owners: frozenset[AgentId]) -> frozenset[AgentId]:
        """Narrow owners against the bound manifest.

        Args:
            owners: The SMEs routing found.

        Returns:
            The most specific of them.
        """
        return narrow_owners(manifest, owners)

    return narrow


def branch_agent(head_ref: str, prefix: str = DEFAULT_BRANCH_PREFIX) -> AgentId | None:
    """Read the agent a subagent worktree branch belongs to.

    Args:
        head_ref: The branch, such as `omnissiah/project-OMNI/fix-login`.
        prefix: The prefix worktree branches are named with.

    Returns:
        The agent ID between the prefix and the worktree name, or None for a branch not
        named `<prefix><agent id>/<name>`.
    """
    if not head_ref.startswith(prefix):
        return None
    agent, _, name = head_ref.removeprefix(prefix).partition("/")
    if not agent or not name:
        return None
    return AgentId(agent)


def pull_opener(manifest: Manifest, head_ref: str) -> AgentId | None:
    """Find the SME that opened a pull request from its head branch.

    Args:
        manifest: The scope manifest, with any derived scopes.
        head_ref: The pull request's head branch.

    Returns:
        The SME the branch names, or None when the branch names no SME of the manifest.
    """
    agent = branch_agent(head_ref)
    if agent is None or agent not in {sme_id(scope.tracker) for scope in manifest.scopes}:
        return None
    return agent


def opener_finder(manifest: Manifest) -> OpenerFinder:
    """Bind `pull_opener` to a manifest.

    Args:
        manifest: The scope manifest, with any derived scopes.

    Returns:
        A function naming the SME that opened a pull request from its head branch.
    """

    def find(head_ref: str) -> AgentId | None:
        """Find the opener against the bound manifest.

        Args:
            head_ref: The pull request's head branch.

        Returns:
            The SME the branch names, or None.
        """
        return pull_opener(manifest, head_ref)

    return find


def pull_of(event: Event) -> tuple[str, int] | None:
    """Name the GitHub pull request an event is about.

    Args:
        event: The event.

    Returns:
        The repository as `owner/name`, casefolded, and the number, or None for an event
        that names no pull request or does not come from GitHub.
    """
    if event.pull_request is None or not event.source.startswith(GITHUB_SOURCE_PREFIX):
        return None
    return event.source.removeprefix(GITHUB_SOURCE_PREFIX).casefold(), event.pull_request


class FinishedPulls:
    """The pull requests seen merged or closed, and whether Omnissiah's App opened each."""

    def __init__(self, limit: int = DEFAULT_FINISHED_LIMIT) -> None:
        """Start with none.

        Args:
            limit: How many finished pull requests to remember; the oldest go first.
        """
        self._limit = limit
        self._finished: OrderedDict[tuple[str, int], bool] = OrderedDict()

    def note(self, repo: str, number: int, *, own: bool) -> None:
        """Record a pull request that merged or closed.

        Args:
            repo: The repository as `owner/name`.
            number: The pull request number.
            own: Whether Omnissiah's App opened it.
        """
        key = (repo.casefold(), number)
        self._finished[key] = own
        self._finished.move_to_end(key)
        while len(self._finished) > self._limit:
            self._finished.popitem(last=False)

    def keeps(self, event: Event) -> bool:
        """Report whether an event may still wake its agent.

        Args:
            event: The event.

        Returns:
            True for an event about no finished pull request, and for the merge or close
            of a finished pull request the App opened.
        """
        pull = pull_of(event)
        if pull is None or pull not in self._finished:
            return True
        return event.reason in FINISHED_REASONS and self._finished[pull]

    def live(self, events: Iterable[Event]) -> list[Event]:
        """Keep the events that may still wake their agents.

        Args:
            events: The events.

        Returns:
            Those `keeps` allows, in order.
        """
        return [event for event in events if self.keeps(event)]


class FinishedPullQueue:
    """A `LockQueue` that drops events about finished pull requests from each claimed wake.

    A claimed wake left with no events is completed and the next one is tried, so it
    never starts a turn.
    """

    def __init__(self, inner: LockQueue, finished: FinishedPulls) -> None:
        """Wrap a queue.

        Args:
            inner: The queue that holds the wakes.
            finished: The pull requests already merged or closed.
        """
        self._inner = inner
        self._finished = finished

    async def enqueue(self, wake: Wake, *, not_before: datetime | None = None) -> None:
        """Add a wake to the inner queue.

        Args:
            wake: The wake to add.
            not_before: The earliest time the wake may be claimed, or None for now.
        """
        await self._inner.enqueue(wake, not_before=not_before)

    async def claim(self, holder: str, ttl: timedelta) -> Lease | None:
        """Lease the next claimable wake that still holds a live event.

        Args:
            holder: Who is claiming.
            ttl: How long the lease lasts unless it is renewed.

        Returns:
            The lease, its wake holding only live events, or None if nothing is claimable.
        """
        while (lease := await self._inner.claim(holder, ttl)) is not None:
            events = tuple(self._finished.live(lease.wake.events))
            if len(events) == len(lease.wake.events):
                return lease
            if events:
                return replace(lease, wake=Wake(agent_id=lease.wake.agent_id, events=events))
            await self._inner.complete(lease)
        return None

    async def renew(self, lease: Lease, ttl: timedelta) -> Lease:
        """Extend a live lease.

        Args:
            lease: The lease to extend.
            ttl: How long the lease lasts from now.

        Returns:
            The extended lease.
        """
        return await self._inner.renew(lease, ttl)

    async def complete(self, lease: Lease) -> None:
        """End a lease whose wake was handled.

        Args:
            lease: The lease to end.
        """
        await self._inner.complete(lease)

    async def release(self, lease: Lease, *, retry_at: datetime | None = None) -> None:
        """End a lease without handling its wake.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the wake may be claimed again, or None for now.
        """
        await self._inner.release(lease, retry_at=retry_at)

    async def defer(self, lease: Lease, *, retry_at: datetime) -> None:
        """End a failed lease, backing off only its events.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the lease's events may be claimed again.
        """
        await self._inner.defer(lease, retry_at=retry_at)
