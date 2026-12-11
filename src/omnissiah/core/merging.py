"""How an SME's pull requests merge: conventions, dependencies, waits and rule checks.

A merge has a hard floor and a judgment above it. The floor is the forge's: a pull request
the forge reports as blocked, behind, conflicting or not yet computed never merges, and
`await_mergeability` waits out GitHub's lazy computation before the floor is read. Above
the floor the SME decides, from what `merge_dependencies` finds in a pull request's text
and from the state of its stack, whether to merge now, defer until a blocker merges, or
decline.

A deferral is a `MergeWait` kept in a `MergeLedger`. When a pull request merges, every
wait on it is released as a `pr_mergeable` event from `released_event`, so the waiting SME
looks again. The ledger also holds the repositories where merging stopped because a
merge bypassed a ruleset, as `RuleSuite` results revealed.

`MergeConventions` hold a repository's merge method, release branches and branch cleanup.
Their defaults assume nothing about any organization: a plain merge commit and no branch
deletion. A deployment sets its own in the manifest.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

import anyio

from omnissiah.core.events import event_key
from omnissiah.core.models import Event, MergeMethod, MergeState, WakeReason

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from datetime import datetime

    from omnissiah.core.models import AgentId, IssueKey, PullRequest

MERGE_WAIT_SOURCE: Final = "omnissiah:merge-wait"
MERGEABILITY_TIMEOUT_SECONDS: Final = 60.0
FIRST_DELAY_SECONDS: Final = 0.5
MAX_DELAY_SECONDS: Final = 8.0

_DEPENDENCY = re.compile(
    r"\b(?:merge\s+after|builds\s+on|depends\s+on|blocked\s+by|requires)\s+"
    r"((?:[\w.-]+/[\w.-]+)?#\d+(?:\s*(?:,|and|&)\s*(?:[\w.-]+/[\w.-]+)?#\d+)*)",
    re.IGNORECASE,
)
_REFERENCE = re.compile(r"(?:([\w.-]+/[\w.-]+))?#(\d+)")


@dataclass(frozen=True, slots=True)
class MergeConventions:
    """How one repository merges its pull requests.

    Attributes:
        method: How a pull request that is not a release merges.
        release_heads: The branches a release pull request comes from, such as a staging
            branch merging into the production branch.
        release_method: How a release pull request merges. A merge commit keeps the
            branches it joins on a shared history.
        delete_branch: Whether a merged pull request's head branch is deleted. Open
            pull requests stacked on it are retargeted onto its base first, so deleting
            it never closes them.
    """

    method: MergeMethod = MergeMethod.MERGE
    release_heads: frozenset[str] = frozenset()
    release_method: MergeMethod = MergeMethod.MERGE
    delete_branch: bool = False

    def method_for(self, pull_request: PullRequest) -> MergeMethod:
        """Choose how to merge a pull request.

        Args:
            pull_request: The pull request.

        Returns:
            `release_method` for a release pull request, otherwise `method`.
        """
        if pull_request.head_ref in self.release_heads:
            return self.release_method
        return self.method


@dataclass(frozen=True, slots=True)
class Dependency:
    """A pull request another one says must merge first.

    Attributes:
        number: The pull request number.
        repo: The repository as `owner/name`, or None for the same repository.
    """

    number: int
    repo: str | None = None


def merge_dependencies(*texts: str) -> tuple[Dependency, ...]:
    """Find the pull requests a text says must merge first.

    Recognizes "merge after #N", "builds on #N", "depends on #N", "blocked by #N" and
    "requires #N", case-insensitively, each with a list such as "#3, #4 and #5" and with
    `owner/name#N` for another repository.

    Args:
        *texts: The texts to read, such as a pull request's and its issue's descriptions.

    Returns:
        Each dependency once, in the order first named.
    """
    found: dict[Dependency, None] = {}
    for body in texts:
        for match in _DEPENDENCY.finditer(body):
            for repo, number in _REFERENCE.findall(match.group(1)):
                found[Dependency(int(number), repo or None)] = None
    return tuple(found)


class RuleSuiteResult(StrEnum):
    """How a forge's rulesets judged a push."""

    PASS = "pass"  # noqa: S105  # nosec B105
    FAIL = "fail"
    BYPASS = "bypass"


@dataclass(frozen=True, slots=True)
class RuleSuite:
    """One evaluation of a repository's rulesets against a push.

    Attributes:
        ref: The ref pushed, such as `refs/heads/main`.
        after_sha: The commit the push moved the ref to.
        result: How the rulesets judged the push.
        actor_name: Who pushed, if the forge says.
    """

    ref: str
    after_sha: str
    result: RuleSuiteResult
    actor_name: str | None = None


