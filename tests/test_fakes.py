"""Tests that the fakes satisfy the core Protocols and model their contracts."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from omnissiah.core import (
    ActivityKind,
    Actor,
    ActorKind,
    AgentActivity,
    AgentId,
    AuditSink,
    AuthMode,
    AutonomyOverrides,
    Budget,
    BudgetRefusal,
    CredentialProvider,
    Document,
    Event,
    EventSource,
    FencedSessionStore,
    Forge,
    Issue,
    IssueKey,
    LeaseLostError,
    LockQueue,
    MergeMethod,
    Notifier,
    PlanStep,
    PlanStepStatus,
    PullRequestDraft,
    PullRequestState,
    RateLimit,
    RateLimitStatus,
    Reservation,
    Runtime,
    RuntimeConfig,
    Secret,
    SessionLink,
    SessionStore,
    Status,
    StatusCategory,
    Tracker,
    TrackerCapability,
    TurnOutcome,
    TurnResult,
    Wake,
    WakeReason,
)
from omnissiah.core.registry import TrackerInitiative, TrackerProject
from tests.fakes import (
    InMemoryAuditSink,
    InMemoryAutonomyOverrides,
    InMemoryBudget,
    InMemoryEventSource,
    InMemoryForge,
    InMemoryKeychain,
    InMemoryKillSwitch,
    InMemoryLockQueue,
    InMemoryRegistryStore,
    InMemorySessionStore,
    InMemoryTracker,
    ManualClock,
    RecordingNotifier,
    ScriptedRuntime,
    ScriptedVerifier,
    StaticCredentialProvider,
)

if TYPE_CHECKING:
    from omnissiah.core.interfaces import KillSwitch, RegistryStore, Verifier
    from omnissiah.local.config import Keychain

pytestmark = pytest.mark.anyio

BOT = Actor("app-1", "omnissiah", ActorKind.APP)
TTL = timedelta(minutes=5)
CONFIG = RuntimeConfig(model="claude-opus-5-5", auth_mode=AuthMode.SUBSCRIPTION)


def _wake(clock: ManualClock, agent: str, event_id: str) -> Wake:
    """Build a one-event wake at the clock's current time.

    Args:
        clock: The clock to stamp the event with.
        agent: The agent to wake.
        event_id: The event's ID.

    Returns:
        The wake.
    """
    event = Event(event_id, AgentId(agent), WakeReason.COMMENT, clock())
    return Wake(AgentId(agent), (event,))


def test_fakes_satisfy_protocols() -> None:
    """Pyright checks each fake against its Protocol through this annotation."""
    clock = ManualClock()
    credentials = StaticCredentialProvider(AuthMode.SUBSCRIPTION, Secret("token"))
    core: tuple[
        EventSource, Tracker, Forge, SessionStore, LockQueue, CredentialProvider, Runtime, Budget
    ] = (
        InMemoryEventSource(),
        InMemoryTracker(BOT),
        InMemoryForge(BOT),
        InMemorySessionStore(clock),
        InMemoryLockQueue(clock),
        credentials,
        ScriptedRuntime(CONFIG, credentials),
        InMemoryBudget(100),
    )
    control: tuple[AutonomyOverrides, RegistryStore, KillSwitch, AuditSink, Verifier] = (
        InMemoryAutonomyOverrides(),
        InMemoryRegistryStore(),
        InMemoryKillSwitch(),
        InMemoryAuditSink(),
        ScriptedVerifier(),
    )
    keychain: Keychain = InMemoryKeychain()
    notifier: Notifier = RecordingNotifier()
    fenced: FencedSessionStore = InMemorySessionStore(clock)
    assert isinstance(fenced, InMemorySessionStore)
    assert len(core) + len(control) == 13
    assert keychain.get_password("omnissiah", "missing") is None
    assert isinstance(notifier, RecordingNotifier)


async def test_event_source_pages_with_a_cursor() -> None:
    """Polling pages through events and resumes from the returned cursor."""
    clock = ManualClock()
    source = InMemoryEventSource(page_size=2)
    events = [_wake(clock, "a", str(n)).events[0] for n in range(3)]
    source.publish(*events)
    first = await source.poll(None)
    assert first.events == tuple(events[:2])
    assert first.has_more
    second = await source.poll(first.cursor)
    assert second.events == (events[2],)
    assert not second.has_more
    assert (await source.poll(second.cursor)).events == ()


async def test_lock_queue_holds_one_lease_per_agent_and_merges_wakes() -> None:
    """An agent is never leased twice, and wakes that arrive meanwhile merge."""
    clock = ManualClock()
    queue = InMemoryLockQueue(clock)
    await queue.enqueue(_wake(clock, "a", "1"))
    lease = await queue.claim("w1", TTL)
    assert lease is not None
    await queue.enqueue(_wake(clock, "a", "2"))
    await queue.enqueue(_wake(clock, "a", "3"))
    assert await queue.claim("w2", TTL) is None
    await queue.complete(lease)
    nxt = await queue.claim("w2", TTL)
    assert nxt is not None
    assert [e.event_id for e in nxt.wake.events] == ["2", "3"]


async def test_lock_queue_expiry_returns_the_wake_and_fences_the_old_holder() -> None:
    """An expired lease's wake is claimable again, and the old holder loses it."""
    clock = ManualClock()
    queue = InMemoryLockQueue(clock)
    await queue.enqueue(_wake(clock, "a", "1"))
    stale = await queue.claim("w1", TTL)
    assert stale is not None
    clock.advance(TTL)
    fresh = await queue.claim("w2", TTL)
    assert fresh is not None
    assert fresh.wake == stale.wake
    with pytest.raises(LeaseLostError):
        await queue.renew(stale, TTL)
    with pytest.raises(LeaseLostError):
        await queue.complete(stale)
    renewed = await queue.renew(fresh, TTL)
    assert renewed.expires_at == clock() + TTL


