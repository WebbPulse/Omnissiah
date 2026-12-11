"""Repairing an SME's own pull requests: which wake asks for which repair, and how often.

A forge event on a pull request routes to one repair. A failed check asks the SME to fix
CI, a review or a comment on the pull request asks it to answer the review, and a
conflict or a base that moved ahead asks it to rebase. `render_repairs` turns the routed
repairs into the guidance the wake message carries.

Fixing CI and rebasing are capped: each wake that asks for one counts as an attempt on
that pull request in a `RepairLedger`, and once the count passes the policy's
`max_attempts` the SME's tools refuse further pushes to the pull request and the SME
escalates through the tracker instead. A passing check run clears both counts, since a
green head is a repaired one, so a long-lived pull request whose base keeps moving is not
capped for rebases that each succeeded; a merged or closed pull request clears them too.
Answering reviews is never capped, because people, not the SME, decide how many rounds a
review takes.

Retrying a failed check until it passes is never a repair: a failure the SME judges flaky
or unrelated becomes a tracker ticket.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

from omnissiah.core.models import WakeReason

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from omnissiah.core.models import AgentId, Event, Wake

FORGE_SOURCE_PREFIX: Final = "github:"
DEFAULT_MAX_ATTEMPTS: Final = 3


class RepairKind(StrEnum):
    """What a wake asks the SME to do to a pull request."""

    FIX_CI = "fix_ci"
    ANSWER_REVIEW = "answer_review"
    REBASE = "rebase"


CAPPED_KINDS: Final = frozenset({RepairKind.FIX_CI, RepairKind.REBASE})

_ROUTES: Final[Mapping[WakeReason, RepairKind]] = {
    WakeReason.CI_FAILED: RepairKind.FIX_CI,
    WakeReason.PR_REVIEW: RepairKind.ANSWER_REVIEW,
    WakeReason.COMMENT: RepairKind.ANSWER_REVIEW,
    WakeReason.MENTION: RepairKind.ANSWER_REVIEW,
    WakeReason.MERGE_CONFLICT: RepairKind.REBASE,
}

_CLEARS: Final[Mapping[WakeReason, frozenset[RepairKind]]] = {
    WakeReason.CI_PASSED: CAPPED_KINDS,
    WakeReason.PR_MERGED: frozenset(RepairKind),
    WakeReason.PR_CLOSED: frozenset(RepairKind),
}

_CAP_NOTE: Final = (
    "If push_branch or rebase_branch refuses because the repair attempt cap is reached, "
    "stop repairing: escalate on the pull request's tracker issue with comment_on_issue, "
    "saying what failed and what you tried, and say so on the pull request."
)

_GUIDANCE: Final[Mapping[RepairKind, str]] = {
    RepairKind.FIX_CI: (
        "CI failed. If you opened the pull request, fix it: list_checks shows the "
        "failing checks, and read_check_log gives a filtered, bounded excerpt of each "
        "one's annotations and log. Fix the cause in the branch's worktree "
        "(checkout_branch makes one if you have none), then push_branch with `number`, "
        "which runs the checks again. Never re-run a check or push an unchanged commit "
        "hoping it passes: when a failure is flaky or unrelated to the change, file it "
        "with file_follow_up, naming the check and the failing excerpt, and say so on "
        f"the pull request. {_CAP_NOTE}"
    ),
    RepairKind.ANSWER_REVIEW: (
        "A review or comment arrived. Read it with list_reviews and list_review_threads. "
        "For each point, change the code and push_branch with `number`, or explain why "
        "not. Answer inline points in their thread with reply_to_review_thread and, on "
        "a pull request you opened, resolve a thread with resolve_review_thread once its "
        "change is pushed. Answer general comments with comment_on_pull_request. Take "
        "what you cannot settle to the pull request's tracker issue with comment_on_issue."
    ),
    RepairKind.REBASE: (
        "The pull request conflicts with its base, or its base moved ahead. If you "
        "opened it, call rebase_branch: it rebases the branch onto the base and replaces "
        "the branch with a lease on the commit it started from. If the rebase stops on "
        "conflicts, resolve them in the worktree and call rebase_branch again with "
        f"`action` set to `continue`, or `abort` to give up. {_CAP_NOTE}"
    ),
}


@dataclass(frozen=True, slots=True)
class RepairPolicy:
    """How many capped repairs an SME may attempt on one pull request.

    Attributes:
        max_attempts: The most wakes that may ask for one capped repair kind on one pull
            request before the SME must escalate instead.
    """

    max_attempts: int = DEFAULT_MAX_ATTEMPTS

    def __post_init__(self) -> None:
        """Refuse a cap that allows no attempt at all.

        Raises:
            ValueError: If `max_attempts` is below one.
        """
        if self.max_attempts < 1:
            msg = "max_attempts must be at least 1"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class Repair:
    """One repair a wake asks for.

    Attributes:
        kind: What to do.
        repo: The repository, as `owner/name`.
        number: The pull request number.
    """

    kind: RepairKind
    repo: str
    number: int


class RepairLedger(Protocol):
    """Counts the capped repairs each SME attempted on each pull request."""

    async def record(self, agent_id: AgentId, repair: Repair) -> int:
        """Count one more attempt at a repair.

        Args:
            agent_id: The SME.
            repair: The repair.

        Returns:
            The attempts at this kind of repair on the pull request, this one included.
        """
        ...

    async def clear(
        self, agent_id: AgentId, repo: str, number: int, kinds: Iterable[RepairKind]
    ) -> None:
        """Forget the attempts at some kinds of repair on a pull request.

        Args:
            agent_id: The SME.
            repo: The repository, as `owner/name`.
            number: The pull request number.
            kinds: The repair kinds to forget.
        """
        ...

    async def attempts(self, agent_id: AgentId) -> Mapping[tuple[str, int], int]:
        """Read the attempts an SME has made on each pull request.

        Args:
            agent_id: The SME.

        Returns:
            The highest count among the repair kinds on each pull request, by repository
            (case-folded) and number.
        """
        ...


def _forge_repo(event: Event) -> str | None:
    """Name the repository a forge event on a pull request came from.

    Args:
        event: The event.

    Returns:
        The repository as `owner/name`, or None for an event that is not a forge
        event on a pull request.
    """
    if event.pull_request is None or not event.source.startswith(FORGE_SOURCE_PREFIX):
        return None
    repo = event.source.removeprefix(FORGE_SOURCE_PREFIX)
    return repo or None


def repair_for(event: Event) -> Repair | None:
    """Route one event to the repair it asks for.

    Args:
        event: The event.

    Returns:
        The repair, or None for an event that asks for none, such as a tracker event or
        a passing check.
    """
    kind = _ROUTES.get(event.reason)
    repo = _forge_repo(event)
    if kind is None or repo is None or event.pull_request is None:
        return None
    return Repair(kind=kind, repo=repo, number=event.pull_request)


def plan_repairs(wake: Wake) -> tuple[Repair, ...]:
    """Route a wake's events to the repairs they ask for, each once.

    Args:
        wake: The wake.

    Returns:
        The repairs, in the order their first event arrived.
    """
    repairs = (repair_for(event) for event in wake.events)
    return tuple(dict.fromkeys(repair for repair in repairs if repair is not None))


async def count_attempts(ledger: RepairLedger, wake: Wake) -> dict[tuple[str, int], int]:
    """Clear what a wake settles, then count the capped repairs it asks for.

    Args:
        ledger: Where attempts are counted.
        wake: The wake.

    Returns:
        The attempts so far at each capped repair the wake asks for, by repository
        (case-folded) and pull request number, taking the higher count when it asks
        for both kinds on one pull request.
    """
    for event in wake.events:
        kinds = _CLEARS.get(event.reason)
        repo = _forge_repo(event)
        if kinds is not None and repo is not None and event.pull_request is not None:
            await ledger.clear(wake.agent_id, repo, event.pull_request, kinds)
    counts: dict[tuple[str, int], int] = {}
    for repair in plan_repairs(wake):
        if repair.kind in CAPPED_KINDS:
            key = (repair.repo.casefold(), repair.number)
            counts[key] = max(counts.get(key, 0), await ledger.record(wake.agent_id, repair))
    return counts


def over_cap(
    counts: Mapping[tuple[str, int], int], policy: RepairPolicy
) -> dict[tuple[str, int], int]:
    """Pick the pull requests whose capped repairs passed the policy's cap.

    Args:
        counts: The attempts by repository (case-folded) and pull request number.
        policy: The cap.

    Returns:
        The attempts on each pull request over the cap.
    """
    return {key: count for key, count in counts.items() if count > policy.max_attempts}


@dataclass(frozen=True, slots=True)
class RepairLimits:
    """Which pull requests an SME's turn may no longer repair.

    Attributes:
        exhausted: The pull requests past the cap, by repository (case-folded) and
            number, with the attempts so far.
        escalated: The pull requests among `exhausted` that passed the cap in an
            earlier turn, which therefore already escalated.
    """

    exhausted: Mapping[tuple[str, int], int]
    escalated: frozenset[tuple[str, int]]


async def repair_limits(
    ledger: RepairLedger, agent_id: AgentId, wake: Wake | None, policy: RepairPolicy
) -> RepairLimits:
    """Count a turn's wake, then find every pull request the SME is past the cap on.

    Every pull request in the ledger counts, not only those the wake names, so a turn
    woken by the tracker cannot push to a pull request that is past the cap either.

    Args:
        ledger: Where attempts are counted.
        agent_id: The SME.
        wake: The wake the turn handles, or None when there is none to count.
        policy: The cap.

    Returns:
        The pull requests past the cap, and which of them passed it before this turn.
    """
    counted = {} if wake is None else await count_attempts(ledger, wake)
    exhausted = over_cap(await ledger.attempts(agent_id), policy)
    crossed = {key for key, count in counted.items() if count == policy.max_attempts + 1}
    return RepairLimits(exhausted=exhausted, escalated=frozenset(exhausted.keys() - crossed))


def render_repairs(repairs: Iterable[Repair]) -> str:
    """Write the guidance for a wake's repairs.

    Args:
        repairs: The repairs.

    Returns:
        One paragraph per repair, naming its pull request, or an empty string for none.
    """
    return "\n\n".join(
        f"{repair.repo}#{repair.number} ({repair.kind}): {_GUIDANCE[repair.kind]}"
        for repair in repairs
    )