@dataclass(frozen=True, slots=True)
class MergeWait:
    """A pull request an SME deferred until others merge.

    Attributes:
        agent_id: The SME that deferred it.
        repo: The repository as `owner/name`.
        number: The deferred pull request.
        waiting_for: The pull requests in the same repository it waits on.
        reason: Why it was deferred, in the SME's words.
        deferred_at: When it was deferred.
        issue: The issue the pull request works on, if any.
    """

    agent_id: AgentId
    repo: str
    number: int
    waiting_for: tuple[int, ...]
    reason: str
    deferred_at: datetime
    issue: IssueKey | None = None


class MergeLedger(Protocol):
    """Durable merge state: deferred pull requests and repositories where merging stopped."""

    async def defer(self, wait: MergeWait) -> None:
        """Record a deferral, replacing any earlier one for the same pull request and SME.

        Args:
            wait: The deferral.
        """
        ...

    async def release(self, repo: str, merged: int) -> Sequence[MergeWait]:
        """Remove and return every wait on a pull request that merged or closed.

        Args:
            repo: The repository as `owner/name`.
            merged: The pull request that merged or closed.

        Returns:
            The released waits, oldest first.
        """
        ...

    async def halt(self, repo: str, reason: str) -> None:
        """Stop every SME merging in a repository until a person clears it.

        Args:
            repo: The repository as `owner/name`.
            reason: Why merging stopped.
        """
        ...

    async def halted(self, repo: str) -> str | None:
        """Tell whether merging in a repository has stopped.

        Args:
            repo: The repository as `owner/name`.

        Returns:
            Why it stopped, or None when merging may go on.
        """
        ...


def released_event(wait: MergeWait, merged: int, at: datetime) -> Event:
    """Build the event that wakes an SME whose deferred pull request's blocker merged.

    Args:
        wait: The released wait.
        merged: The pull request that merged.
        at: When the blocker merged, or was seen to.

    Returns:
        A `pr_mergeable` event for the waiting SME about the deferred pull request.
    """
    reason = WakeReason.PR_MERGEABLE
    return Event(
        event_id=event_key(reason, MERGE_WAIT_SOURCE, wait.repo, wait.number, merged),
        agent_id=wait.agent_id,
        reason=reason,
        occurred_at=at,
        subject=(
            f"{wait.repo}#{merged} merged; {wait.repo}#{wait.number} was deferred until it "
            f"did ({wait.reason})"
        ),
        issue=wait.issue,
        pull_request=wait.number,
        source=MERGE_WAIT_SOURCE,
    )


class PullRequestReader(Protocol):
    """Reads one pull request, as every `Forge` does."""

    async def get_pull_request(self, number: int) -> PullRequest:
        """Fetch a single pull request.

        Args:
            number: The pull request number.
        """
        ...


async def await_mergeability(
    forge: PullRequestReader,
    number: int,
    *,
    within: float = MERGEABILITY_TIMEOUT_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> PullRequest:
    """Poll a pull request until the forge reports a computed mergeability.

    GitHub computes `mergeable_state` lazily: a pull request whose head or base just moved
    reads back as `unknown` until a background job settles it. The delay between reads
    starts at `FIRST_DELAY_SECONDS` and doubles up to `MAX_DELAY_SECONDS`, never sleeping
    past the deadline.

    Args:
        forge: The forge to read the pull request from.
        number: The pull request number.
        within: How long to wait, in seconds, before giving up.
        sleep: Sleeps for a number of seconds.
        clock: Returns a monotonic time in seconds.

    Returns:
        The pull request as first read with a merge state other than unknown.

    Raises:
        TimeoutError: If the forge still reports the merge state as unknown at the deadline.
    """
    deadline = clock() + within
    delay = FIRST_DELAY_SECONDS
    pull_request = await forge.get_pull_request(number)
    while pull_request.merge_state is MergeState.UNKNOWN:
        remaining = deadline - clock()
        if remaining <= 0:
            msg = (
                f"the forge still reports pull request {number} mergeability as unknown "
                f"after {within:g}s"
            )
            raise TimeoutError(msg)
        await sleep(min(delay, remaining))
        delay = min(delay * 2, MAX_DELAY_SECONDS)
        pull_request = await forge.get_pull_request(number)
    return pull_request