async def test_lock_queue_parks_a_released_wake_until_retry_at() -> None:
    """Releasing on a rate limit keeps the wake off the queue until the reset."""
    clock = ManualClock()
    queue = InMemoryLockQueue(clock)
    await queue.enqueue(_wake(clock, "a", "1"))
    lease = await queue.claim("w1", TTL)
    assert lease is not None
    limit = RateLimit(RateLimitStatus.REJECTED, resets_at=clock() + timedelta(hours=1))
    await queue.release(lease, retry_at=limit.park_until(clock(), timedelta(seconds=10)))
    clock.advance(timedelta(hours=1))
    assert await queue.claim("w1", TTL) is None
    clock.advance(timedelta(seconds=10))
    assert await queue.claim("w1", TTL) is not None


async def test_tracker_saved_documents_list_back_on_each_scope_kind() -> None:
    """A document created on a project, initiative or team lists back on that scope."""
    tracker = InMemoryTracker(BOT)
    tracker.add_project(TrackerProject("proj-1", "Planner"))
    tracker.add_initiative(TrackerInitiative("init-1", "Growth"))
    tracker.teams = {"OMNI"}
    for scope in ("proj-1", "init-1", "OMNI"):
        saved = await tracker.save_document(scope, "Memory", f"# {scope}")
        assert await tracker.list_documents(scope) == (saved,)
        assert (saved.title, saved.content) == ("Memory", f"# {scope}")


async def test_tracker_save_document_rewrites_a_scopes_document() -> None:
    """Saving with a document id replaces its title and content in place."""
    tracker = InMemoryTracker(BOT)
    tracker.documents["proj-1"] = [Document("d1", "Old", "old"), Document("d2", "Other", "x")]
    saved = await tracker.save_document("proj-1", "New", "new", document_id="d1")
    assert saved == Document("d1", "New", "new")
    assert await tracker.list_documents("proj-1") == (saved, Document("d2", "Other", "x"))


