"""Converters from Linear GraphQL nodes to core models, shared by the tracker and poller."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from omnissiah.adapters.linear.parse import (
    LinearResponseError,
    connection_nodes,
    field_bool,
    field_object,
    field_optional_object,
    field_optional_str,
    field_str,
)
from omnissiah.core.models import Actor, ActorKind, Issue, IssueKey, Status, StatusCategory

if TYPE_CHECKING:
    from collections.abc import Mapping

LINEAR_STATE_TYPES: Final[Mapping[str, StatusCategory]] = {
    "triage": StatusCategory.TRIAGE,
    "backlog": StatusCategory.BACKLOG,
    "unstarted": StatusCategory.UNSTARTED,
    "started": StatusCategory.STARTED,
    "completed": StatusCategory.COMPLETED,
    "canceled": StatusCategory.CANCELLED,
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
        actor_id=field_str(node, "id"),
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
    parent = field_optional_object(node, "parent")
    return Issue(
        key=IssueKey(field_str(node, "identifier")),
        title=field_str(node, "title"),
        status=Status(
            name=field_str(state, "name"), category=state_category(field_str(state, "type"))
        ),
        body=field_optional_str(node, "description") or "",
        url=field_optional_str(node, "url") or "",
        assignee=optional_actor(node, "assignee"),
        delegate=optional_actor(node, "delegate"),
        labels=tuple(field_str(label, "name") for label in connection_nodes(node, "labels")),
        project_id=None if project is None else field_str(project, "id"),
        parent=None if parent is None else IssueKey(field_str(parent, "identifier")),
    )
