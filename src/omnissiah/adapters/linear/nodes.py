"""Converters from Linear GraphQL nodes to core models, shared by the tracker and poller."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from omnissiah.adapters.linear.parse import (
    LinearResponseError,
    connection_nodes,
    field_bool,
    field_datetime,
    field_float,
    field_id,
    field_object,
    field_optional_id,
    field_optional_object,
    field_optional_str,
    field_str,
)
from omnissiah.core.models import (
    Actor,
    ActorKind,
    Comment,
    Issue,
    IssueKey,
    Status,
    StatusCategory,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.core.models import Scope

CLOSED_STATE_TYPES: Final = ("completed", "canceled", "duplicate")
LINEAR_STATE_TYPES: Final[Mapping[str, StatusCategory]] = {
    "triage": StatusCategory.TRIAGE,
    "backlog": StatusCategory.BACKLOG,
    "unstarted": StatusCategory.UNSTARTED,
    "started": StatusCategory.STARTED,
    "completed": StatusCategory.COMPLETED,
    "canceled": StatusCategory.CANCELLED,
    "duplicate": StatusCategory.CANCELLED,
}


def state_category(state_type: str) -> StatusCategory:
    """Map a Linear workflow state type to a status category.

    Args:
        state_type: The state's type, such as "started".

    Returns:
        The status category.

    Raises:
        LinearResponseError: If the type is not one Linear documents.
    """
    category = LINEAR_STATE_TYPES.get(state_type)
    if category is None:
        msg = f"unknown Linear workflow state type {state_type!r}"
        raise LinearResponseError(msg)
    return category


def actor_from_node(node: Mapping[str, object]) -> Actor:
    """Convert a user node.

    Args:
        node: The user node.

    Returns:
        The actor, an app if the user is an app user.
    """
    return Actor(
        actor_id=field_id(node, "id"),
        name=field_str(node, "displayName"),
        kind=ActorKind.APP if field_bool(node, "app") else ActorKind.HUMAN,
    )


def optional_actor(node: Mapping[str, object], key: str) -> Actor | None:
    """Convert a nullable user field.

    Args:
        node: The object holding the field.
        key: The field's name.

    Returns:
        The actor, or None if the field is null.
    """
    user = field_optional_object(node, key)
    return None if user is None else actor_from_node(user)


def issue_from_node(node: Mapping[str, object]) -> Issue:
    """Convert an issue node.

    Args:
        node: The issue node.

    Returns:
        The issue.
    """
    state = field_object(node, "state")
    project = field_optional_object(node, "project")
    milestone = field_optional_object(node, "projectMilestone")
    parent = field_optional_object(node, "parent")
    return Issue(
        key=IssueKey(field_id(node, "identifier")),
        title=field_str(node, "title"),
        status=Status(
            name=field_str(state, "name"), category=state_category(field_str(state, "type"))
        ),
        body=field_optional_str(node, "description") or "",
        url=field_optional_str(node, "url") or "",
        assignee=optional_actor(node, "assignee"),
        delegate=optional_actor(node, "delegate"),
        labels=tuple(field_str(label, "name") for label in connection_nodes(node, "labels")),
        project_id=None if project is None else field_id(project, "id"),
        parent=None if parent is None else IssueKey(field_id(parent, "identifier")),
        project_name=None if project is None else field_optional_str(project, "name"),
        milestone_id=None if milestone is None else field_id(milestone, "id"),
        milestone_name=None if milestone is None else field_optional_str(milestone, "name"),
        estimate=_estimate(node),
    )


def _estimate(node: Mapping[str, object]) -> str | None:
    """Read an issue's estimate as text.

    Args:
        node: The issue node.

    Returns:
        The estimate's points, such as "3" or "0.5", or None when it has none.
    """
    if node.get("estimate") is None:
        return None
    points = field_float(node, "estimate")
    return str(int(points)) if points.is_integer() else str(points)


def is_open(issue: Issue) -> bool:
    """Report whether an issue is neither completed nor canceled.

    Args:
        issue: The issue.

    Returns:
        True if the issue is still open.
    """
    return issue.status.category not in {StatusCategory.COMPLETED, StatusCategory.CANCELLED}


def scope_filter(scope: Scope) -> dict[str, object]:
    """Build the Linear issue filter for a scope's open issues.

    Args:
        scope: The scope to filter by.

    Returns:
        An `IssueFilter` value.
    """
    issue_filter: dict[str, object] = {"state": {"type": {"nin": list(CLOSED_STATE_TYPES)}}}
    if scope.team_keys:
        issue_filter["team"] = {"key": {"in": sorted(scope.team_keys)}}
    if scope.project_ids:
        issue_filter["project"] = {"id": {"in": sorted(scope.project_ids)}}
    if scope.labels:
        issue_filter["labels"] = {"some": {"name": {"in": sorted(scope.labels)}}}
    return issue_filter


def comment_author(node: Mapping[str, object]) -> Actor:
    """Work out who wrote a comment.

    Args:
        node: The comment node.

    Returns:
        The user, else the integration bot, else the external user who wrote it.
    """
    user = optional_actor(node, "user")
    if user is not None:
        return user
    bot = field_optional_object(node, "botActor")
    if bot is not None:
        name = field_optional_str(bot, "name") or "bot"
        return Actor(actor_id=field_optional_id(bot, "id") or name, name=name, kind=ActorKind.APP)
    external = field_optional_object(node, "externalUser")
    if external is not None:
        return Actor(actor_id=field_id(external, "id"), name=field_str(external, "displayName"))
    return Actor(actor_id="unknown", name="unknown")


def comment_from_node(key: IssueKey, node: Mapping[str, object]) -> Comment:
    """Convert a comment node.

    Args:
        key: The issue the comment is on.
        node: The comment node.

    Returns:
        The comment.
    """
    parent = field_optional_object(node, "parent")
    return Comment(
        comment_id=field_id(node, "id"),
        issue=key,
        author=comment_author(node),
        body=field_str(node, "body"),
        created_at=field_datetime(node, "createdAt"),
        parent_id=None if parent is None else field_id(parent, "id"),
    )