async def test_tracker_save_document_raises_key_error_for_unknown_scopes_and_documents() -> None:
    """An unknown scope, or a document the scope lacks, is a KeyError."""
    tracker = InMemoryTracker(BOT)
    tracker.documents["proj-1"] = [Document("d1", "Mine", "x")]
    tracker.documents["proj-2"] = [Document("d2", "Theirs", "y")]
    with pytest.raises(KeyError):
        await tracker.save_document("nowhere", "Memory", "x")
    with pytest.raises(KeyError):
        await tracker.save_document("proj-1", "Memory", "x", document_id="d2")
    assert tracker.documents["proj-2"] == [Document("d2", "Theirs", "y")]


async def test_tracker_without_sessions_posts_final_activities_as_comments() -> None:
    """Without native sessions only final activities reach the issue, as comments."""
    tracker = InMemoryTracker(BOT, capabilities=frozenset({TrackerCapability.DELEGATION}))
    key = IssueKey("OMNI-1")
    tracker.add_issue(Issue(key, "t", Status("Todo", StatusCategory.UNSTARTED)))
    session = await tracker.open_agent_session(key)
    assert await tracker.open_agent_session(key) == session
    await tracker.post_activity(session, AgentActivity(ActivityKind.THOUGHT, "hmm"))
    await tracker.post_activity(session, AgentActivity(ActivityKind.RESPONSE, "done"))
    comments = await tracker.list_comments(key)
    assert [(c.body, c.author) for c in comments] == [("done", BOT)]


async def test_tracker_records_session_updates_only_with_native_sessions() -> None:
    """Links accumulate and the plan and summary are replaced; without sessions, dropped."""
    key = IssueKey("OMNI-1")
    native = InMemoryTracker(BOT)
    plain = InMemoryTracker(BOT, capabilities=frozenset())
    link = SessionLink("https://github.com/o/r/pull/7", "PR #7")
    plan = [PlanStep("Fix it", PlanStepStatus.IN_PROGRESS)]
    for tracker in (native, plain):
        tracker.add_issue(Issue(key, "t", Status("Todo", StatusCategory.UNSTARTED)))
        session = await tracker.open_agent_session(key)
        await tracker.update_agent_session(session, external_urls=[link], plan=plan)
        await tracker.update_agent_session(session, external_urls=[link], summary="Fixing")
    session = await native.open_agent_session(key)
    assert native.session_links[session.session_id] == [link]
    assert native.session_plans[session.session_id] == tuple(plan)
    assert native.session_summaries[session.session_id] == "Fixing"
    assert not plain.session_links
    assert not plain.session_plans
    assert not plain.session_summaries


async def test_forge_merges_only_the_reviewed_head_and_never_forks() -> None:
    """A merge must match the reviewed head, and fork pull requests are refused."""
    forge = InMemoryForge(BOT, repo_id=7)
    forge.heads["feature"] = "a" * 40
    opened = await forge.open_pull_request(PullRequestDraft("t", "b", "feature", "staging"))
    assert not opened.is_fork
    with pytest.raises(ValueError, match="head moved"):
        await forge.merge(opened.number, method=MergeMethod.MERGE, expected_head_sha="b" * 40)
    await forge.merge(opened.number, method=MergeMethod.MERGE, expected_head_sha="a" * 40)
    assert (await forge.get_pull_request(opened.number)).state is PullRequestState.MERGED
    fork = replace(opened, number=99, head_repo_id=None, state=PullRequestState.OPEN)
    forge.add_pull_request(fork)
    with pytest.raises(PermissionError):
        await forge.merge(99, method=MergeMethod.MERGE, expected_head_sha=fork.head_sha)


async def test_budget_settles_each_reservation_once() -> None:
    """Settling twice does not refund twice."""
    budget = InMemoryBudget(100)
    reservation = await budget.reserve(AgentId("a"), 60)
    assert isinstance(reservation, Reservation)
    assert isinstance(await budget.reserve(AgentId("b"), 50), BudgetRefusal)
    await budget.settle(reservation, 20)
    await budget.settle(reservation, 20)
    assert await budget.remaining_micro_usd() == 80


