"""Reading summonses of the agent out of the Standupless API's issue, activity and inbox rows.

A person summons the agent on Standupless in three ways, each seen in its own stream:

- A delegation or an assignment shows in the issue list's delta read, as the row's
  `delegate_id` or `assignee_id` newly naming the agent's own user. `Holding` records
  what the agent holds of an issue, so a reread of the same row summons nobody.
- Who made that change, and its upstream identifier, come from the issue's activity:
  the newest `field_changed` row that set the field to the agent, or failing that the
  `created` row. `handover_from_activity` reads them.
- An @mention anywhere in the workspace shows as a `mentioned` notification in the
  agent's inbox. `mention_notice` reads one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnissiah.adapters.standupless._wire import (
    identifier,
    optional_identifier,
    optional_string,
    string,
    timestamp,
)
from omnissiah.core.models import Actor, ActorKind
from omnissiah.core.summons import SummonsKind

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

    from omnissiah.adapters.standupless._wire import JsonObject

HANDOVER_FIELDS: Mapping[SummonsKind, str] = {
    SummonsKind.DELEGATION: "delegate_id",
    SummonsKind.ASSIGNMENT: "assignee_id",
}
MENTION_NOTIFICATION = "mentioned"
APP_ACTOR_KIND = "app"


@dataclass(frozen=True, slots=True)
class Holding:
    """What the agent holds of one open issue.

    Attributes:
        delegated: Whether the issue is delegated to the agent.
        assigned: Whether the issue is assigned to the agent.
    """

    delegated: bool = False
    assigned: bool = False

    @classmethod
    def of(cls, row: JsonObject, me: str) -> Holding:
        """Read what the agent holds of an issue from its row.

        Args:
            row: The issue as the API returns it.
            me: The agent's own user ID.

        Returns:
            The holding, empty when the agent holds nothing.
        """
        return cls(
            delegated=optional_identifier(row, HANDOVER_FIELDS[SummonsKind.DELEGATION]) == me,
            assigned=optional_identifier(row, HANDOVER_FIELDS[SummonsKind.ASSIGNMENT]) == me,
        )

    def __bool__(self) -> bool:
        """Report whether the agent holds the issue at all.

        Returns:
            True if the issue is delegated or assigned to the agent.
        """
        return self.delegated or self.assigned

    def newly(self, before: Holding | None) -> SummonsKind | None:
        """Name the summons a change from an earlier holding to this one makes.

        A delegation outranks an assignment made in the same change, so one change wakes
        the agent once.

        Args:
            before: What the agent held of the issue before, or None if nothing.

        Returns:
            DELEGATION if the issue was newly delegated to the agent, else ASSIGNMENT if
            it was newly assigned to it, else None.
        """
        if self.delegated and not (before is not None and before.delegated):
            return SummonsKind.DELEGATION
        if self.assigned and not (before is not None and before.assigned):
            return SummonsKind.ASSIGNMENT
        return None


@dataclass(frozen=True, slots=True)
class Handover:
    """The change that delegated or assigned an issue to the agent.

    Attributes:
        upstream_id: The activity row's ID, or a stand-in built from the issue when no
            activity row names the change.
        occurred_at: When the change happened upstream.
        actor_id: Who made the change, if known.
        actor_kind: Whether that actor is a person or an app.
    """

    upstream_id: str
    occurred_at: datetime
    actor_id: str | None = None
    actor_kind: ActorKind = ActorKind.HUMAN


def handover_from_activity(
    rows: Sequence[JsonObject], kind: SummonsKind, me: str, fallback: Handover
) -> Handover:
    """Find the activity row that handed an issue to the agent.

    Args:
        rows: The issue's activity, newest first, as the API returns it.
        kind: Whether the issue was delegated or assigned to the agent.
        me: The agent's own user ID.
        fallback: The handover to answer when no row names the change.

    Returns:
        The newest row that set the field to the agent, or the issue's `created` row,
        whichever comes first; or `fallback`.
    """
    field = HANDOVER_FIELDS[kind]
    for row in rows:
        change = string(row, "kind")
        set_to_me = change == "field_changed" and row.get("field") == field and row.get("to") == me
        if set_to_me or change == "created":
            return Handover(
                upstream_id=identifier(row, "activity_id"),
                occurred_at=timestamp(row, "created_at"),
                actor_id=optional_identifier(row, "actor_id"),
                actor_kind=(
                    ActorKind.APP
                    if optional_string(row, "actor_kind") == APP_ACTOR_KIND
                    else ActorKind.HUMAN
                ),
            )
    return fallback


@dataclass(frozen=True, slots=True)
class MentionNotice:
    """One `mentioned` notification in the agent's inbox.

    Attributes:
        notification_id: The notification's ID.
        issue_id: The ID of the issue the mention is on.
        upstream_id: The mentioning comment's ID, or the notification's ID for a mention
            outside a comment, such as in the issue's description.
        occurred_at: When the mention was made.
        actor: Who mentioned the agent.
    """

    notification_id: str
    issue_id: str
    upstream_id: str
    occurred_at: datetime
    actor: Actor


def mention_notice(row: JsonObject) -> MentionNotice | None:
    """Read a mention of the agent on an issue from an inbox notification.

    Args:
        row: The notification as the API returns it.

    Returns:
        The mention, or None for a notification of another kind or not on an issue.
    """
    if string(row, "kind") != MENTION_NOTIFICATION:
        return None
    issue_id = optional_string(row, "issue_id")
    if not issue_id:
        return None
    notification_id = identifier(row, "notification_id")
    actor_id = identifier(row, "actor_id")
    return MentionNotice(
        notification_id=notification_id,
        issue_id=issue_id,
        upstream_id=optional_identifier(row, "comment_id") or notification_id,
        occurred_at=timestamp(row, "created_at"),
        actor=Actor(actor_id=actor_id, name=optional_string(row, "actor_name") or actor_id),
    )
