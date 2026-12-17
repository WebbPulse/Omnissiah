"""Tests for the logic carried by the domain models."""

from datetime import UTC, datetime, timedelta

import pytest

from omnissiah.core import (
    ActivityKind,
    Actor,
    AgentActivity,
    AgentId,
    CheckConclusion,
    CheckRun,
    ChecksState,
    CheckStatus,
    Issue,
    IssueDraft,
    IssueKey,
    Lease,
    PlanStep,
    PullRequest,
    RateLimit,
    RateLimitStatus,
    RelationKind,
    Scope,
    Status,
    StatusCategory,
    Wake,
    check_session_update,
    combine_checks,
)

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
TODO = Status("Todo", StatusCategory.UNSTARTED)


def _issue(key: str, project_id: str | None = None, labels: tuple[str, ...] = ()) -> Issue:
    """Build an issue for scope tests.

    Args:
        key: The issue key.
        project_id: The issue's project.
        labels: The issue's labels.

    Returns:
        The issue.
    """
    return Issue(IssueKey(key), "title", TODO, project_id=project_id, labels=labels)


def _pull_request(head_repo_id: int | None, base_repo_id: int = 7) -> PullRequest:
    """Build a pull request for fork tests.

    Args:
        head_repo_id: The head repository.
        base_repo_id: The base repository.

    Returns:
        The pull request.
    """
    return PullRequest(
        number=1,
        title="t",
        url="u",
        head_ref="feature",
        base_ref="staging",
        head_sha="a" * 40,
        head_repo_id=head_repo_id,
        base_repo_id=base_repo_id,
        author=Actor("1", "someone"),
    )


def test_issue_team_key_is_the_key_prefix() -> None:
    """An issue's team key is everything before the last hyphen."""
    assert _issue("OMNI-12").team_key == "OMNI"
    assert _issue("MY-TEAM-3").team_key == "MY-TEAM"


def test_scope_requires_a_constraint() -> None:
    """An unconstrained scope is rejected."""
    with pytest.raises(ValueError, match="at least one"):
        Scope()


def test_scope_ands_constraints_and_ors_labels() -> None:
    """A scope requires every set constraint and any one of its labels."""
    scope = Scope(team_keys=frozenset({"OMNI"}), labels=frozenset({"core", "infra"}))
    assert scope.contains(_issue("OMNI-1", labels=("infra", "bug")))
    assert not scope.contains(_issue("OMNI-1", labels=("bug",)))
    assert not scope.contains(_issue("STUP-1", labels=("core",)))
    by_project = Scope(project_ids=frozenset({"p1"}))
    assert by_project.contains(_issue("ANY-1", project_id="p1"))
    assert not by_project.contains(_issue("ANY-1"))


@pytest.mark.parametrize(
    ("head", "base", "is_fork"),
    [(7, 7, False), (8, 7, True), (None, 7, True)],
)
def test_pull_request_fork_detection(head: int | None, base: int, *, is_fork: bool) -> None:
    """A different or deleted head repository marks a pull request as a fork."""
    assert _pull_request(head, base).is_fork is is_fork


def test_combine_checks() -> None:
    """Failures win over pending runs, and passing conclusions include skipped."""
    done = CheckStatus.COMPLETED
    ok = CheckRun("lint", done, CheckConclusion.SUCCESS)
    skipped = CheckRun("evals", done, CheckConclusion.SKIPPED)
    running = CheckRun("test", CheckStatus.IN_PROGRESS)
    failed = CheckRun("types", done, CheckConclusion.TIMED_OUT)
    assert combine_checks([]) is ChecksState.NONE
    assert combine_checks([ok, skipped]) is ChecksState.SUCCESS
    assert combine_checks([ok, running]) is ChecksState.PENDING
    assert combine_checks([running, failed]) is ChecksState.FAILURE
    assert combine_checks([CheckRun("odd", done)]) is ChecksState.FAILURE


def test_lease_expires_at_its_deadline() -> None:
    """A lease is expired from its deadline onward."""
    lease = Lease(AgentId("a"), Wake(AgentId("a"), ()), "t", "w", NOW)
    assert not lease.is_expired(NOW - timedelta(seconds=1))
    assert lease.is_expired(NOW)


@pytest.mark.parametrize(
    ("kind", "final"),
    [
        (ActivityKind.THOUGHT, False),
        (ActivityKind.ACTION, False),
        (ActivityKind.ELICITATION, True),
        (ActivityKind.RESPONSE, True),
        (ActivityKind.ERROR, True),
    ],
)
def test_activity_finality(kind: ActivityKind, *, final: bool) -> None:
    """Elicitations, responses and errors end the agent's turn."""
    assert AgentActivity(kind, "body").is_final is final


def test_of_action_fills_the_structure_and_a_plain_body() -> None:
    """A structured action keeps its fields and renders a body for trackers without sessions."""
    bare = AgentActivity.of_action("Searching", "")
    full = AgentActivity.of_action("Commented", "OMNI-2", result="Posted", ephemeral=True)
    assert (bare.kind, bare.body, bare.action, bare.parameter) == (
        ActivityKind.ACTION,
        "Searching",
        "Searching",
        "",
    )
    assert full.body == "Commented: OMNI-2\n\nPosted"
    assert (full.action, full.parameter, full.result, full.ephemeral) == (
        "Commented",
        "OMNI-2",
        "Posted",
        True,
    )


