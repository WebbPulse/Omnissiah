"""Tests for deduplicating exploratory QA findings and filing them through the tracker port."""

from __future__ import annotations

import struct
import zlib
from dataclasses import replace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from omnissiah.core import (
    Actor,
    ActorKind,
    Issue,
    IssueKey,
    IssuePriority,
    Status,
    StatusCategory,
    TrackerCapability,
)
from omnissiah.core.findings import (
    QA_LABEL,
    FilingAction,
    Finding,
    FindingFiler,
    PngScreenshotRedactor,
    Screenshot,
    Severity,
    fingerprint,
    fingerprints_in,
    group_findings,
    normalize_message,
    normalize_route,
    strip_png_metadata,
)
from omnissiah.observability.redaction import REDACTED, Redactor
from tests.fakes import InMemoryTracker

pytestmark = [pytest.mark.anyio, pytest.mark.component]

BOT = Actor(actor_id="bot", name="Omnissiah", kind=ActorKind.APP)
PASSWORD = "hunter2-correct-horse"  # noqa: S105
TOKEN_SHAPE = "ghp_" + "a" * 36


def chunk(kind: bytes, body: bytes) -> bytes:
    """Build one PNG chunk with its length and CRC."""
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def png(*extra: bytes) -> bytes:
    """Build a 1x1 PNG, with extra chunks placed before its image data."""
    header = chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    pixels = chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
    return b"\x89PNG\r\n\x1a\n" + header + b"".join(extra) + pixels + chunk(b"IEND", b"")


def finding(**overrides: object) -> Finding:
    """Build a finding with sensible defaults."""
    base = Finding(
        title="Saving an issue crashes the page",
        route="https://staging.example.test/issues/OMNI-12?tab=activity",
        error_class="TypeError",
        message="Cannot read properties of undefined (reading 'id') at line 42",
        severity=Severity.HIGH,
        steps=("Log in as alice", "Open an issue", "Press Save"),
        expected="The issue saves.",
        actual="The page goes blank.",
        account="alice",
        screenshots=(Screenshot(png(), page_text="Issue OMNI-12"),),
    )
    return replace(base, **overrides)  # pyright: ignore[reportArgumentType]


def make_filer(
    tracker: InMemoryTracker, known: Redactor | None = None, team_key: str = "OMNI"
) -> FindingFiler:
    """Build a filer for one team with the PNG redactor."""
    return FindingFiler(tracker, team_key, redactor=PngScreenshotRedactor(known), known=known)


def test_fingerprints_ignore_ids_numbers_and_query_strings() -> None:
    """Two occurrences of one bug on different records share a fingerprint."""
    first = fingerprint(
        "https://a.test/issues/OMNI-12?x=1", "TypeError", "failed for 4f9c2a1b77 at 12"
    )
    second = fingerprint("/Issues/CAR-7/", "typeerror", "Failed for  9e8d7c6b55 at 13")
    assert first == second
    assert fingerprints_in(f"body\nFingerprint: `{first}`") == (first,)


def test_fingerprints_split_on_error_class_route_and_message() -> None:
    """A different error, route or message is a different finding."""
    base = fingerprint("/issues/1", "TypeError", "boom")
    assert fingerprint("/issues/1", "RangeError", "boom") != base
    assert fingerprint("/projects/1", "TypeError", "boom") != base
    assert fingerprint("/issues/1", "TypeError", "bang") != base


def test_normalizers_keep_versions_and_mask_uuids() -> None:
    """Version segments survive; UUIDs and ULIDs become placeholders."""
    assert normalize_route("https://x.test/api/v2/items/42") == "/api/v2/items/:id"
    assert normalize_route("") == "/"
    message = "item 3f2b8c1e-4d5a-4b6c-8d7e-9f0a1b2c3d4e and 01M9CSXTNWK2VJ55AAFB50S7EE gone"
    assert normalize_message(message) == "item <id> and <id> gone"


def test_findings_need_steps_and_behaviour() -> None:
    """A finding without repro steps or expected behaviour is refused."""
    with pytest.raises(ValueError, match="step"):
        finding(steps=())
    with pytest.raises(ValueError, match="expected"):
        finding(expected=" ")
    with pytest.raises(ValueError, match="title"):
        finding(title="")


