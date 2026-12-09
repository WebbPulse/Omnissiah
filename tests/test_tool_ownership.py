"""Tests for scope ownership of changed paths and sign-off records."""

from __future__ import annotations

import pytest

from omnissiah.core import Actor, ActorKind, AgentId, Review, ReviewState
from omnissiah.core.manifest import parse_manifest
from omnissiah.tools.ownership import (
    SignoffRecord,
    approvals,
    caller_scopes,
    ownership,
    parse_record,
)
from tests.fakes import EPOCH

REPO = "WebbPulse/omnissiah"
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
HEAD = "a" * 40
MANIFEST = parse_manifest(
    """
version: 1
scopes:
  - id: core
    tracker: {kind: project, id: OMNI}
    repos: [{repo: WebbPulse/omnissiah, paths: ["src/**"]}]
    checks: []
    autonomy: act
    model: claude-opus-5-5
  - id: core-tests
    tracker: {kind: project, id: OMNI}
    repos: [{repo: WebbPulse/omnissiah, paths: ["tests/**"]}]
    checks: []
    autonomy: act
    model: claude-opus-5-5
  - id: adapters
    tracker: {kind: project, id: ADAPT}
    repos: [{repo: WebbPulse/omnissiah, paths: ["src/adapters/**"]}]
    checks: []
    autonomy: act
    model: claude-opus-5-5
"""
)


def _review(body: str, *, sha: str = HEAD, author: Actor = BOT) -> Review:
    """Build a review.

    Args:
        body: The review's body.
        sha: The commit it was made against.
        author: Who submitted it.

    Returns:
        The review.
    """
    return Review("r", author, ReviewState.COMMENTED, body, EPOCH, sha)


def test_caller_scopes_are_every_scope_on_the_smes_tracker() -> None:
    """An SME acts for every scope that reports to its tracker project."""
    scopes = caller_scopes(MANIFEST, AgentId("project-OMNI"))
    assert [scope.id for scope in scopes] == ["core", "core-tests"]


def test_a_more_specific_glob_takes_a_path_from_the_caller() -> None:
    """Another scope's narrower glob wins the path over the caller's broad one."""
    mine = caller_scopes(MANIFEST, AgentId("project-OMNI"))
    split = ownership(
        MANIFEST, REPO, ["src/a.py", "tests/t.py", "src/adapters/x.py", "README.md"], mine
    )
    assert split.own == {"core", "core-tests"}
    assert split.others == {"adapters"}
    assert split.foreign == ("src/adapters/x.py", "README.md")
    assert split.unowned == ("README.md",)


def test_a_record_round_trips_through_a_review_body() -> None:
    """The marker `render` writes is what `parse_record` reads back."""
    record = SignoffRecord(scopes=("core",), sha=HEAD, approve=True)
    assert parse_record(f"Looks good.\n\n{record.render()}") == record


@pytest.mark.parametrize(
    "body",
    [
        "no record here",
        "<!-- omnissiah:signoff not json -->",
        '<!-- omnissiah:signoff {"approve": "yes", "scopes": ["core"], "sha": "a"} -->',
        '<!-- omnissiah:signoff {"approve": true, "scopes": [1], "sha": "a"} -->',
        '<!-- omnissiah:signoff ["core"] -->',
        'inline <!-- omnissiah:signoff {"approve": true, "scopes": [], "sha": "a"} -->',
    ],
)
def test_malformed_records_are_ignored(body: str) -> None:
    """Anything but a well-formed marker on its own line is no record."""
    assert parse_record(body) is None


def test_approvals_count_only_own_records_at_the_head() -> None:
    """Records by another identity, at another commit or since withdrawn do not count."""
    approve = SignoffRecord(("core",), HEAD, approve=True).render()
    withdraw = SignoffRecord(("adapters",), HEAD, approve=False).render()
    stale = SignoffRecord(("core-tests",), "b" * 40, approve=True).render()
    other = SignoffRecord(("adapters",), HEAD, approve=True).render()
    reviews = [
        _review(approve),
        _review(other),
        _review(withdraw),
        _review(stale),
        _review(SignoffRecord(("core-tests",), HEAD, approve=True).render(), sha="b" * 40),
        _review(SignoffRecord(("x",), HEAD, approve=True).render(), author=Actor("u", "tyler")),
    ]
    assert approvals(reviews, BOT, HEAD) == {"core"}
