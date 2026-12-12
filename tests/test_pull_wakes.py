"""Tests for narrowing pull request owners and dropping events about finished pull requests."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from omnissiah.core.manifest import (
    Autonomy,
    Manifest,
    Model,
    RepoRule,
    Scope,
    TrackerScope,
    TrackerScopeKind,
)
from omnissiah.core.models import AgentId, Event, Wake, WakeReason
from omnissiah.core.pull_wakes import (
    FinishedPullQueue,
    FinishedPulls,
    branch_agent,
    narrow_owners,
    opener_finder,
    owner_narrower,
    pull_of,
    pull_opener,
)
from omnissiah.core.registry import sme_id
from omnissiah.local.app import finished_sink
from tests.fakes import InMemoryLockQueue, ManualClock

pytestmark = [pytest.mark.anyio, pytest.mark.component]

NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
TTL = timedelta(minutes=5)
REPO = "WebbPulse/Omnissiah"
SOURCE = f"github:{REPO}"
TEAM = TrackerScope(TrackerScopeKind.TEAM, "OMNI")
PROJECT = TrackerScope(TrackerScopeKind.PROJECT, "p1")
OTHER = TrackerScope(TrackerScopeKind.PROJECT, "WEB")
HUB = sme_id(TEAM)
PROJECT_SME = sme_id(PROJECT)
OTHER_SME = sme_id(OTHER)


def _scope(scope_id: str, tracker: TrackerScope, derived_from: str | None = None) -> Scope:
    """Build a scope owning all of the repository."""
    return Scope(
        id=scope_id,
        tracker=tracker,
        repos=(RepoRule(REPO.lower(), ("**",)),),
        checks=(),
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        derived_from=derived_from,
    )


MANIFEST = Manifest(
    version=1,
    scopes=(
        _scope("omni", TEAM),
        _scope("omni--p1", PROJECT, derived_from="omni"),
        _scope("web", OTHER),
    ),
)


def _event(
    reason: WakeReason = WakeReason.CI_FAILED,
    *,
    number: int | None = 7,
    source: str = SOURCE,
    agent_id: AgentId = PROJECT_SME,
) -> Event:
    """Build an event about a pull request."""
    return Event(
        event_id=f"{source}:{number}:{reason}",
        agent_id=agent_id,
        reason=reason,
        occurred_at=NOW,
        pull_request=number,
        source=source,
    )


def test_the_hub_is_dropped_when_its_project_sme_owns_the_pull_request() -> None:
    """A team hub is not woken alongside a project SME derived from its scope."""
    assert narrow_owners(MANIFEST, frozenset({HUB, PROJECT_SME})) == {PROJECT_SME}
    assert owner_narrower(MANIFEST)(frozenset({HUB, PROJECT_SME, OTHER_SME})) == {
        PROJECT_SME,
        OTHER_SME,
    }


def test_the_hub_is_kept_when_no_project_sme_of_its_own_owns_the_pull_request() -> None:
    """A team hub alone, or beside an unrelated SME, still owns the pull request."""
    assert narrow_owners(MANIFEST, frozenset({HUB})) == {HUB}
    assert narrow_owners(MANIFEST, frozenset({HUB, OTHER_SME})) == {HUB, OTHER_SME}
    assert narrow_owners(MANIFEST, frozenset()) == frozenset()


def test_a_worktree_branch_names_its_agent() -> None:
    """Only a branch named `<prefix><agent id>/<name>` names an agent."""
    assert branch_agent("omnissiah/project-p1/fix-login") == PROJECT_SME
    assert branch_agent("omnissiah/project-p1/fix/login") == PROJECT_SME
    assert branch_agent("team/project-p1/fix", prefix="team/") == PROJECT_SME
    assert branch_agent("omnissiah/project-p1") is None
    assert branch_agent("omnissiah//fix") is None
    assert branch_agent("omnissiah/project-p1/") is None
    assert branch_agent("tw/project-p1/fix") is None


def test_the_opener_is_an_sme_of_the_manifest() -> None:
    """A branch naming an SME the manifest knows names the opener; any other names none."""
    assert pull_opener(MANIFEST, "omnissiah/project-p1/fix") == PROJECT_SME
    assert opener_finder(MANIFEST)("omnissiah/team-OMNI/fix") == HUB
    assert pull_opener(MANIFEST, "omnissiah/project-gone/fix") is None
    assert pull_opener(MANIFEST, "omni-397-review-wakes") is None


def test_the_opener_narrows_the_hub_away() -> None:
    """Adding the opener to a pull request's owners drops the hub of its team."""
    opener = pull_opener(MANIFEST, "omnissiah/project-p1/fix")
    assert opener is not None
    assert narrow_owners(MANIFEST, frozenset({HUB, opener})) == {PROJECT_SME}


def test_pull_of_names_only_github_pull_requests() -> None:
    """Only a GitHub event about a pull request names one, with the repository casefolded."""
    assert pull_of(_event()) == (REPO.casefold(), 7)
    assert pull_of(_event(number=None)) is None
    assert pull_of(_event(source="standupless:OMNI")) is None


def test_events_about_unfinished_pull_requests_are_kept() -> None:
    """Nothing is dropped before a pull request finishes."""
    finished = FinishedPulls()
    finished.note(REPO, 8, own=True)
    assert finished.keeps(_event())
    assert finished.keeps(_event(number=None))


