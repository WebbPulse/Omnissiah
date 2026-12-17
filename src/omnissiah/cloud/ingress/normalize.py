"""Normalize authenticated webhook payloads into unrouted ingress changes.

Each change's `event_id` is derived the way the matching poller derives it:

- GitHub reuses `omnissiah.adapters.github.normalize`'s change builders on the REST
  objects a webhook embeds, and keys them as `change_events` does. A completed check run
  is a `ci_failed` keyed by the pull request's head, as the poller keys the head's
  failure, so every failing run on one head coalesces into one event. A passing run is a
  candidate `ci_passed`, keyed as the poller keys the head's pass (repository, pull
  request number, head SHA) and carrying that head: one run cannot show that every check
  on the head passed, and ingress reads no forge, so the router confirms the candidate
  against the head's check runs and drops it until all are green. A passing run on a
  commit the pull request has moved past yields nothing. The reason is part of the key,
  so a head that fails and is re-run green yields one of each.
- Linear keys a session's creation by its comment (a mention) or its ID (a delegation), a
  prompt by its activity ID, and a comment by its ID, as `change_key` and `comment_events`
  do.
- Standupless keys a comment by its ID under `standupless:<team>`, as the poller does.
  An `AgentSessionEvent` that opens a session is a `mention` keyed by the comment that
  opened it, as the poller keys the mention, or else a `delegation` keyed by the session's
  ID. A prompt is keyed by the reply comment Standupless turned into it, so the comment's
  own webhook or poll wakes no one twice, and a stop, or a prompt no comment carried, by
  its activity ID.

Nothing wakes because an issue entered a scope (Tyler, 2026-12-09). A Standupless issue
create or update becomes an `issue` change only when it newly delegates or assigns the
issue: a `delegation` summons naming the new delegate, or else the new assignee, as
`app_user_id`, for the router to route to the SME whose scope holds the issue. It is keyed
as the poller keys the summons, by `handover_upstream_id`: a delegation by
`<key>@<updatedAt>`, an assignment by `assigned`, the key and `updatedAt`. When the body
names its `actor`, as Linear's do, the change carries it, and a handover the new holder
made to itself is dropped, as the poller drops the agent's own.
A Linear issue change is dropped: Linear opens an agent session when it delegates an
issue to the app, and that session's change summons the SME.
Every other event is acknowledged and dropped.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, cast

from omnissiah.adapters.github._payload import GitHubApiError, get_str
from omnissiah.adapters.github.auth import RepoRef
from omnissiah.adapters.github.normalize import (
    CHANGE_REASONS,
    GitHubChange,
    check_run_change,
    check_run_failure,
    closed_change,
    conflict_change,
    issue_comment_change,
    mergeable_change,
    review_change,
    review_comment_change,
    source_of,
)
from omnissiah.adapters.linear.normalize import LINEAR_SOURCE, STOP_SIGNAL
from omnissiah.adapters.standupless._summons import handover_upstream_id
from omnissiah.adapters.standupless.poller import SOURCE_PREFIX
from omnissiah.cloud.ingress.changes import ChangeKind, IngressChange, Origin, clip
from omnissiah.cloud.ingress.signatures import Provider
from omnissiah.core.events import event_key
from omnissiah.core.models import Actor, ActorKind, WakeReason
from omnissiah.core.summons import ASSIGNMENT_KEY_PART, SummonsKind

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from omnissiah.cloud.ingress.signatures import VerifiedDelivery

_ISSUE_ACTIONS: Final = frozenset({"create", "update"})
_DELEGATE: Final = "delegateId"
_HANDOVER_FIELDS: Final = (_DELEGATE, "assigneeId")
_APP_ACTOR_TYPES: Final = frozenset({"agent", "app"})


class PayloadError(ValueError):
    """An authenticated payload does not have the shape its event promises."""


def normalize(
    delivery: VerifiedDelivery,
    org_id: str,
    received_at: datetime,
    *,
    trusted_logins: frozenset[str] = frozenset(),
) -> list[IngressChange]:
    """Turn a verified delivery into the changes it carries.

    Args:
        delivery: The verified delivery.
        org_id: The org whose webhook received it.
        received_at: When the ingress accepted it.
        trusted_logins: GitHub logins whose comments and reviews are changes beside the
            repository's owner, members and collaborators.

    Returns:
        The changes, empty for an event Omnissiah does not act on.

    Raises:
        PayloadError: If the payload is malformed for its event.
    """
    origin = Origin(
        org_id=org_id,
        provider=delivery.provider,
        received_at=received_at,
        delivery_id=delivery.delivery_id,
    )
    try:
        if delivery.provider is Provider.GITHUB:
            return github_changes(delivery, origin, trusted_logins=trusted_logins)
        return _NORMALIZERS[delivery.provider](delivery, origin)
    except GitHubApiError as error:
        raise PayloadError(str(error)) from None


def github_changes(
    delivery: VerifiedDelivery,
    origin: Origin,
    *,
    trusted_logins: frozenset[str] = frozenset(),
) -> list[IngressChange]:
    """Normalize a GitHub delivery by its `X-GitHub-Event`.

    A comment, review or review comment by an author `trusted_author` refuses carries no
    change, so an outsider on a public repository wakes no one.

    Args:
        delivery: The verified delivery.
        origin: Where and when the delivery was received.
        trusted_logins: GitHub logins trusted whatever their `author_association`.

    Returns:
        The pull request changes it carries.

    Raises:
        PayloadError: If the payload is malformed for its event.
        GitHubApiError: If an embedded REST object is malformed.
    """
    payload = delivery.payload
    event, action = delivery.event_name, payload.get("action")
    if event not in _GITHUB_EVENTS:
        return []
    repo = _repo(payload)
    found: list[tuple[GitHubChange | None, str | None]] = []
    body = ""
    head = _head_sha(payload.get("pull_request"))
    match event, action:
        case "pull_request_review", "submitted":
            review = _obj(payload, "review")
            body = _opt_str(review, "body") or ""
            found.append(
                (
                    review_change(
                        repo, _pull_number(payload), review, trusted_logins=trusted_logins
                    ),
                    head,
                )
            )
        case "pull_request_review_comment", "created":
            comment = _obj(payload, "comment")
            body = _opt_str(comment, "body") or ""
            found.append(
                (
                    review_comment_change(
                        repo, _pull_number(payload), comment, trusted_logins=trusted_logins
                    ),
                    head,
                )
            )
        case "issue_comment", "created":
            issue = _obj(payload, "issue")
            if issue.get("pull_request") is None:
                return []
            comment = _obj(payload, "comment")
            body = _opt_str(comment, "body") or ""
            found.append(
                (
                    issue_comment_change(
                        repo, _int(issue, "number"), comment, trusted_logins=trusted_logins
                    ),
                    None,
                )
            )
        case "check_run", "completed":
            check_run = _obj(payload, "check_run")
            found.extend(
                _check_run(repo, _int(pull, "number"), check_run, _head_sha(pull))
                for pull in _objs(check_run, "pull_requests")
            )
        case "pull_request", "closed":
            found.append((closed_change(repo, _obj(payload, "pull_request")), head))
        case "pull_request", _:
            pull = _obj(payload, "pull_request")
            found.append((conflict_change(repo, pull), head))
            found.append((mergeable_change(repo, pull), head))
        case _:
            return []
    return [_from_github(origin, change, body, sha) for change, sha in found if change is not None]


def _check_run(
    repo: RepoRef, number: int, check_run: Mapping[str, object], pull_head: str | None
) -> tuple[GitHubChange | None, str | None]:
    """Normalize a completed check run on one pull request's head.

    Args:
        repo: The repository.
        number: The pull request number.
        check_run: The check run object.
        pull_head: The pull request's head commit, as the webhook names it, if it does.

    Returns:
        A failure, keyed as the head's failure, with the pull request's head; a candidate
        pass, keyed as the head's pass, with the run's own head commit, which the router
        confirms against every check run on that commit; or no change for an unfinished or
        stale run, or a pass on a commit that is no longer the pull request's head.
    """
    failure = check_run_failure(repo, number, check_run)
    if failure is not None:
        return failure, pull_head
    change = check_run_change(repo, number, check_run)
    if change is None or CHANGE_REASONS[change.kind] is not WakeReason.CI_PASSED:
        return None, None
    head_sha = get_str(check_run, "head_sha")
    if pull_head is not None and pull_head != head_sha:
        return None, None
    return change, head_sha


def _head_sha(pull: object) -> str | None:
    """Read a pull request's head commit, if a webhook's pull request object names it.

    Args:
        pull: The pull request object, or whatever the payload holds in its place.

    Returns:
        The head commit's SHA, or None when the payload does not name one.
    """
    if not isinstance(pull, dict):
        return None
    head = cast("dict[str, object]", pull).get("head")
    if not isinstance(head, dict):
        return None
    sha = cast("dict[str, object]", head).get("sha")
    return sha if isinstance(sha, str) and sha else None


_GITHUB_EVENTS: Final = frozenset(
    {
        "pull_request_review",
        "pull_request_review_comment",
        "issue_comment",
        "check_run",
        "pull_request",
    }
)


def _from_github(
    origin: Origin, change: GitHubChange, body: str, head_sha: str | None
) -> IngressChange:
    """Convert a GitHub change, keyed as `change_events` keys it.

    Args:
        origin: Where and when the delivery was received.
        change: The change.
        body: The comment or review text, if the change carries one.
        head_sha: The pull request's head commit, if the payload names it.

    Returns:
        The ingress change, with placeholders for the delivery's shared fields.
    """
    reason = CHANGE_REASONS[change.kind]
    source = source_of(change.repo)
    text, truncated = clip(body)
    return IngressChange(
        origin=origin,
        kind=ChangeKind.PULL_REQUEST,
        reason=reason,
        source=source,
        occurred_at=change.occurred_at,
        event_id=event_key(reason, source, *change.key_parts),
        subject=change.subject,
        actor=change.actor,
        repo=change.repo.full_name,
        pull_request=change.pull_request,
        head_sha=head_sha,
        body=text,
        truncated=truncated,
    )


def linear_changes(delivery: VerifiedDelivery, origin: Origin) -> list[IngressChange]:
    """Normalize a Linear delivery by its body's `type` and `action`.

    Args:
        delivery: The verified delivery.
        origin: Where and when the delivery was received.

    Returns:
        The changes it carries.

    Raises:
        PayloadError: If the payload is malformed for its event.
    """
    payload = delivery.payload
    match payload.get("type"), payload.get("action"):
        case "AgentSessionEvent", "created":
            return [_linear_session(origin, payload)]
        case "AgentSessionEvent", "prompted":
            return [_linear_prompt(origin, payload)]
        case "Comment", "create":
            return [_linear_comment(origin, _obj(payload, "data"))]
        case _:
            return []


def _linear_session(origin: Origin, payload: Mapping[str, object]) -> IngressChange:
    """Normalize a new Linear agent session, keyed as `change_key` keys it.

    Args:
        origin: Where and when the delivery was received.
        payload: The `AgentSessionEvent` body.

    Returns:
        A mention when a comment opened the session, otherwise a delegation.

    Raises:
        PayloadError: If the payload is malformed.
    """
    session = _obj(payload, "agentSession")
    issue = _obj(session, "issue")
    comment = _opt_obj(session, "comment")
    comment_id = None if comment is None else _str(comment, "id")
    session_id = _str(session, "id")
    reason = WakeReason.DELEGATION if comment_id is None else WakeReason.MENTION
    return IngressChange(
        origin=origin,
        kind=ChangeKind.SESSION,
        reason=reason,
        source=LINEAR_SOURCE,
        occurred_at=_time(session, "createdAt"),
        event_id=event_key(reason, LINEAR_SOURCE, comment_id or session_id),
        subject=_opt_str(issue, "title") or "",
        actor=_linear_actor(session, "creator"),
        issue=_opt_str(issue, "identifier"),
        upstream_issue_id=_str(issue, "id"),
        agent_session_id=session_id,
        app_user_id=_app_user(payload, session),
        comment_id=comment_id,
    )


def _linear_prompt(origin: Origin, payload: Mapping[str, object]) -> IngressChange:
    """Normalize a prompt in a Linear agent session, keyed as `change_key` keys it.

    Args:
        origin: Where and when the delivery was received.
        payload: The `AgentSessionEvent` body.

    Returns:
        A stop when the prompt carries Linear's stop signal, otherwise a comment.

    Raises:
        PayloadError: If the payload is malformed.
    """
    session = _obj(payload, "agentSession")
    issue = _obj(session, "issue")
    activity = _obj(payload, "agentActivity")
    activity_id = _str(activity, "id")
    reason = WakeReason.STOP if _opt_str(activity, "signal") == STOP_SIGNAL else WakeReason.COMMENT
    content = _opt_obj(activity, "content")
    text, truncated = clip((None if content is None else _opt_str(content, "body")) or "")
    return IngressChange(
        origin=origin,
        kind=ChangeKind.PROMPT,
        reason=reason,
        source=LINEAR_SOURCE,
        occurred_at=_time(activity, "createdAt"),
        event_id=event_key(reason, LINEAR_SOURCE, activity_id),
        subject=_opt_str(issue, "title") or "",
        actor=_linear_actor(activity, "user"),
        issue=_opt_str(issue, "identifier"),
        upstream_issue_id=_str(issue, "id"),
        agent_session_id=_str(session, "id"),
        app_user_id=_app_user(payload, session),
        body=text,
        truncated=truncated,
    )


def _linear_comment(origin: Origin, data: Mapping[str, object]) -> IngressChange:
    """Normalize a new Linear comment, keyed as `comment_events` keys it.

    Args:
        origin: Where and when the delivery was received.
        data: The `Comment` webhook's `data`.

    Returns:
        A comment change; the router decides whether it mentions an agent.

    Raises:
        PayloadError: If the payload is malformed.
    """
    comment_id = _str(data, "id")
    issue = _opt_obj(data, "issue")
    upstream_issue_id = _opt_str(data, "issueId") or (
        None if issue is None else _opt_str(issue, "id")
    )
    text, truncated = clip(_str(data, "body"))
    return IngressChange(
        origin=origin,
        kind=ChangeKind.COMMENT,
        reason=WakeReason.COMMENT,
        source=LINEAR_SOURCE,
        occurred_at=_time(data, "createdAt"),
        event_id=event_key(WakeReason.COMMENT, LINEAR_SOURCE, comment_id),
        subject="" if issue is None else _opt_str(issue, "title") or "",
        actor=_linear_actor(data, "user"),
        issue=None if issue is None else _opt_str(issue, "identifier"),
        upstream_issue_id=upstream_issue_id,
        comment_id=comment_id,
        parent_id=_opt_str(data, "parentId"),
        body=text,
        truncated=truncated,
    )


def standupless_changes(delivery: VerifiedDelivery, origin: Origin) -> list[IngressChange]:
    """Normalize a Standupless delivery by its body's `type` and `action`.

    Args:
        delivery: The verified delivery.
        origin: Where and when the delivery was received.

    Returns:
        The changes it carries.

    Raises:
        PayloadError: If the payload is malformed for its event.
    """
    payload = delivery.payload
    match payload.get("type"), payload.get("action"):
        case "Comment", "create":
            return [_standupless_comment(origin, _obj(payload, "data"))]
        case "Issue", str() as action if action in _ISSUE_ACTIONS:
            return _handover(origin, payload)
        case "AgentSessionEvent", "created":
            return _standupless_session(origin, payload)
        case "AgentSessionEvent", "prompted":
            return _standupless_prompt(origin, payload)
        case _:
            return []


def _standupless_comment(origin: Origin, data: Mapping[str, object]) -> IngressChange:
    """Normalize a new Standupless comment, keyed as the poller keys it.

    Args:
        origin: Where and when the delivery was received.
        data: The `Comment` webhook's `data`.

    Returns:
        A comment change; the router decides whether it mentions an agent.

    Raises:
        PayloadError: If the payload is malformed or names no issue.
    """
    comment_id = _str(data, "id")
    key = _str(data, "issueIdentifier")
    source = _standupless_source(key)
    author = _opt_str(data, "userId")
    text, truncated = clip(_str(data, "body"))
    return IngressChange(
        origin=origin,
        kind=ChangeKind.COMMENT,
        reason=WakeReason.COMMENT,
        source=source,
        occurred_at=_time(data, "createdAt"),
        event_id=event_key(WakeReason.COMMENT, source, comment_id),
        actor=None if author is None else Actor(author, author),
        issue=key,
        upstream_issue_id=_opt_str(data, "issueId"),
        comment_id=comment_id,
        parent_id=_opt_str(data, "parentId"),
        body=text,
        truncated=truncated,
    )


def _standupless_session(origin: Origin, payload: Mapping[str, object]) -> list[IngressChange]:
    """Normalize a Standupless agent session opened for the agent.

    Args:
        origin: Where and when the delivery was received.
        payload: The `AgentSessionEvent` body.

    Returns:
        A mention when a comment opened the session, otherwise a delegation; none when
        the agent opened the session itself.

    Raises:
        PayloadError: If the payload is malformed.
    """
    session = _obj(payload, "agentSession")
    issue = _obj(session, "issue")
    key = _str(issue, "identifier")
    source = _standupless_source(key)
    session_id = _str(session, "id")
    app_user = _session_agent(payload, session)
    actor = _standupless_actor(payload)
    if actor is not None and actor.actor_id == app_user:
        return []
    comment = _opt_obj(session, "comment")
    comment_id = None if comment is None else _str(comment, "id")
    reason = WakeReason.DELEGATION if comment_id is None else WakeReason.MENTION
    text, truncated = clip("" if comment is None else _opt_str(comment, "body") or "")
    return [
        IngressChange(
            origin=origin,
            kind=ChangeKind.SESSION,
            reason=reason,
            source=source,
            occurred_at=_time(session, "createdAt"),
            event_id=event_key(reason, source, comment_id or session_id),
            subject=_opt_str(issue, "title") or "",
            actor=actor,
            issue=key,
            upstream_issue_id=_opt_str(issue, "id") or _opt_str(session, "issueId"),
            agent_session_id=session_id,
            app_user_id=app_user,
            comment_id=comment_id,
            body=text,
            truncated=truncated,
        )
    ]


def _standupless_prompt(origin: Origin, payload: Mapping[str, object]) -> list[IngressChange]:
    """Normalize a person's prompt in a Standupless agent session.

    Args:
        origin: Where and when the delivery was received.
        payload: The `AgentSessionEvent` body.

    Returns:
        A stop when the prompt carries the stop signal, otherwise a comment; none when the
        agent prompted itself.

    Raises:
        PayloadError: If the payload is malformed.
    """
    session = _obj(payload, "agentSession")
    issue = _obj(session, "issue")
    key = _str(issue, "identifier")
    source = _standupless_source(key)
    app_user = _session_agent(payload, session)
    actor = _standupless_actor(payload)
    if actor is not None and actor.actor_id == app_user:
        return []
    activity = _obj(payload, "agentActivity")
    activity_id = _str(activity, "id")
    comment_id = _opt_str(activity, "sourceCommentId") or None
    stop = _opt_str(activity, "signal") == STOP_SIGNAL
    reason = WakeReason.STOP if stop else WakeReason.COMMENT
    part = activity_id if stop or comment_id is None else comment_id
    content = _opt_obj(activity, "content")
    text, truncated = clip((None if content is None else _opt_str(content, "body")) or "")
    return [
        IngressChange(
            origin=origin,
            kind=ChangeKind.PROMPT,
            reason=reason,
            source=source,
            occurred_at=_time(activity, "createdAt"),
            event_id=event_key(reason, source, part),
            subject=_opt_str(issue, "title") or "",
            actor=actor,
            issue=key,
            upstream_issue_id=_opt_str(issue, "id") or _opt_str(session, "issueId"),
            agent_session_id=_str(session, "id"),
            app_user_id=app_user,
            comment_id=comment_id,
            body=text,
            truncated=truncated,
        )
    ]


def _session_agent(payload: Mapping[str, object], session: Mapping[str, object]) -> str:
    """Read the agent a Standupless agent session belongs to.

    Args:
        payload: The `AgentSessionEvent` body, which carries `appUserId`.
        session: The session, which carries `agentId`.

    Returns:
        The agent's user ID.

    Raises:
        PayloadError: If neither names it.
    """
    found = _opt_str(payload, "appUserId") or _opt_str(session, "agentId")
    if not found:
        msg = "the agent session names no agent"
        raise PayloadError(msg)
    return found


def _standupless_source(key: str) -> str:
    """Name the Standupless stream an issue key belongs to, as the poller does.

    Args:
        key: The issue key, such as `OMNI-48`.

    Returns:
        `standupless:` and the key's team prefix.

    Raises:
        PayloadError: If the key has no team prefix.
    """
    team, dash, number = key.rpartition("-")
    if not (team and dash and number):
        msg = "the issue identifier has no team prefix"
        raise PayloadError(msg)
    return f"{SOURCE_PREFIX}{team}"


def _handover(origin: Origin, payload: Mapping[str, object]) -> list[IngressChange]:
    """Describe a Standupless issue create or update that hands the issue to someone.

    Args:
        origin: Where and when the delivery was received.
        payload: The `Issue` webhook's body, whose `data` holds the issue and whose
            `updatedFrom`, on an update, the previous value of every changed field.

    Returns:
        One `delegation` summons when the change newly set the issue's delegate, or else
        its assignee; otherwise none.

    Raises:
        PayloadError: If the payload is malformed.
    """
    data = _obj(payload, "data")
    previous = _opt_obj(payload, "updatedFrom")
    if payload.get("action") == "update" and previous is None:
        return []
    actor = _standupless_actor(payload)
    for field in _HANDOVER_FIELDS:
        holder = _opt_str(data, field)
        if holder and (previous is None or (field in previous and previous[field] != holder)):
            if actor is not None and actor.actor_id == holder:
                return []
            return [
                _summons(origin, data, holder=holder, delegated=field == _DELEGATE, actor=actor)
            ]
    return []


def _standupless_actor(payload: Mapping[str, object]) -> Actor | None:
    """Read who made a Standupless change, from the body's Linear-shaped `actor`.

    Args:
        payload: The webhook body.

    Returns:
        The actor, an app for an `agent` or `app` type or kind, or None when the body
        names none.

    Raises:
        PayloadError: If the actor is malformed.
    """
    actor = _opt_obj(payload, "actor")
    if actor is None:
        return None
    actor_id = _str(actor, "id")
    name = _opt_str(actor, "name") or actor_id
    declared = _opt_str(actor, "type") or _opt_str(actor, "kind")
    kind = ActorKind.APP if declared in _APP_ACTOR_TYPES else ActorKind.HUMAN
    return Actor(actor_id, name, kind)


def _summons(
    origin: Origin,
    data: Mapping[str, object],
    *,
    holder: str,
    delegated: bool,
    actor: Actor | None,
) -> IngressChange:
    """Build the summons of an issue newly delegated or assigned to `holder`.

    Args:
        origin: Where and when the delivery was received.
        data: The `Issue` webhook's `data`.
        holder: The new delegate or assignee.
        delegated: Whether the issue was delegated rather than assigned.
        actor: Who made the change, if the body names them.

    Returns:
        A `delegation` issue change, keyed as the poller keys the summons by the issue's
        `updatedAt`.

    Raises:
        PayloadError: If the identifier or `updatedAt` is missing or malformed.
    """
    key = _str(data, "identifier")
    source = _standupless_source(key)
    at = _time(data, "updatedAt")
    kind = SummonsKind.DELEGATION if delegated else SummonsKind.ASSIGNMENT
    upstream_id = handover_upstream_id(kind, key, at)
    parts = (upstream_id,) if delegated else (ASSIGNMENT_KEY_PART, key, upstream_id)
    return IngressChange(
        origin=origin,
        kind=ChangeKind.ISSUE,
        reason=WakeReason.DELEGATION,
        source=source,
        occurred_at=at,
        event_id=event_key(WakeReason.DELEGATION, source, *parts),
        subject=_opt_str(data, "title") or "",
        issue=key,
        upstream_issue_id=_opt_str(data, "id"),
        actor=actor,
        app_user_id=holder,
    )


def _repo(payload: Mapping[str, object]) -> RepoRef:
    """Read the delivery's repository.

    Args:
        payload: The GitHub webhook body.

    Returns:
        The repository.

    Raises:
        PayloadError: If the repository is missing or its name is malformed.
    """
    try:
        return RepoRef.parse(_str(_obj(payload, "repository"), "full_name"))
    except ValueError as error:
        raise PayloadError(str(error)) from None


def _pull_number(payload: Mapping[str, object]) -> int:
    """Read the pull request number of a review or review comment webhook.

    Args:
        payload: The GitHub webhook body.

    Returns:
        The number.

    Raises:
        PayloadError: If the pull request or its number is missing.
    """
    return _int(_obj(payload, "pull_request"), "number")


def _app_user(payload: Mapping[str, object], session: Mapping[str, object]) -> str:
    """Read the app user that owns a Linear agent session.

    Args:
        payload: The `AgentSessionEvent` body, which carries `appUserId`.
        session: The session, which may carry `appUserId` instead.

    Returns:
        The app user's ID.

    Raises:
        PayloadError: If neither carries it.
    """
    found = _opt_str(payload, "appUserId") or _opt_str(session, "appUserId")
    if not found:
        msg = "the agent session names no app user"
        raise PayloadError(msg)
    return found


def _linear_actor(parent: Mapping[str, object], key: str) -> Actor | None:
    """Read a Linear user from a webhook, which names it `name` or `displayName`.

    Args:
        parent: The object holding the user.
        key: The user field.

    Returns:
        The actor, or None when the field is absent or null.

    Raises:
        PayloadError: If the user is malformed.
    """
    user = _opt_obj(parent, key)
    if user is None:
        return None
    actor_id = _str(user, "id")
    name = _opt_str(user, "displayName") or _opt_str(user, "name") or actor_id
    kind = ActorKind.APP if user.get("app") is True else ActorKind.HUMAN
    return Actor(actor_id, name, kind)


def _obj(parent: Mapping[str, object], key: str) -> Mapping[str, object]:
    """Read a required object field.

    Args:
        parent: The object to read from.
        key: The field.

    Returns:
        The value.

    Raises:
        PayloadError: If the field is missing or not an object.
    """
    found = _opt_obj(parent, key)
    if found is None:
        msg = f"expected {key} to be an object"
        raise PayloadError(msg)
    return found


def _opt_obj(parent: Mapping[str, object], key: str) -> Mapping[str, object] | None:
    """Read an object field that may be absent or null.

    Args:
        parent: The object to read from.
        key: The field.

    Returns:
        The value, or None.

    Raises:
        PayloadError: If the field holds something other than an object or null.
    """
    value = parent.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        msg = f"expected {key} to be an object"
        raise PayloadError(msg)
    return cast("dict[str, object]", value)


def _objs(parent: Mapping[str, object], key: str) -> list[Mapping[str, object]]:
    """Read a required list of objects.

    Args:
        parent: The object to read from.
        key: The field.

    Returns:
        The objects.

    Raises:
        PayloadError: If the field is not a list of objects.
    """
    value = parent.get(key)
    if not isinstance(value, list):
        msg = f"expected {key} to be a list"
        raise PayloadError(msg)
    items = cast("list[object]", value)
    if not all(isinstance(item, dict) for item in items):
        msg = f"expected {key} to hold objects"
        raise PayloadError(msg)
    return cast("list[Mapping[str, object]]", items)


def _str(parent: Mapping[str, object], key: str) -> str:
    """Read a required, non-blank string field.

    Args:
        parent: The object to read from.
        key: The field.

    Returns:
        The value.

    Raises:
        PayloadError: If the field is missing, not a string or blank.
    """
    found = _opt_str(parent, key)
    if found is None or not found.strip():
        msg = f"expected {key} to be a non-blank string"
        raise PayloadError(msg)
    return found


def _opt_str(parent: Mapping[str, object], key: str) -> str | None:
    """Read a string field that may be absent or null.

    Args:
        parent: The object to read from.
        key: The field.

    Returns:
        The value, or None.

    Raises:
        PayloadError: If the field holds something other than a string or null.
    """
    value = parent.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        msg = f"expected {key} to be a string"
        raise PayloadError(msg)
    return value


def _int(parent: Mapping[str, object], key: str) -> int:
    """Read a required positive integer field.

    Args:
        parent: The object to read from.
        key: The field.

    Returns:
        The value.

    Raises:
        PayloadError: If the field is missing or not a positive integer.
    """
    value = parent.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = f"expected {key} to be a positive integer"
        raise PayloadError(msg)
    return value


def _time(parent: Mapping[str, object], key: str) -> datetime:
    """Read a required timezone-aware ISO 8601 field, in UTC.

    Args:
        parent: The object to read from.
        key: The field.

    Returns:
        The time, in UTC.

    Raises:
        PayloadError: If the field is missing, malformed, naive or out of range.
    """
    raw = _str(parent, key)
    msg = f"expected {key} to be a timezone-aware ISO 8601 time"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise PayloadError(msg) from None
    if parsed.tzinfo is None:
        raise PayloadError(msg)
    try:
        return parsed.astimezone(UTC)
    except OverflowError:
        raise PayloadError(msg) from None


_NORMALIZERS: Final[
    Mapping[Provider, Callable[[VerifiedDelivery, Origin], list[IngressChange]]]
] = {
    Provider.GITHUB: github_changes,
    Provider.LINEAR: linear_changes,
    Provider.STANDUPLESS: standupless_changes,
}
