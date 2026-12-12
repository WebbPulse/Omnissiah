"""Reading summonses of the agent out of the Standupless API's issue, activity and inbox rows.

A person summons the agent on Standupless in three ways, each seen in its own stream:

- A delegation or an assignment shows in the issue list's delta read, as the row's
  `delegate_id` or `assignee_id` newly naming the agent's own user. `Holding` records
  what the agent holds of an issue, so a reread of the same row summons nobody.
- Who made that change, and when, come from the issue's activity: the newest
  `field_changed` row that set the field to the agent, or failing that the `created`
  row. `handover_from_activity` reads them.
- The summons is keyed by the issue and its `updated_at` at the change, never by the
  activity row, because the cloud webhook sees the issue but not its activity.
  `handover_upstream_id` builds the identifier both paths key it by.
- An @mention anywhere in the workspace shows as a `mentioned` notification in the
  agent's inbox. `mention_notice` reads one.
- A person opening an agent session for the agent, or prompting one it has, shows in
  the agent's session list and the session's activities. `session_notice` and
  `prompt_notice` read them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC
from typing import TYPE_CHECKING

from omnissiah.adapters.standupless._wire import (
    as_object,
    identifier,
    optional_identifier,
    optional_string,
    string,
    timestamp,
)
from omnissiah.core.models import Actor, ActorKind, WakeReason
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
USER_ACTOR_KIND = "user"
PROMPT_ACTIVITY = "prompt"
STOP_SIGNAL = "stop"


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


def handover_upstream_id(kind: SummonsKind, key: str, updated_at: datetime) -> str:
    """Build the upstream identifier a delegation or assignment summons is keyed by.

    The poller and the cloud webhook both see the issue's key and its `updated_at` at
    the change, so both key one handover alike.

    Args:
        kind: Whether the issue was delegated or assigned.
        key: The issue's key, such as `OMNI-48`.
        updated_at: The issue's `updated_at` at the change. Must be timezone-aware.

    Returns:
        `<key>@<updated_at>` for a delegation, or the bare `updated_at` for an
        assignment, whose key parts already carry the issue's key; `updated_at` is
        written in UTC, in ISO 8601.

    Raises:
        ValueError: If `updated_at` is naive.
    """
    if updated_at.tzinfo is None:
        msg = "a handover needs a timezone-aware updated_at"
        raise ValueError(msg)
    stamp = updated_at.astimezone(UTC).isoformat()
    return f"{key}@{stamp}" if kind is SummonsKind.DELEGATION else stamp


@dataclass(frozen=True, slots=True)
class Handover:
    """The change that delegated or assigned an issue to the agent.

    Attributes:
        occurred_at: When the change happened upstream.
        actor_id: Who made the change, if known.
        actor_kind: Whether that actor is a person or an app.
    """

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


@dataclass(frozen=True, slots=True)
class SessionNotice:
    """One agent session of the agent, as its session list shows it.

    Attributes:
        session_id: The session's ID.
        issue_id: The ID of the issue the session is on.
        creator_id: Who opened the session.
        source_comment_id: The root comment of the session's thread, if it has one.
        created_at: When the session was opened.
        updated_at: When the session last changed, as each new activity moves it.
    """

    session_id: str
    issue_id: str
    creator_id: str
    source_comment_id: str | None
    created_at: datetime
    updated_at: datetime

    @property
    def kind(self) -> SummonsKind:
        """How opening the session summoned the agent: a mention when a comment opened it."""
        return SummonsKind.DELEGATION if self.source_comment_id is None else SummonsKind.MENTION

    @property
    def upstream_id(self) -> str:
        """The identifier the summons is keyed by: the comment, or else the session."""
        return self.session_id if self.source_comment_id is None else self.source_comment_id


def session_notice(row: JsonObject) -> SessionNotice:
    """Read an agent session from the session list.

    Args:
        row: The session as the API returns it.

    Returns:
        The session.
    """
    return SessionNotice(
        session_id=identifier(row, "id"),
        issue_id=identifier(row, "issue_id"),
        creator_id=identifier(row, "creator_id"),
        source_comment_id=optional_identifier(row, "source_comment_id"),
        created_at=timestamp(row, "created_at"),
        updated_at=timestamp(row, "updated_at"),
    )


@dataclass(frozen=True, slots=True)
class PromptNotice:
    """A person's prompt in one of the agent's sessions.

    Attributes:
        activity_id: The prompt activity's ID.
        session_id: The session's ID.
        issue_id: The ID of the issue the session is on.
        author_id: Who sent the prompt.
        body: What the prompt says.
        stop: Whether the prompt asks the agent to stop.
        source_comment_id: The comment the prompt came from, if any.
        created_at: When the prompt was recorded.
    """

    activity_id: str
    session_id: str
    issue_id: str
    author_id: str
    body: str
    stop: bool
    source_comment_id: str | None
    created_at: datetime

    @property
    def reason(self) -> WakeReason:
        """Why the prompt wakes the agent: `stop` for a stop, else `comment`."""
        return WakeReason.STOP if self.stop else WakeReason.COMMENT

    @property
    def upstream_id(self) -> str:
        """The identifier the prompt is keyed by.

        A prompt from a comment shares the comment's key, so the comment read on its
        issue wakes once; a stop or a prompt without a comment is keyed by the activity.
        """
        if self.stop or self.source_comment_id is None:
            return self.activity_id
        return self.source_comment_id


def prompt_notice(row: JsonObject) -> PromptNotice | None:
    """Read a person's prompt from a session's activities.

    Args:
        row: The activity as the API returns it.

    Returns:
        The prompt, or None for an activity of another type or one an app recorded.

    Raises:
        StanduplessProtocolError: If the activity has no content object.
    """
    content = as_object(row.get("content"), "an activity's content")
    if optional_string(content, "type") != PROMPT_ACTIVITY:
        return None
    if optional_string(row, "actor_kind") != USER_ACTOR_KIND:
        return None
    return PromptNotice(
        activity_id=identifier(row, "id"),
        session_id=identifier(row, "session_id"),
        issue_id=identifier(row, "issue_id"),
        author_id=identifier(row, "author_id"),
        body=optional_string(content, "body") or "",
        stop=optional_string(row, "signal") == STOP_SIGNAL,
        source_comment_id=optional_identifier(row, "source_comment_id"),
        created_at=timestamp(row, "created_at"),
    )
