"""Tests for reading each scope's standing directive from the tracker."""

from datetime import datetime, timedelta, timezone

import pytest

from omnissiah.core.directive import (
    DIRECTIVE_AUDIT_TOOL,
    UNTRUSTED_AUTHOR,
    DirectiveSource,
    directive_from_description,
    directive_version,
    extract_directive,
    read_directive,
    resolve_directive,
    tracker_directives,
)
from omnissiah.core.manifest import TrackerScope, TrackerScopeKind
from omnissiah.core.models import Actor, ActorKind, AgentId, AuditOutcome
from tests.fakes import EPOCH, InMemoryAuditSink, InMemoryTracker, ManualClock

pytestmark = pytest.mark.anyio

OMNI = AgentId("omni")
PROJECT = TrackerScope(TrackerScopeKind.PROJECT, "OMNI")
ADHOC = TrackerScope(TrackerScopeKind.ADHOC, "")
ME = Actor("app-1", "omnissiah", ActorKind.APP)
DESCRIPTION = """\
# Omnissiah

Event-driven agents.

## Agent directive

Ship the CLI before the web UI.

- Keep core free of adapters.

## Milestones

Later.
"""


def test_extracts_the_section_up_to_the_next_heading_of_its_level() -> None:
    """The directive runs from its heading to the next heading of the same level."""
    assert extract_directive(DESCRIPTION) == (
        "Ship the CLI before the web UI.\n\n- Keep core free of adapters."
    )


def test_deeper_headings_stay_inside_the_directive() -> None:
    """A subheading belongs to the directive; a higher heading ends it."""
    description = "## Agent directive\nA\n### Detail\nB\n# Next\nC"
    assert extract_directive(description) == "A\n### Detail\nB"


@pytest.mark.parametrize(
    "heading", ["# Agent directive", "###### agent DIRECTIVE", "## Agent directive ##"]
)
def test_heading_matches_any_level_and_case(heading: str) -> None:
    """The heading matches at any level, ignoring case and closing hashes."""
    assert extract_directive(f"{heading}\nGo.") == "Go."


@pytest.mark.parametrize(
    "description",
    [
        None,
        "",
        "# Omnissiah\nNo directive here.",
        "## Agent directive\n\n## Next\nText",
        "Agent directive\nnot a heading",
        "#Agent directive\nnot a heading either",
    ],
)
def test_missing_or_empty_section_is_no_directive(description: str | None) -> None:
    """Without a non-empty section there is no directive."""
    assert extract_directive(description) is None


def test_headings_inside_code_fences_are_ignored() -> None:
    """A fenced heading neither starts nor ends the directive."""
    description = (
        "```\n# Agent directive\nfake\n```\n"
        "## Agent directive\nReal.\n~~~\n## Not a heading\n~~~\nStill real.\n## End\n"
    )
    assert extract_directive(description) == "Real.\n~~~\n## Not a heading\n~~~\nStill real."


def test_version_names_the_text_and_the_edit() -> None:
    """The version changes with the text or the edit time, and is stated in UTC."""
    version = directive_version("Go.", EPOCH)
    assert version.endswith("@2026-01-01T00:00:00+00:00")
    assert version != directive_version("Stop.", EPOCH)
    assert version != directive_version("Go.", EPOCH + timedelta(seconds=1))
    offset = datetime(2026, 1, 1, 3, tzinfo=timezone(timedelta(hours=2)))
    assert directive_version("Go.", offset).endswith("@2026-01-01T01:00:00+00:00")


def test_unknown_author_is_never_human() -> None:
    """A directive with no known author is not trusted, whatever the flag says."""
    directive = directive_from_description(
        "# Agent directive\nGo.", updated_at=EPOCH, author_ids=(), author_is_human=True
    )
    assert directive is not None
    assert not directive.author_is_human


def test_human_directive_is_used() -> None:
    """A directive a human last edited is the one the turn runs under."""
    directive = directive_from_description(
        DESCRIPTION, updated_at=EPOCH, author_ids=("u1",), author_is_human=True, url="https://x"
    )
    effective = resolve_directive(directive, "Manifest text.")
    assert effective.source is DirectiveSource.TRACKER
    assert effective.text.startswith("Ship the CLI")
    assert directive is not None
    assert effective.version == directive.version
    assert effective.edit_url == "https://x"
    assert not effective.rejected