async def test_a_new_finding_is_filed_into_triage_with_its_evidence() -> None:
    """The ticket carries severity, steps, expected, actual, the marker and a screenshot."""
    tracker = InMemoryTracker(BOT, capabilities=frozenset())

    outcomes = await make_filer(tracker).file([finding()])

    assert len(outcomes) == 1
    outcome = outcomes[0]
    assert outcome.action is FilingAction.FILED
    assert outcome.screenshots_attached == 1
    issue = tracker.issues[outcome.issue]
    draft = tracker.drafts[0]
    assert draft.triage
    assert draft.labels == (QA_LABEL,)
    assert draft.priority is IssuePriority.HIGH
    assert issue.status.category is StatusCategory.TRIAGE
    assert issue.title == "Saving an issue crashes the page"
    assert "1. Log in as alice\n2. Open an issue\n3. Press Save" in issue.body
    assert "## Expected\n\nThe issue saves." in issue.body
    assert "## Actual\n\nThe page goes blank." in issue.body
    assert "`https://staging.example.test/issues/OMNI-12`" in issue.body
    assert "tab=activity" not in issue.body
    assert fingerprints_in(issue.body) == (outcome.fingerprint,)
    (upload,) = tracker.uploads[outcome.issue]
    assert upload.content_type == "image/png"
    assert upload.filename == f"{outcome.fingerprint}-1.png"


async def test_the_same_finding_twice_in_a_run_is_filed_once() -> None:
    """Duplicates within a run collapse into one ticket that counts them."""
    tracker = InMemoryTracker(BOT)

    outcomes = await make_filer(tracker).file([finding(), finding(route="/issues/OMNI-99")])

    assert len(outcomes) == 1
    assert outcomes[0].occurrences == 2
    assert len(tracker.drafts) == 1
    assert "**Occurrences this run:** 2" in tracker.issues[outcomes[0].issue].body


async def test_a_finding_seen_again_comments_on_its_open_ticket_once() -> None:
    """A second run comments on the open ticket instead of filing a duplicate."""
    tracker = InMemoryTracker(BOT)
    filer = make_filer(tracker)

    (first,) = await filer.file([finding()])
    (second,) = await filer.file([finding(account="bob")])

    assert second.action is FilingAction.COMMENTED
    assert second.issue == first.issue
    assert len(tracker.drafts) == 1
    (comment,) = tracker.comments[first.issue]
    assert "Seen again by exploratory QA, once in this run." in comment.body
    assert "`bob`" in comment.body
    assert first.fingerprint in comment.body


async def test_distinct_findings_are_filed_separately() -> None:
    """Different fingerprints get their own tickets."""
    tracker = InMemoryTracker(BOT)

    outcomes = await make_filer(tracker).file(
        [finding(), finding(error_class="RangeError", severity=Severity.CRITICAL)]
    )

    assert [outcome.action for outcome in outcomes] == [FilingAction.FILED] * 2
    assert len({outcome.issue for outcome in outcomes}) == 2
    assert tracker.drafts[1].priority is IssuePriority.URGENT


async def test_closed_or_other_team_tickets_do_not_absorb_a_finding() -> None:
    """Only open, labelled tickets of the filer's team are matched."""
    tracker = InMemoryTracker(BOT)
    marker = finding().fingerprint
    closed = Status("Done", StatusCategory.COMPLETED)
    todo = Status("Todo", StatusCategory.UNSTARTED)
    tracker.add_issue(Issue(IssueKey("OMNI-500"), "old", closed, f"`{marker}`", labels=(QA_LABEL,)))
    tracker.add_issue(Issue(IssueKey("CAR-1"), "car", todo, f"`{marker}`", labels=(QA_LABEL,)))
    tracker.add_issue(Issue(IssueKey("OMNI-501"), "unlabelled", todo, f"`{marker}`"))

    (outcome,) = await make_filer(tracker).file([finding()])

    assert outcome.action is FilingAction.FILED


async def test_an_unknown_team_is_a_key_error() -> None:
    """Filing into a team the tracker lacks fails loudly."""
    tracker = InMemoryTracker(BOT)
    tracker.teams = {"CAR"}

    with pytest.raises(KeyError):
        await make_filer(tracker).file([finding()])


async def test_an_empty_run_touches_nothing() -> None:
    """No findings, no tracker calls."""
    tracker = InMemoryTracker(BOT)

    assert await make_filer(tracker).file([]) == []
    assert tracker.drafts == []


async def test_secrets_are_redacted_from_tickets_and_comments() -> None:
    """Known secrets and token shapes never reach the tracker."""
    tracker = InMemoryTracker(BOT)
    filer = make_filer(tracker, Redactor([PASSWORD]))
    leaky = finding(
        title=f"Login echoes {PASSWORD}",
        actual=f"The page shows {PASSWORD} and {TOKEN_SHAPE}.",
    )

    (outcome,) = await filer.file([leaky])
    await filer.file([leaky])

    issue = tracker.issues[outcome.issue]
    published = [issue.title, issue.body, *(c.body for c in tracker.comments[outcome.issue])]
    for text in published:
        assert PASSWORD not in text
        assert TOKEN_SHAPE not in text
    assert REDACTED in issue.body