def test_only_the_merge_or_close_of_an_own_pull_request_survives_it_finishing() -> None:
    """Once the App's pull request finishes, only its merge or close still wakes."""
    finished = FinishedPulls()
    finished.note(REPO.upper(), 7, own=True)
    merged = _event(WakeReason.PR_MERGED)
    closed = _event(WakeReason.PR_CLOSED)
    review = _event(WakeReason.PR_REVIEW)
    assert finished.live([review, merged, closed]) == [merged, closed]


def test_nothing_about_a_finished_pull_request_someone_else_opened_survives() -> None:
    """A finished pull request the App did not open wakes no one, its merge included."""
    finished = FinishedPulls()
    finished.note(REPO, 7, own=False)
    events = [_event(WakeReason.PR_MERGED), _event(WakeReason.PR_CLOSED), _event()]
    assert finished.live(events) == []


def test_events_from_other_sources_are_never_dropped() -> None:
    """An event that is not from GitHub is kept even if its number matches."""
    finished = FinishedPulls()
    finished.note(REPO, 7, own=False)
    event = _event(source="merge-wait")
    assert finished.keeps(event)


def test_the_oldest_finished_pull_requests_are_forgotten_past_the_limit() -> None:
    """Only the most recent finished pull requests are remembered."""
    finished = FinishedPulls(limit=2)
    for number in (1, 2, 3):
        finished.note(REPO, number, own=False)
    assert finished.keeps(_event(number=1))
    assert not finished.keeps(_event(number=2))
    assert not finished.keeps(_event(number=3))


async def test_a_claimed_wake_keeps_only_its_live_events() -> None:
    """A claim drops the events about finished pull requests and keeps the rest."""
    inner = InMemoryLockQueue(ManualClock(NOW))
    finished = FinishedPulls()
    queue = FinishedPullQueue(inner, finished)
    stale = _event(WakeReason.PR_REVIEW)
    live = _event(number=9)
    await queue.enqueue(Wake(PROJECT_SME, (stale, live)))
    finished.note(REPO, 7, own=True)
    lease = await queue.claim("worker", TTL)
    assert lease is not None
    assert lease.wake.events == (live,)
    await queue.complete(lease)
    assert inner.leases == {}


async def test_a_claimed_wake_with_every_event_live_is_returned_as_is() -> None:
    """A wake with nothing to drop comes back unchanged."""
    inner = InMemoryLockQueue(ManualClock(NOW))
    queue = FinishedPullQueue(inner, FinishedPulls())
    wake = Wake(PROJECT_SME, (_event(),))
    await queue.enqueue(wake)
    lease = await queue.claim("worker", TTL)
    assert lease is not None
    assert lease.wake == wake


async def test_a_wake_left_with_no_live_events_is_completed_and_skipped() -> None:
    """A wake whose events all went stale never reaches the claimer."""
    inner = InMemoryLockQueue(ManualClock(NOW))
    finished = FinishedPulls()
    queue = FinishedPullQueue(inner, finished)
    stale = replace(_event(agent_id=HUB), occurred_at=NOW - timedelta(minutes=1))
    await queue.enqueue(Wake(HUB, (stale,)))
    live = _event(number=9, agent_id=OTHER_SME)
    await queue.enqueue(Wake(OTHER_SME, (live,)))
    finished.note(REPO, 7, own=False)
    lease = await queue.claim("worker", TTL)
    assert lease is not None
    assert (lease.agent_id, lease.wake.events) == (OTHER_SME, (live,))
    assert HUB not in inner.pending
    assert HUB not in inner.leases
    assert await queue.claim("worker", TTL) is None


async def test_renew_and_release_pass_through() -> None:
    """Renewing and releasing a lease reach the inner queue."""
    clock = ManualClock(NOW)
    inner = InMemoryLockQueue(clock)
    queue = FinishedPullQueue(inner, FinishedPulls())
    await queue.enqueue(Wake(PROJECT_SME, (_event(),)))
    lease = await queue.claim("worker", TTL)
    assert lease is not None
    renewed = await queue.renew(lease, TTL * 2)
    assert renewed.expires_at == NOW + TTL * 2
    await queue.release(renewed)
    assert PROJECT_SME in inner.pending


async def test_defer_passes_through() -> None:
    """Deferring a failed lease backs its events off on the inner queue."""
    clock = ManualClock(NOW)
    inner = InMemoryLockQueue(clock)
    queue = FinishedPullQueue(inner, FinishedPulls())
    await queue.enqueue(Wake(PROJECT_SME, (_event(),)))
    lease = await queue.claim("worker", TTL)
    assert lease is not None
    await queue.defer(lease, retry_at=NOW + TTL)
    assert inner.deferred[PROJECT_SME].not_before == NOW + TTL


async def test_the_finished_sink_forwards_only_live_events() -> None:
    """Incoming events about finished pull requests never reach the queue."""
    batches: list[list[Event]] = []

    async def collect(events: Sequence[Event]) -> None:
        """Record a batch."""
        batches.append(list(events))

    finished = FinishedPulls()
    finished.note(REPO, 7, own=False)
    deliver = finished_sink(finished, collect)
    live = _event(number=9)
    await deliver([_event(), live])
    await deliver([_event(WakeReason.PR_MERGED)])
    assert batches == [[live]]
