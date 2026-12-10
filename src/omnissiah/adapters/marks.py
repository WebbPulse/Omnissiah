"""How far a polled stream has been read, without skipping changes shown late.

Linear and Standupless stamp a change's time before the change is visible, so with
concurrent writers a change stamped earlier than one already read can still appear. A
mark that moved to the newest time read would pass it and skip it for good.

A `Mark` therefore never moves past its settle horizon, a fixed time before the poll,
while anything newer is still unread. A poll reads from the mark again, so a change shown
late inside the settle window is still seen, and the mark keeps the ID and stamp of every
entity it returned from the mark onward, so nothing read once is returned twice. Only
entities stamped at or after the mark are kept, so the mark stays as small as the settle
window: once the horizon passes them, they are dropped.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping


class MarkError(ValueError):
    """A stored mark is malformed."""


@dataclass(frozen=True, slots=True)
class Mark:
    """How far one stream has been read.

    Attributes:
        at: The time a poll reads the stream from, inclusive.
        ids: The stamp of every entity returned that was stamped at or after `at`, by ID.
    """

    at: datetime
    ids: Mapping[str, datetime] = field(default_factory=dict[str, datetime])

    def is_new(self, entity_id: str, stamp: datetime) -> bool:
        """Report whether an entity's change has not been returned yet.

        Args:
            entity_id: The entity's ID.
            stamp: The time the upstream stamped the change with.

        Returns:
            True if the change is stamped at or after the mark and is newer than any
            change to the same entity already returned.
        """
        seen = self.ids.get(entity_id)
        return stamp >= self.at and (seen is None or stamp > seen)

    def advance(self, seen: Iterable[tuple[str, datetime]], horizon: datetime) -> Mark:
        """Move the mark past newly returned entities, but not past the settle horizon.

        Args:
            seen: The ID and stamp of each entity just returned.
            horizon: The latest time the mark may move to: the poll's time less the
                settle window, before which every change is taken to be visible.

        Returns:
            The mark at the newest stamp returned or at `horizon`, whichever is earlier
            and never earlier than this mark, keeping the entities stamped from there on.
        """
        stamps = dict(self.ids)
        for entity_id, stamp in seen:
            known = stamps.get(entity_id)
            if known is None or stamp > known:
                stamps[entity_id] = stamp
        newest = max([self.at, *stamps.values()])
        at = max(self.at, min(newest, horizon))
        return Mark(at=at, ids={key: stamp for key, stamp in stamps.items() if stamp >= at})

    def ids_body(self) -> dict[str, str]:
        """Convert the kept entities into their JSON body.

        Returns:
            Each entity's stamp in ISO 8601 UTC, by ID, sorted by ID.
        """
        return {
            entity_id: self.ids[entity_id].astimezone(UTC).isoformat()
            for entity_id in sorted(self.ids)
        }

    @classmethod
    def parse(cls, at: datetime, raw_ids: object) -> Mark:
        """Read a mark from its time and the JSON body of its kept entities.

        Args:
            at: The mark's time, timezone-aware.
            raw_ids: An object of ISO 8601 stamps by ID, as `ids_body` writes it, or a
                list of IDs, as marks written before stamps were kept hold: every one of
                those was stamped at `at`.

        Returns:
            The mark, in UTC, without any entity stamped before `at`.

        Raises:
            MarkError: If the body is neither form, or a stamp is not a timezone-aware
                ISO 8601 time UTC can hold.
        """
        at = _utc(at)
        if isinstance(raw_ids, list):
            listed = cast("list[object]", raw_ids)
            if not all(isinstance(entity_id, str) for entity_id in listed):
                msg = "mark ids hold a non-string"
                raise MarkError(msg)
            return cls(at=at, ids=dict.fromkeys(cast("list[str]", listed), at))
        if not isinstance(raw_ids, dict):
            msg = "mark ids are neither a list nor an object"
            raise MarkError(msg)
        ids: dict[str, datetime] = {}
        for entity_id, raw in cast("dict[str, object]", raw_ids).items():
            stamp = _stamp(raw)
            if stamp >= at:
                ids[entity_id] = stamp
        return cls(at=at, ids=ids)


def _stamp(raw: object) -> datetime:
    """Read one kept entity's stamp.

    Args:
        raw: The stamp's JSON value.

    Returns:
        The stamp in UTC.

    Raises:
        MarkError: If it is not a timezone-aware ISO 8601 time UTC can hold.
    """
    if not isinstance(raw, str):
        msg = "mark stamp is not a string"
        raise MarkError(msg)
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError as error:
        msg = "mark stamp is not an ISO 8601 time"
        raise MarkError(msg) from error
    if stamp.tzinfo is None:
        msg = "mark stamp carries no timezone"
        raise MarkError(msg)
    return _utc(stamp)


def _utc(moment: datetime) -> datetime:
    """Convert a timezone-aware time to UTC.

    Args:
        moment: The time.

    Returns:
        The time in UTC.

    Raises:
        MarkError: If UTC cannot hold it.
    """
    try:
        return moment.astimezone(UTC)
    except OverflowError as error:
        msg = "mark time is out of range in UTC"
        raise MarkError(msg) from error
