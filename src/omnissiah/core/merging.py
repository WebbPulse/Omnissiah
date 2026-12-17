"""How an SME's pull requests merge: conventions, dependencies, waits and rule checks.

A merge has a hard floor and a judgment above it. The floor is the forge's: a pull request
the forge reports as blocked, behind, conflicting or not yet computed never merges, and
`await_mergeability` waits out GitHub's lazy computation before the floor is read. Above
the floor the SME decides, from what `merge_dependencies` finds in a pull request's text
and from the state of its stack, whether to merge now, defer until a blocker merges, or
decline.

A deferral is a `MergeWait` kept in a `MergeLedger`. When a pull request merges or closes,
every wait on it is read with `waiting_on`, delivered as a `pr_mergeable` event from
`released_event`, and only then dropped with `forget`, so a crash in between wakes the SME
twice rather than never. The ledger also holds a `MergeHalt` for each repository where
merging stopped, because a merge bypassed a ruleset or its `RuleSuite` could not be read,
and serializes merges in a repository with `lock`.

`MergeConventions` hold a repository's merge method, release branches and branch cleanup.
A release pull request always merges with a merge commit, since squashing it would leave
the branches it joins on diverging histories. Otherwise the defaults assume nothing about
any organization: a plain merge commit and no branch deletion. A deployment sets its own
in the manifest.

`MergeConventions` also hold a repository's house rules for pull request text: a title
that starts with the issue key, a colon and a capitalised sentence, and exact lines every
body must carry. `house_rule_problems` reads a title and body against them, so a pull
request is opened, and edited, only once its text follows them. `TITLE_PATTERN` is the
CI Standards check's own title pattern, and `normalised_title` capitalises a keyed title
whose first word is all that breaks it. By default there are none.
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
    from contextlib import AbstractAsyncContextManager
    from datetime import datetime

    from omnissiah.core.models import AgentId, IssueKey, PullRequest, PullRequestDraft

MERGE_WAIT_SOURCE: Final = "omnissiah:merge-wait"
MERGEABILITY_TIMEOUT_SECONDS: Final = 60.0
FIRST_DELAY_SECONDS: Final = 0.5
MAX_DELAY_SECONDS: Final = 8.0
RULE_SUITE_DELAYS_SECONDS: Final = (2.0, 4.0, 8.0, 16.0)
DEFAULT_RELEASE_HEADS: Final = frozenset({"staging"})
TITLE_LIMIT: Final = 100
TITLE_PATTERN: Final = r"[A-Z][A-Z0-9]+-\d+: [A-Z]"
_TITLE = re.compile(TITLE_PATTERN)
_RELEASE_TITLE = re.compile(r"Release \d{4}-\d{2}-\d{2}: \S")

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
            branch merging into the production branch. A release always merges with a
            merge commit, which keeps the branches it joins on a shared history, and its
            head branch is never deleted.
        delete_branch: Whether a merged pull request's head branch is deleted. Open
            pull requests stacked on it are retargeted onto its base first, so deleting
            it never closes them.
        title_issue_key: Whether a pull request title must be `KEY-N: Capitalised
            sentence`, naming the issue it works, in at most `TITLE_LIMIT` characters.
            A release may instead be titled `Release YYYY-MM-DD: ...`.
        body_lines: Lines every pull request body must carry exactly, each on its own.
    """

    method: MergeMethod = MergeMethod.MERGE
    release_heads: frozenset[str] = DEFAULT_RELEASE_HEADS
    delete_branch: bool = False
    title_issue_key: bool = False
    body_lines: tuple[str, ...] = ()

    def house_rule_problems(self, draft: PullRequestDraft, issue: IssueKey) -> tuple[str, ...]:
        """Find where a pull request's title and body break the repository's house rules.

        Args:
            draft: The pull request's title, body and head branch.
            issue: The issue it works.

        Returns:
            One sentence per broken rule, in rule order, or nothing when it follows them.
        """
        problems: list[str] = []
        title = draft.title
        if self.title_issue_key:
            keyed = title.startswith(f"{issue}: ") and bool(_TITLE.match(title))
            release = draft.head_ref in self.release_heads and bool(_RELEASE_TITLE.match(title))
            if not (keyed or release):
                problems.append(
                    f"the title {title!r} must be `{issue}: Capitalised sentence`, starting "
                    "with the issue key, a colon, a space and a capital letter"
                )
            if len(title) > TITLE_LIMIT:
                problems.append(f"the title is {len(title)} characters; the limit is {TITLE_LIMIT}")
        lines = {line.strip() for line in draft.body.splitlines()}
        problems.extend(
            f"the body must carry the exact line {line!r}"
            for line in self.body_lines
            if line.strip() not in lines
        )
        return tuple(problems)

    def normalised_title(self, title: str, issue: IssueKey) -> str:
        """Capitalise a keyed title's first word when that is all that keeps it off the rule.

        Args:
            title: The pull request title.
            issue: The issue it works.

        Returns:
            The title with only its first character after `KEY-N: ` upper-cased, when
            `title_issue_key` is set and that character is a lowercase ASCII letter;
            otherwise the title unchanged.
        """
        prefix = f"{issue}: "
        first = title[len(prefix) : len(prefix) + 1]
        if not (self.title_issue_key and title.startswith(prefix)):
            return title
        if not (first.isascii() and first.islower()):
            return title
        return f"{prefix}{first.upper()}{title[len(prefix) + 1 :]}"

    def method_for(self, pull_request: PullRequest) -> MergeMethod:
        """Choose how to merge a pull request.

        Args:
            pull_request: The pull request.

        Returns:
            A merge commit for a release pull request, otherwise `method`.
        """
        if pull_request.head_ref in self.release_heads:
            return MergeMethod.MERGE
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
    UNKNOWN = "unknown"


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


