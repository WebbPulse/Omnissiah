"""Normalize GitHub pull request activity into `Event`s, for the poller and webhooks alike.

Each `*_change` function reads one GitHub object, in the shape both the REST API and the
matching webhook payload carry it, and returns a `GitHubChange`, or None when the object is
not a change that wakes anyone. `change_events` then routes a change to the agents that own
the pull request. The idempotency key comes only from GitHub identifiers, following the
recipe in `omnissiah.core.events`, so the poller and a webhook that see the same change
produce the same `event_id`:

| Change | Reason | Key parts |
|---|---|---|
| review, review comment | `pr_review` | repository, review ID |
| conversation comment | `comment` | comment ID |
| conversation comment that mentions the App | `mention` | comment ID |
| review whose body mentions the App | `mention` | repository, review ID |
| a check failed on the head | `ci_failed` | repository, pull request number, head SHA |
| every check on the head passed | `ci_passed` | repository, pull request number, head SHA |
| merge conflict | `merge_conflict` | repository, pull request number, head SHA, base SHA |
| turned mergeable | `pr_mergeable` | repository, pull request number, head SHA |
| merged | `pr_merged` | repository, pull request number |
| closed unmerged | `pr_closed` | repository, pull request number |

CI wakes a pull request at most once per head commit and outcome, however many check runs
the head has: `head_checks_change` reads the head's whole check list and reports a failure
as soon as any check fails, naming the failing checks, and a pass once every check has
completed green. The reason is part of the key, so a head that fails and is then re-run
green yields one `ci_failed` and one `ci_passed`, and re-polls of either dedupe. A single
check run, as a webhook delivers it, can only show a failure: `check_run_failure` keys it
as `head_checks_change` keys the head's failure, so both paths coalesce.

A review comment always belongs to a review, so it shares the review's key and the two
coalesce into one event. A mention shares the comment key family, so a comment seen once
as a mention and once as a plain comment still coalesces. Changes the App made itself
yield no events, so the App never wakes an agent with its own work.

Only a trusted author's comment, review or review comment is a change at all (OMNI-475):
`trusted_author` accepts the repository's owner, its organization's members and its
collaborators, by GitHub's `author_association`, and the logins an operator allowlists. Any
other author, or an object that does not say who its author is to the repository, wakes no
one, since anyone may comment on a public repository's pull requests.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from omnissiah.adapters.github._payload import (
    GitHubApiError,
    get_datetime,
    get_id,
    get_int,
    get_object,
    get_optional_object,
    get_optional_str,
    get_str,
)
from omnissiah.core.events import event_key
from omnissiah.core.mentions import mentions_any
from omnissiah.core.models import (
    MERGEABLE_STATES,
    PASSING_CONCLUSIONS,
    Actor,
    ActorKind,
    CheckConclusion,
    Event,
    WakeReason,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence
    from datetime import datetime

    from omnissiah.adapters.github.auth import RepoRef
    from omnissiah.core.models import AgentId


class ChangeKind(StrEnum):
    """What happened on a pull request."""

    REVIEW = "review"
    COMMENT = "comment"
    MENTION = "mention"
    CI_FAILED = "ci_failed"
    CI_PASSED = "ci_passed"
    MERGE_CONFLICT = "merge_conflict"
    MERGEABLE = "mergeable"
    MERGED = "merged"
    CLOSED = "closed"


CHANGE_REASONS: Mapping[ChangeKind, WakeReason] = {
    ChangeKind.REVIEW: WakeReason.PR_REVIEW,
    ChangeKind.COMMENT: WakeReason.COMMENT,
    ChangeKind.MENTION: WakeReason.MENTION,
    ChangeKind.CI_FAILED: WakeReason.CI_FAILED,
    ChangeKind.CI_PASSED: WakeReason.CI_PASSED,
    ChangeKind.MERGEABLE: WakeReason.PR_MERGEABLE,
    ChangeKind.MERGE_CONFLICT: WakeReason.MERGE_CONFLICT,
    ChangeKind.MERGED: WakeReason.PR_MERGED,
    ChangeKind.CLOSED: WakeReason.PR_CLOSED,
}


class AuthorAssociation(StrEnum):
    """The `author_association` values GitHub gives the roles trusted to steer an agent."""

    OWNER = "OWNER"
    MEMBER = "MEMBER"
    COLLABORATOR = "COLLABORATOR"


TRUSTED_ASSOCIATIONS: Final = frozenset(AuthorAssociation)

_IGNORED_CONCLUSIONS = frozenset({CheckConclusion.STALE})
_NAMED_FAILURES = 5


@dataclass(frozen=True, slots=True)
class GitHubChange:
    """One normalized change to a pull request.

    Attributes:
        kind: What happened.
        repo: The repository the pull request belongs to.
        pull_request: The pull request number.
        key_parts: The GitHub identifiers the idempotency key is derived from.
        occurred_at: When GitHub says the change happened.
        subject: A one-line description of the change.
        actor: Who made the change, if GitHub says.
    """

    kind: ChangeKind
    repo: RepoRef
    pull_request: int
    key_parts: tuple[str | int, ...]
    occurred_at: datetime
    subject: str
    actor: Actor | None = None


def source_of(repo: RepoRef) -> str:
    """Name the event source for a repository.

    Args:
        repo: The repository.

    Returns:
        `github:<owner>/<name>`, as `Event.source` names it.
    """
    return f"github:{repo.full_name}"


def user_actor(payload: Mapping[str, object]) -> Actor:
    """Read a GitHub user or bot.

    Args:
        payload: The user object.

    Returns:
        The actor, an app when GitHub marks it as a bot.
    """
    kind = ActorKind.APP if payload.get("type") == "Bot" else ActorKind.HUMAN
    return Actor(str(get_int(payload, "id")), get_id(payload, "login"), kind)


def trusted_author(payload: Mapping[str, object], allowed_logins: Collection[str]) -> bool:
    """Report whether a comment's or review's author may steer an agent.

    Fails closed: an `author_association` that is missing, null, not a string or not a
    trusted role leaves the author untrusted unless their login is allowlisted.

    Args:
        payload: The comment or review object.
        allowed_logins: Logins trusted whatever their association, compared without case.

    Returns:
        True when the author is the repository's owner, a member of its organization or a
        collaborator, or their login is in `allowed_logins`.
    """
    association = payload.get("author_association")
    if isinstance(association, str) and association in TRUSTED_ASSOCIATIONS:
        return True
    try:
        user = get_optional_object(payload, "user")
        login = None if user is None else get_optional_str(user, "login")
    except GitHubApiError:
        return False
    return login is not None and login.casefold() in {name.casefold() for name in allowed_logins}


def review_change(  # noqa: PLR0913
    repo: RepoRef,
    number: int,
    review: Mapping[str, object],
    *,
    app_slug: str | None = None,
    aliases: Iterable[str] = (),
    trusted_logins: Collection[str] = frozenset(),
) -> GitHubChange | None:
    """Normalize a pull request review.

    Args:
        repo: The repository.
        number: The pull request number.
        review: The review object.
        app_slug: The App's slug, so a review whose body mentions it is a mention, or
            None to read every review as a review.
        aliases: The installation's mention aliases, which mention the App as its slug
            does when there is a slug.
        trusted_logins: Logins trusted whatever their `author_association`.

    Returns:
        The change, or None for a pending review that was never submitted or one by an
        untrusted author.
    """
    state = get_str(review, "state")
    if state == "PENDING" or not trusted_author(review, trusted_logins):
        return None
    mentioned = _mentions_app(review, app_slug, aliases)
    return GitHubChange(
        kind=ChangeKind.MENTION if mentioned else ChangeKind.REVIEW,
        repo=repo,
        pull_request=number,
        key_parts=(repo.full_name, get_int(review, "id")),
        occurred_at=get_datetime(review, "submitted_at"),
        subject=f"{'mention in a ' if mentioned else ''}{state.lower()} review on "
        f"{repo.full_name}#{number}",
        actor=_optional_actor(review, "user"),
    )


def review_comment_change(
    repo: RepoRef,
    number: int,
    comment: Mapping[str, object],
    *,
    trusted_logins: Collection[str] = frozenset(),
) -> GitHubChange | None:
    """Normalize an inline review comment, keyed by the review it belongs to.

    Args:
        repo: The repository.
        number: The pull request number.
        comment: The review comment object.
        trusted_logins: Logins trusted whatever their `author_association`.

    Returns:
        The change, or None when the comment names no review or its author is untrusted.
    """
    if comment.get("pull_request_review_id") is None:
        return None
    if not trusted_author(comment, trusted_logins):
        return None
    return GitHubChange(
        kind=ChangeKind.REVIEW,
        repo=repo,
        pull_request=number,
        key_parts=(repo.full_name, get_int(comment, "pull_request_review_id")),
        occurred_at=get_datetime(comment, "created_at"),
        subject=f"review comment on {repo.full_name}#{number}",
        actor=_optional_actor(comment, "user"),
    )


def issue_comment_change(  # noqa: PLR0913
    repo: RepoRef,
    number: int,
    comment: Mapping[str, object],
    *,
    app_slug: str | None = None,
    aliases: Iterable[str] = (),
    trusted_logins: Collection[str] = frozenset(),
) -> GitHubChange | None:
    """Normalize a conversation comment on a pull request.

    Args:
        repo: The repository.
        number: The pull request number.
        comment: The issue comment object.
        app_slug: The App's slug, so a comment that mentions it is a mention, or None to
            read every comment as a comment.
        aliases: The installation's mention aliases, which mention the App as its slug
            does when there is a slug.
        trusted_logins: Logins trusted whatever their `author_association`.

    Returns:
        The change, or None when its author is untrusted.
    """
    if not trusted_author(comment, trusted_logins):
        return None
    mentioned = _mentions_app(comment, app_slug, aliases)
    return GitHubChange(
        kind=ChangeKind.MENTION if mentioned else ChangeKind.COMMENT,
        repo=repo,
        pull_request=number,
        key_parts=(get_int(comment, "id"),),
        occurred_at=get_datetime(comment, "created_at"),
        subject=f"{'mention in a ' if mentioned else ''}comment on {repo.full_name}#{number}",
        actor=_optional_actor(comment, "user"),
    )


def check_run_change(
    repo: RepoRef, number: int, check_run: Mapping[str, object]
) -> GitHubChange | None:
    """Normalize one check run's completion, keyed by the head commit it checked.

    Args:
        repo: The repository.
        number: The pull request number whose head the run checked.
        check_run: The check run object.

    Returns:
        A passed or failed change, or None while the run is unfinished or when it went
        stale.
    """
    run = _finished_run(check_run)
    if run is None:
        return None
    head_sha = get_str(check_run, "head_sha")
    return GitHubChange(
        kind=ChangeKind.CI_PASSED if run.passed else ChangeKind.CI_FAILED,
        repo=repo,
        pull_request=number,
        key_parts=(repo.full_name, number, head_sha),
        occurred_at=run.completed_at,
        subject=f"check {run.name} {run.conclusion} on {repo.full_name}#{number}",
        actor=run.actor,
    )


def check_run_failure(
    repo: RepoRef, number: int, check_run: Mapping[str, object]
) -> GitHubChange | None:
    """Normalize one check run's completion only when it failed.

    A lone passing run says nothing about the rest of the head's checks, so it is not a
    change; the head's pass comes from `head_checks_change`.

    Args:
        repo: The repository.
        number: The pull request number whose head the run checked.
        check_run: The check run object.

    Returns:
        The failed change, keyed as the head's failure, or None when the run passed, is
        unfinished or went stale.
    """
    change = check_run_change(repo, number, check_run)
    if change is None or change.kind is not ChangeKind.CI_FAILED:
        return None
    return change


def head_checks_change(
    repo: RepoRef, number: int, head_sha: str, check_runs: Iterable[Mapping[str, object]]
) -> GitHubChange | None:
    """Coalesce every check run on a pull request's head into at most one change.

    Args:
        repo: The repository.
        number: The pull request number.
        head_sha: The head commit the runs checked.
        check_runs: The check run objects on the head.

    Returns:
        A failed change naming the failing checks when any finished check failed, even
        while others still run; a passed change once every check finished green; or None
        while checks are still running or when the head has none. Stale runs are skipped.
    """
    finished: list[_FinishedRun] = []
    pending = False
    for check_run in check_runs:
        run = _finished_run(check_run)
        if run is not None:
            finished.append(run)
        elif _unfinished(check_run):
            pending = True
    failed = [run for run in finished if not run.passed]
    if failed:
        return _head_change(repo, number, head_sha, failed, passed=False)
    if pending or not finished:
        return None
    return _head_change(repo, number, head_sha, finished, passed=True)


@dataclass(frozen=True, slots=True)
class _FinishedRun:
    """A check run that finished with a conclusion that counts.

    Attributes:
        name: The check's name.
        conclusion: GitHub's conclusion, as it wrote it.
        passed: Whether the conclusion passes.
        completed_at: When the run finished.
        actor: The App that ran it, if GitHub says.
    """

    name: str
    conclusion: str
    passed: bool
    completed_at: datetime
    actor: Actor | None


def _unfinished(check_run: Mapping[str, object]) -> bool:
    """Report whether a check run has not finished yet.

    Args:
        check_run: The check run object.

    Returns:
        True while the run is queued or in progress, or completed with no conclusion.
    """
    if get_str(check_run, "status") != "completed":
        return True
    return get_optional_str(check_run, "conclusion") is None


def _finished_run(check_run: Mapping[str, object]) -> _FinishedRun | None:
    """Read a finished check run.

    Args:
        check_run: The check run object.

    Returns:
        The run, or None while it is unfinished or when it went stale. An unknown
        conclusion counts as a failure.
    """
    if _unfinished(check_run):
        return None
    raw = get_str(check_run, "conclusion")
    try:
        conclusion = CheckConclusion(raw)
    except ValueError:
        conclusion = CheckConclusion.FAILURE
    if conclusion in _IGNORED_CONCLUSIONS:
        return None
    app = get_optional_object(check_run, "app")
    return _FinishedRun(
        name=get_str(check_run, "name"),
        conclusion=raw,
        passed=conclusion in PASSING_CONCLUSIONS,
        completed_at=get_datetime(check_run, "completed_at"),
        actor=None
        if app is None
        else Actor(str(get_int(app, "id")), get_id(app, "slug"), ActorKind.APP),
    )


def _head_change(
    repo: RepoRef, number: int, head_sha: str, runs: Sequence[_FinishedRun], *, passed: bool
) -> GitHubChange:
    """Build the one CI change for a head from the runs that decide it.

    Args:
        repo: The repository.
        number: The pull request number.
        head_sha: The head commit.
        runs: The failing runs for a failure, or every run for a pass; never empty.
        passed: Whether every check passed.

    Returns:
        The change, acted by the App that ran the runs when only one App did, so the App's
        own checks wake no one.
    """
    actors = {run.actor for run in runs}
    target = f"{repo.full_name}#{number}"
    if passed:
        subject = f"all {len(runs)} checks passed on {target}"
    else:
        names = sorted({run.name for run in runs})
        named = ", ".join(names[:_NAMED_FAILURES])
        more = len(names) - _NAMED_FAILURES
        extra = f" and {more} more" if more > 0 else ""
        subject = f"checks failed on {target}: {named}{extra}"
    return GitHubChange(
        kind=ChangeKind.CI_PASSED if passed else ChangeKind.CI_FAILED,
        repo=repo,
        pull_request=number,
        key_parts=(repo.full_name, number, head_sha),
        occurred_at=max(run.completed_at for run in runs),
        subject=subject,
        actor=next(iter(actors)) if len(actors) == 1 else None,
    )


def conflict_change(repo: RepoRef, pull: Mapping[str, object]) -> GitHubChange | None:
    """Normalize a pull request's mergeability into a conflict, if it has one.

    A head that is behind its base, which a branch rule may require to be up to date,
    counts as a conflict too: either way the fix is to rebase.

    Args:
        repo: The repository.
        pull: The full pull request object, which carries `mergeable`.

    Returns:
        The change when GitHub reports the open pull request cannot merge cleanly or is
        behind its base, or None when it can merge, is closed, or GitHub has not finished
        computing mergeability.
    """
    if get_str(pull, "state") != "open":
        return None
    behind = pull.get("mergeable_state") == "behind"
    if pull.get("mergeable") is not False and pull.get("mergeable_state") != "dirty" and not behind:
        return None
    number = get_int(pull, "number")
    head_sha = get_str(get_object(pull, "head"), "sha")
    base_sha = get_str(get_object(pull, "base"), "sha")
    return GitHubChange(
        kind=ChangeKind.MERGE_CONFLICT,
        repo=repo,
        pull_request=number,
        key_parts=(repo.full_name, number, head_sha, base_sha),
        occurred_at=get_datetime(pull, "updated_at"),
        subject=(
            f"{repo.full_name}#{number} is behind its base"
            if behind
            else f"merge conflict on {repo.full_name}#{number}"
        ),
    )


def mergeable_change(repo: RepoRef, pull: Mapping[str, object]) -> GitHubChange | None:
    """Normalize a pull request's mergeability into a turn to mergeable, if it has turned.

    The key holds the head, so a pull request wakes its owner once per head that GitHub
    reports mergeable, not again each time its base branch moves.

    Args:
        repo: The repository.
        pull: The full pull request object, which carries `mergeable_state`.

    Returns:
        The change when the open, ready pull request is `clean`, `has_hooks` or `unstable`,
        so the forge's rules would let it merge, or None otherwise, including while GitHub
        has not finished computing mergeability.
    """
    if get_str(pull, "state") != "open" or pull.get("draft") is True:
        return None
    if pull.get("mergeable_state") not in MERGEABLE_STATES:
        return None
    number = get_int(pull, "number")
    head_sha = get_str(get_object(pull, "head"), "sha")
    return GitHubChange(
        kind=ChangeKind.MERGEABLE,
        repo=repo,
        pull_request=number,
        key_parts=(repo.full_name, number, head_sha),
        occurred_at=get_datetime(pull, "updated_at"),
        subject=f"{repo.full_name}#{number} is mergeable",
    )


def closed_change(repo: RepoRef, pull: Mapping[str, object]) -> GitHubChange | None:
    """Normalize a pull request being merged or closed.

    Args:
        repo: The repository.
        pull: The pull request object.

    Returns:
        A merged or closed change, or None while the pull request is open.
    """
    if get_str(pull, "state") != "closed":
        return None
    number = get_int(pull, "number")
    merged = get_optional_str(pull, "merged_at") is not None
    return GitHubChange(
        kind=ChangeKind.MERGED if merged else ChangeKind.CLOSED,
        repo=repo,
        pull_request=number,
        key_parts=(repo.full_name, number),
        occurred_at=get_datetime(pull, "merged_at" if merged else "closed_at"),
        subject=f"{'merged' if merged else 'closed'} {repo.full_name}#{number}",
        actor=_optional_actor(pull, "merged_by") if merged else None,
    )


def authored_by_app(change: GitHubChange, app_slug: str) -> bool:
    """Report whether the App itself made a change.

    Args:
        change: The change.
        app_slug: The App's slug, whose bot user is `<slug>[bot]`.

    Returns:
        True when the actor is the App or its bot user.
    """
    return is_app(change.actor, app_slug)


def is_app(actor: Actor | None, app_slug: str) -> bool:
    """Report whether an actor is the App.

    Args:
        actor: The actor, or None when GitHub names none.
        app_slug: The App's slug, whose bot user is `<slug>[bot]`.

    Returns:
        True when the actor is the App or its bot user.
    """
    if actor is None or actor.kind is not ActorKind.APP:
        return False
    return actor.name.casefold() in {app_slug.casefold(), f"{app_slug}[bot]".casefold()}


def pull_author(pull: Mapping[str, object]) -> Actor | None:
    """Read who opened a pull request.

    Args:
        pull: The pull request object.

    Returns:
        The author, or None when GitHub names none, as for a deleted account.
    """
    return _optional_actor(pull, "user")


def opened_by_other_app(pull: Mapping[str, object], app_slug: str) -> bool:
    """Report whether another App opened a pull request, such as a second install's.

    Args:
        pull: The pull request object.
        app_slug: This App's slug.

    Returns:
        True when the author is an App other than this one.
    """
    author = pull_author(pull)
    return author is not None and author.kind is ActorKind.APP and not is_app(author, app_slug)


def change_events(
    change: GitHubChange, agents: Iterable[AgentId], *, app_slug: str
) -> tuple[Event, ...]:
    """Route a change to the agents that own its pull request.

    Args:
        change: The change.
        agents: The agents that own the pull request.
        app_slug: The App's slug, so its own changes are dropped.

    Returns:
        One event per agent, in sorted agent order, or none when core has no reason for
        the change's kind or the App made it.
    """
    reason = CHANGE_REASONS.get(change.kind)
    if reason is None or authored_by_app(change, app_slug):
        return ()
    source = source_of(change.repo)
    key = event_key(reason, source, *change.key_parts)
    return tuple(
        Event(
            event_id=key,
            agent_id=agent,
            reason=reason,
            occurred_at=change.occurred_at,
            subject=change.subject,
            actor=change.actor,
            pull_request=change.pull_request,
            source=source,
        )
        for agent in sorted(set(agents))
    )


def _mentions_app(
    payload: Mapping[str, object], app_slug: str | None, aliases: Iterable[str]
) -> bool:
    """Report whether a comment or review body mentions the App.

    Args:
        payload: The comment or review object.
        app_slug: The App's slug, or None.
        aliases: The installation's mention aliases.

    Returns:
        True when there is a slug and the body mentions it, or one of the aliases,
        outside code.
    """
    if app_slug is None:
        return False
    body = get_optional_str(payload, "body")
    return body is not None and mentions_any(body, (app_slug, *aliases))


def _optional_actor(payload: Mapping[str, object], key: str) -> Actor | None:
    """Read a user field that may be null, as for a deleted account.

    Args:
        payload: The object holding the user.
        key: The user field.

    Returns:
        The actor, or None.
    """
    user = get_optional_object(payload, key)
    return None if user is None else user_actor(user)