@pytest.mark.parametrize(
    ("kind", "action", "parameter", "result"),
    [
        (ActivityKind.THOUGHT, "Searching", None, None),
        (ActivityKind.RESPONSE, None, None, "done"),
        (ActivityKind.ACTION, None, "src/**", None),
        (ActivityKind.ACTION, None, None, "done"),
    ],
)
def test_action_fields_belong_to_actions_only(
    kind: ActivityKind, action: str | None, parameter: str | None, result: str | None
) -> None:
    """Only an action carries action fields, and never a parameter or result alone."""
    with pytest.raises(ValueError, match="action"):
        AgentActivity(kind, "body", action=action, parameter=parameter, result=result)


@pytest.mark.parametrize(
    ("plan", "summary"),
    [([], None), (None, ""), (None, "   "), (None, "two\nlines"), (None, "cr\rhere")],
)
def test_session_updates_refuse_an_empty_plan_or_bad_summary(
    plan: list[PlanStep] | None, summary: str | None
) -> None:
    """A plan needs a step, and a summary is one non-blank line."""
    with pytest.raises(ValueError, match="session"):
        check_session_update(plan, summary)


def test_session_updates_accept_omitted_or_valid_fields() -> None:
    """Omitted fields and a one-line summary with a plan pass."""
    check_session_update(None, None)
    check_session_update([PlanStep("Fix it")], "Fixing OMNI-1")


def test_rate_limit_parking() -> None:
    """Only a rejection parks, until the reset plus jitter or a fallback."""
    jitter = timedelta(seconds=30)
    resets = NOW + timedelta(hours=2)
    rejected = RateLimit(RateLimitStatus.REJECTED, "seven_day", resets)
    assert rejected.park_until(NOW, jitter) == resets + jitter
    assert not rejected.accepts_new_work
    unknown = RateLimit(RateLimitStatus.REJECTED)
    assert unknown.park_until(NOW, jitter, timedelta(minutes=1)) == NOW + timedelta(
        minutes=1, seconds=30
    )
    stale = RateLimit(RateLimitStatus.REJECTED, resets_at=NOW - timedelta(hours=1))
    assert stale.park_until(NOW, jitter, timedelta(minutes=1)) == NOW + timedelta(
        minutes=1, seconds=30
    )
    warning = RateLimit(RateLimitStatus.ALLOWED_WARNING, resets_at=resets)
    assert warning.park_until(NOW, jitter) is None
    assert RateLimit(RateLimitStatus.ALLOWED).accepts_new_work


def test_rate_limit_warning_pauses_only_at_high_utilization() -> None:
    """A warning keeps work going below 0.9 utilization and stops it at or above."""
    resets = NOW + timedelta(days=6)

    def warned(utilization: float | None) -> RateLimit:
        return RateLimit(RateLimitStatus.ALLOWED_WARNING, "seven_day", resets, utilization)

    assert warned(0.38).accepts_new_work
    assert warned(None).accepts_new_work
    assert warned(0.89).accepts_new_work
    assert not warned(0.9).accepts_new_work
    assert not warned(0.97).accepts_new_work
    assert not RateLimit(RateLimitStatus.REJECTED, "seven_day", resets, 0.38).accepts_new_work


def test_rate_limit_overage_warning_never_pauses() -> None:
    """A warning on the overage window keeps work going; only its rejection stops it."""
    resets = NOW + timedelta(days=17)
    assert RateLimit(RateLimitStatus.ALLOWED_WARNING, "overage", resets, 0.9).accepts_new_work
    assert RateLimit(RateLimitStatus.ALLOWED_WARNING, "overage", resets, 0.99).accepts_new_work
    assert not RateLimit(RateLimitStatus.REJECTED, "overage", resets, 1.0).accepts_new_work


def test_rate_limit_from_epoch_is_aware_utc() -> None:
    """The SDK's Unix reset time becomes an aware UTC datetime."""
    limit = RateLimit.from_epoch(RateLimitStatus.REJECTED, int(NOW.timestamp()), "five_hour")
    assert limit.resets_at == NOW
    assert RateLimit.from_epoch(RateLimitStatus.ALLOWED, None).resets_at is None


def test_a_sub_issue_draft_is_in_its_parents_team() -> None:
    """A draft may name a parent in its own team, and not one in another."""
    assert IssueDraft("OMNI", "Part", parent=IssueKey("OMNI-1")).parent == "OMNI-1"
    with pytest.raises(ValueError, match="CAR-1"):
        IssueDraft("OMNI", "Part", parent=IssueKey("CAR-1"))


@pytest.mark.parametrize(
    ("kind", "inverse"),
    [
        (RelationKind.BLOCKS, RelationKind.BLOCKED_BY),
        (RelationKind.BLOCKED_BY, RelationKind.BLOCKS),
        (RelationKind.RELATES_TO, RelationKind.RELATES_TO),
    ],
)
def test_a_relation_reads_as_its_inverse_from_the_other_side(
    kind: RelationKind, inverse: RelationKind
) -> None:
    """Blocking reads as blocked-by from the other issue; relating reads the same."""
    assert kind.inverse is inverse
    assert kind.inverse.inverse is kind
