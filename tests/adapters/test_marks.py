"""Tests for the settled stream mark the pollers share."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from omnissiah.adapters.marks import Mark, MarkError

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
SETTLE = timedelta(minutes=1)


def test_a_change_stamped_before_one_already_read_is_still_new() -> None:
    """Inside the settle window, an earlier-stamped change read later is returned once."""
    mark = Mark(at=NOW).advance([("b", NOW + timedelta(seconds=40))], NOW + timedelta(seconds=5))

    assert mark.is_new("a", NOW + timedelta(seconds=30))
    assert not mark.is_new("b", NOW + timedelta(seconds=40))
    after = mark.advance([("a", NOW + timedelta(seconds=30))], NOW + timedelta(seconds=10))
    assert not after.is_new("a", NOW + timedelta(seconds=30))


def test_a_newer_change_to_a_seen_entity_is_new() -> None:
    """An entity changed again after it was returned is returned again."""
    mark = Mark(at=NOW).advance([("a", NOW + timedelta(seconds=10))], NOW)

    assert mark.is_new("a", NOW + timedelta(seconds=20))


def test_the_mark_never_passes_the_horizon_while_newer_ids_are_unread() -> None:
    """The mark stops at the horizon and keeps only the IDs stamped from there on."""
    seen = [(f"e{n}", NOW + timedelta(seconds=n)) for n in range(0, 120, 10)]

    mark = Mark(at=NOW - timedelta(hours=1)).advance(seen, NOW + timedelta(seconds=60))

    assert mark.at == NOW + timedelta(seconds=60)
    assert sorted(mark.ids) == ["e100", "e110", "e60", "e70", "e80", "e90"]


def test_the_kept_ids_shrink_to_the_newest_once_the_horizon_passes() -> None:
    """With nothing new, a later horizon drops every ID but those at the newest stamp."""
    mark = Mark(at=NOW).advance(
        [("a", NOW + timedelta(seconds=10)), ("b", NOW + timedelta(seconds=20))], NOW
    )

    later = mark.advance([], NOW + timedelta(minutes=5))

    assert later.at == NOW + timedelta(seconds=20)
    assert dict(later.ids) == {"b": NOW + timedelta(seconds=20)}


def test_the_mark_never_moves_back() -> None:
    """A horizon earlier than the mark leaves the mark where it is."""
    mark = Mark(at=NOW)

    assert mark.advance([], NOW - SETTLE).at == NOW


def test_ids_round_trip_through_their_body() -> None:
    """A mark parsed from its own body is the same mark."""
    mark = Mark(at=NOW).advance([("a", NOW + timedelta(seconds=10))], NOW)

    assert Mark.parse(mark.at, mark.ids_body()) == mark


def test_a_legacy_id_list_is_read_as_stamped_at_the_mark() -> None:
    """A mark written before stamps were kept holds every ID at its time."""
    mark = Mark.parse(NOW, ["a", "b"])

    assert dict(mark.ids) == {"a": NOW, "b": NOW}
    assert not mark.is_new("a", NOW)
    assert mark.is_new("c", NOW)


def test_ids_stamped_before_the_mark_are_dropped_on_parse() -> None:
    """A kept ID older than the mark cannot matter, so it is not kept."""
    old = (NOW - SETTLE).isoformat()

    assert dict(Mark.parse(NOW, {"a": old}).ids) == {}


@pytest.mark.parametrize(
    "raw",
    [
        "a",
        [1],
        {"a": 1},
        {"a": "yesterday"},
        {"a": "2026-12-08T12:00:00"},
        {"a": "0001-01-01T00:00:00+01:00"},
    ],
)
def test_a_malformed_body_is_refused(raw: object) -> None:
    """IDs that are neither form, or carry a bad stamp, are a `MarkError`."""
    with pytest.raises(MarkError):
        Mark.parse(NOW, raw)