CAPS = st.integers(min_value=0, max_value=1_000_000)
CLAIMS = st.lists(
    st.tuples(st.integers(min_value=0, max_value=400_000), st.integers(min_value=0, max_value=100)),
    max_size=12,
)
DETERMINISTIC = settings(deadline=None, derandomize=True)


async def _claim_concurrently(
    budget: InMemoryBudget, claims: list[tuple[int, int]]
) -> list[tuple[int, int, Reservation | BudgetRefusal]]:
    """Reserve every claim at once, then settle each granted one twice at once.

    Args:
        budget: The budget.
        claims: Each claim's amount and the percentage of it actually spent.

    Returns:
        Each claim's amount, spent amount and reservation, or the refusal.
    """
    reservations = await asyncio.gather(
        *(budget.reserve(AgentId(f"a{index}"), amount) for index, (amount, _) in enumerate(claims))
    )
    spent = [amount * percent // 100 for amount, percent in claims]
    granted = [
        (reservation, cost)
        for reservation, cost in zip(reservations, spent, strict=True)
        if isinstance(reservation, Reservation)
    ]
    await asyncio.gather(
        *(budget.settle(reservation, cost) for reservation, cost in granted for _ in range(2))
    )
    return [
        (amount, cost, reservation)
        for (amount, _), cost, reservation in zip(claims, spent, reservations, strict=True)
    ]


@DETERMINISTIC
@given(CAPS, CLAIMS)
def test_concurrent_reservations_are_all_or_nothing_and_never_overspend(
    cap: int, claims: list[tuple[int, int]]
) -> None:
    """Concurrent claims are granted whole, in call order, exactly when they fit under the cap."""
    budget = InMemoryBudget(cap)

    async def reserve_all() -> list[Reservation | BudgetRefusal]:
        """Reserve every claim at once.

        Returns:
            Each claim's reservation, or the refusal.
        """
        return await asyncio.gather(
            *(budget.reserve(AgentId(f"a{i}"), amount) for i, (amount, _) in enumerate(claims))
        )

    reservations = asyncio.run(reserve_all())
    held = 0
    for (amount, _), reservation in zip(claims, reservations, strict=True):
        fits = amount <= cap - held
        assert isinstance(reservation, Reservation) == fits
        if isinstance(reservation, Reservation):
            assert reservation.micro_usd == amount
            held += amount
    assert held <= cap
    assert asyncio.run(budget.remaining_micro_usd()) == cap - held


@DETERMINISTIC
@given(CAPS, CLAIMS)
def test_settling_twice_leaves_exactly_what_was_spent(
    cap: int, claims: list[tuple[int, int]]
) -> None:
    """After settling every reservation twice, the budget has spent the sum of the actual costs."""
    budget = InMemoryBudget(cap)
    outcomes = asyncio.run(_claim_concurrently(budget, claims))
    spent = sum(cost for _, cost, reservation in outcomes if isinstance(reservation, Reservation))
    assert spent <= cap
    assert asyncio.run(budget.remaining_micro_usd()) == cap - spent


async def test_runtime_resolves_auth_every_turn() -> None:
    """Each turn builds its SDK env from a freshly resolved credential."""
    credentials = StaticCredentialProvider(AuthMode.SUBSCRIPTION, Secret("one"))
    limited = TurnResult(
        AgentId("a"),
        TurnOutcome.RATE_LIMITED,
        None,
        0,
        rate_limit=RateLimit(RateLimitStatus.REJECTED),
    )
    runtime = ScriptedRuntime(CONFIG, credentials, results=[limited])
    clock = ManualClock()
    assert (
        await runtime.run_turn(_wake(clock, "a", "1"), None)
    ).outcome is TurnOutcome.RATE_LIMITED
    credentials.secret = Secret("two")
    assert (await runtime.run_turn(_wake(clock, "a", "2"), None)).outcome is TurnOutcome.COMPLETED
    tokens = [env.materialize({})["CLAUDE_CODE_OAUTH_TOKEN"] for env in runtime.envs]
    assert tokens == ["one", "two"]
    assert (await runtime.preflight()).auth_mode is AuthMode.SUBSCRIPTION