async def test_screenshots_of_secrets_or_bad_bytes_are_withheld() -> None:
    """The redactor withholds a page that showed a secret and bytes that are not a PNG."""
    tracker = InMemoryTracker(BOT)
    shots = (
        Screenshot(png(), page_text=f"Your password is {PASSWORD}"),
        Screenshot(png(), page_text=f"token {TOKEN_SHAPE}"),
        Screenshot(b"GIF89a not a png"),
        Screenshot(png()),
    )

    (outcome,) = await make_filer(tracker, Redactor([PASSWORD])).file([finding(screenshots=shots)])

    assert outcome.screenshots_attached == 1
    assert outcome.screenshots_withheld == 3
    assert [upload.filename for upload in tracker.uploads[outcome.issue]] == [
        f"{outcome.fingerprint}-4.png"
    ]


async def test_uploaded_screenshots_lose_their_metadata() -> None:
    """Text and EXIF chunks are stripped before upload; image chunks are kept intact."""
    tracker = InMemoryTracker(BOT)
    leaky = png(chunk(b"tEXt", b"Comment\x00alice@example.test"), chunk(b"eXIf", b"exif"))

    (outcome,) = await make_filer(tracker).file([finding(screenshots=(Screenshot(leaky),))])

    (upload,) = tracker.uploads[outcome.issue]
    assert upload.data == png()
    assert b"alice@example.test" not in upload.data


def test_malformed_pngs_are_refused() -> None:
    """Truncated, corrupted or headerless PNGs yield nothing."""
    good = png()
    assert strip_png_metadata(good) == good
    assert strip_png_metadata(good[:-4]) is None
    assert strip_png_metadata(good[:23] + bytes([good[23] ^ 0xFF]) + good[24:]) is None
    no_header = b"\x89PNG\r\n\x1a\n" + chunk(b"IDAT", b"x") + chunk(b"IEND", b"")
    assert strip_png_metadata(no_header) is None
    assert repr(Screenshot(good, page_text="secret")) == f"Screenshot({len(good)} bytes)"


async def test_the_filer_works_on_trackers_without_native_sessions() -> None:
    """Filing does not depend on agent-session capabilities."""
    options: tuple[frozenset[TrackerCapability], ...] = (frozenset(), frozenset(TrackerCapability))
    for capabilities in options:
        tracker = InMemoryTracker(BOT, capabilities=capabilities)
        (outcome,) = await make_filer(tracker).file([finding()])
        assert outcome.action is FilingAction.FILED


def located_finding(route: str, error_class: str, message: str) -> Finding:
    """Build a finding at a route with an error class and message."""
    return finding(route=route, error_class=error_class, message=message)


ROUTES = st.sampled_from(["/issues/1", "/issues/2", "/projects/9", "/settings", "/v2/teams/x"])
ERRORS = st.sampled_from(["TypeError", "RangeError", "http-500", ""])
MESSAGES = st.sampled_from(["boom at 1", "boom at 2", "bang", "Cannot read 'id'"])
FINDINGS = st.lists(
    st.builds(located_finding, ROUTES, ERRORS, MESSAGES),
    max_size=12,
)


@settings(max_examples=60, deadline=None)
@given(FINDINGS)
def test_grouping_partitions_a_run_by_fingerprint(findings: list[Finding]) -> None:
    """Every finding lands in exactly one group, and no fingerprint repeats."""
    groups = group_findings(findings)

    assert sum(group.occurrences for group in groups) == len(findings)
    assert len({group.fingerprint for group in groups}) == len(groups)
    assert {group.fingerprint for group in groups} == {item.fingerprint for item in findings}
    for group in groups:
        assert group.finding.fingerprint == group.fingerprint


@settings(max_examples=40, deadline=None)
@given(FINDINGS)
async def test_refiling_a_run_files_nothing_new(findings: list[Finding]) -> None:
    """Filing the same run twice files each fingerprint once, then only comments."""
    tracker = InMemoryTracker(BOT)
    filer = make_filer(tracker)

    first = await filer.file(findings)
    second = await filer.file(findings)

    assert all(outcome.action is FilingAction.FILED for outcome in first)
    assert all(outcome.action is FilingAction.COMMENTED for outcome in second)
    assert [outcome.issue for outcome in first] == [outcome.issue for outcome in second]
    assert len(tracker.drafts) == len(first)