class HaltKind(StrEnum):
    """Why merging in a repository stopped."""

    BYPASS = "bypass"
    UNVERIFIED = "unverified"


@dataclass(frozen=True, slots=True)
class MergeHalt:
    """A stop on merging in a repository.

    Attributes:
        kind: `bypass` when a merge bypassed the forge's rules, which only a person clears,
            or `unverified` when a merge's rule suite could not be read, which clears once
            it is read and passed.
        reason: Why merging stopped, in words for the issue and the SME.
        base_ref: The branch the merge landed on, whose rule suites tell.
        pull_request: The merged pull request.
        issue: The issue the merge was for, whose team a bypass found later is filed in.
        merge_sha: The commit the merge made, or None when the forge did not say.
    """

    kind: HaltKind
    reason: str
    base_ref: str
    pull_request: int
    issue: IssueKey
    merge_sha: str | None = None


class MergeLedger(Protocol):
    """Durable merge state: deferred pull requests and repositories where merging stopped."""

    async def defer(self, wait: MergeWait) -> None:
        """Record a deferral, replacing any earlier one for the same pull request and SME.

        Args:
            wait: The deferral.
        """
        ...

    async def waiting_on(self, repo: str, merged: int) -> Sequence[MergeWait]:
        """Read every wait on a pull request, without dropping any.

        Args:
            repo: The repository as `owner/name`.
            merged: The pull request that merged or closed.

        Returns:
            The waits, oldest first.
        """
        ...

    async def forget(self, waits: Sequence[MergeWait]) -> None:
        """Drop waits whose wakes were delivered. A wait deferred again since is kept.

        Args:
            waits: The waits, as `waiting_on` returned them.
        """
        ...

    async def halt(self, repo: str, halt: MergeHalt) -> None:
        """Stop every SME merging in a repository, replacing any earlier stop.

        Args:
            repo: The repository as `owner/name`.
            halt: Why and after which merge.
        """
        ...

    async def halted(self, repo: str) -> MergeHalt | None:
        """Tell whether merging in a repository has stopped.

        Args:
            repo: The repository as `owner/name`.

        Returns:
            The stop, or None when merging may go on.
        """
        ...

    async def clear(self, repo: str) -> bool:
        """Let SMEs merge in a repository again.

        Args:
            repo: The repository as `owner/name`.

        Returns:
            Whether merging there had stopped.
        """
        ...

    def lock(self, repo: str) -> AbstractAsyncContextManager[None]:
        """Hold a repository's merge lock, so only one merge there runs at a time.

        Args:
            repo: The repository as `owner/name`, matched case-insensitively.
        """
        ...


def released_event(wait: MergeWait, merged: int, at: datetime, *, closed: bool = False) -> Event:
    """Build the event that wakes an SME whose deferred pull request's blocker finished.

    Args:
        wait: The released wait.
        merged: The pull request that merged or closed.
        at: When the blocker finished, or was seen to.
        closed: Whether the blocker closed without merging.

    Returns:
        A `pr_mergeable` event for the waiting SME about the deferred pull request.
    """
    reason = WakeReason.PR_MERGEABLE
    finished = "closed without merging" if closed else "merged"
    return Event(
        event_id=event_key(reason, MERGE_WAIT_SOURCE, wait.repo, wait.number, merged),
        agent_id=wait.agent_id,
        reason=reason,
        occurred_at=at,
        subject=(
            f"{wait.repo}#{merged} {finished}; {wait.repo}#{wait.number} was deferred until "
            f"it merged ({wait.reason})"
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