def test_untrusted_directive_falls_back_to_the_manifest() -> None:
    """A directive an app last edited is rejected and the manifest description is used."""
    directive = directive_from_description(
        DESCRIPTION, updated_at=EPOCH, author_ids=("bot",), author_is_human=False, url="u"
    )
    effective = resolve_directive(directive, "Manifest text.")
    assert effective.source is DirectiveSource.MANIFEST
    assert effective.text == "Manifest text."
    assert effective.version == "manifest"
    assert effective.rejected == UNTRUSTED_AUTHOR
    assert effective.tracker == directive
    assert effective.edit_url == "u"


def test_no_directive_and_no_fallback_is_none() -> None:
    """Without either source the turn runs with no directive."""
    effective = resolve_directive(None, "")
    assert effective.source is DirectiveSource.NONE
    assert effective.text == ""
    assert effective.version == "none"
    assert effective.edit_url == ""


async def test_read_directive_skips_the_adhoc_scope() -> None:
    """The ad-hoc scope has no tracker project, so nothing is read."""
    tracker = InMemoryTracker(ME)
    effective = await read_directive(tracker, ADHOC, "")
    assert effective.source is DirectiveSource.NONE
    assert tracker.directive_reads == []


async def test_read_directive_logs_a_rejected_directive(caplog: pytest.LogCaptureFixture) -> None:
    """A tracker directive that is not trusted is logged with the reason."""
    tracker = InMemoryTracker(ME)
    tracker.describe_scope("OMNI", DESCRIPTION, author_ids=("bot",), author_is_human=False)
    effective = await read_directive(tracker, PROJECT, "Fallback.")
    assert effective.source is DirectiveSource.MANIFEST
    assert UNTRUSTED_AUTHOR in caplog.text


async def test_each_resolve_reads_the_tracker_and_records_the_version() -> None:
    """Every turn reads the tracker afresh and the audit trail names the version used."""
    clock = ManualClock()
    tracker = InMemoryTracker(ME, clock=clock)
    audit = InMemoryAuditSink()
    resolve = tracker_directives(tracker, clock=clock, audit=audit)
    tracker.describe_scope("OMNI", DESCRIPTION)
    first = await resolve(OMNI, PROJECT, "Fallback.")
    clock.advance(timedelta(minutes=1))
    tracker.describe_scope("OMNI", "## Agent directive\nPause new work.")
    second = await resolve(OMNI, PROJECT, "Fallback.")
    assert (first.source, second.source) == (DirectiveSource.TRACKER, DirectiveSource.TRACKER)
    assert second.text == "Pause new work."
    assert tracker.directive_reads == ["OMNI", "OMNI"]
    assert [event.target for event in audit.events] == [first.version, second.version]
    event = audit.events[-1]
    assert event.tool == DIRECTIVE_AUDIT_TOOL
    assert event.agent_id == OMNI
    assert event.outcome is AuditOutcome.DONE
    assert event.at == clock.now
    assert event.detail == "project OMNI: tracker"


async def test_audit_names_why_a_directive_was_rejected() -> None:
    """The audit detail carries the source used and the reason for rejecting the tracker's."""
    tracker = InMemoryTracker(ME)
    audit = InMemoryAuditSink()
    tracker.describe_scope("OMNI", DESCRIPTION, author_ids=(), author_is_human=False)
    await tracker_directives(tracker, clock=ManualClock(), audit=audit)(OMNI, PROJECT, "")
    assert audit.events[0].target == "none"
    assert audit.events[0].detail == f"project OMNI: none ({UNTRUSTED_AUTHOR})"


async def test_tracker_errors_propagate() -> None:
    """A failed tracker read fails the turn rather than silently dropping the directive."""

    class Broken(InMemoryTracker):
        """A tracker whose directive read fails."""

        async def scope_directive(self, scope: TrackerScope) -> None:
            """Fail.

            Args:
                scope: Ignored.

            Raises:
                KeyError: Always.
            """
            raise KeyError(scope.id)

    with pytest.raises(KeyError):
        await tracker_directives(Broken(ME), clock=ManualClock())(OMNI, PROJECT, "")
