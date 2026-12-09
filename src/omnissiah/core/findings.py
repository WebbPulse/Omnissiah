"""Exploratory QA findings: deduplicated, redacted, and filed as tracker tickets.

An exploratory session reports each problem it hits as a `Finding`. `FindingFiler` turns a
run's findings into tickets in the scope's tracker through the `Tracker` port, so Linear
and Standupless are filed alike:

- Every finding has a fingerprint built from its route, error class and message, each
  normalized so that ids, numbers and hashes do not split one bug into many.
- Findings that share a fingerprint within a run are filed once, counted as occurrences.
- A ticket carries its fingerprint as a visible `qa-fp-<hex>` marker. When an open ticket
  in the team already carries a finding's marker, the filer comments the new occurrence
  on it instead of filing a duplicate.
- New tickets go into the team's triage queue with the `qa-exploratory` label, a priority
  taken from the finding's severity, repro steps, expected and actual behaviour, and the
  session's screenshots as attachments.

Everything published is redacted first: text through `redact_tokens` with the exact
secrets the process knows, and every screenshot through a `ScreenshotRedactor`, which may
withhold it. A screenshot never reaches a tracker without passing the redactor.
"""

from __future__ import annotations

import hashlib
import re
import struct
import zlib
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol
from urllib.parse import urlsplit

from omnissiah.core.models import FileUpload, IssueDraft, IssueKey, IssuePriority, Scope
from omnissiah.observability.redaction import redact_tokens

if TYPE_CHECKING:
    from collections.abc import Iterable

    from omnissiah.core.interfaces import Tracker
    from omnissiah.observability.redaction import Redactor

QA_LABEL: Final = "qa-exploratory"
FINGERPRINT_PREFIX: Final = "qa-fp-"
FINGERPRINT_LENGTH: Final = 16
MAX_TITLE_LENGTH: Final = 200
PNG_CONTENT_TYPE: Final = "image/png"
PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"
PNG_KEPT_CHUNKS: Final = frozenset(
    {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"sBIT", b"pHYs"}
)
ID_PLACEHOLDER: Final = ":id"

_MARKER: Final = re.compile(rf"\b{FINGERPRINT_PREFIX}([0-9a-f]{{{FINGERPRINT_LENGTH}}})\b")
_UUID: Final = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE
)
_ULID: Final = re.compile(r"\b(?=[0-9a-z]*\d)[0-9a-hjkmnp-tv-z]{26}\b", re.IGNORECASE)
_HEX: Final = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{8,}\b", re.IGNORECASE)
_NUMBER: Final = re.compile(r"\d+")
_WHITESPACE: Final = re.compile(r"\s+")
_VERSION_SEGMENT: Final = re.compile(r"^v\d+$")
_BACKTICKS: Final = re.compile(r"`+")


class Severity(StrEnum):
    """How badly a finding hurts a user, which sets its ticket's priority."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"

    @property
    def priority(self) -> IssuePriority:
        """The tracker priority a ticket for a finding of this severity gets."""
        return _PRIORITIES[self]


_PRIORITIES: Final = {
    Severity.CRITICAL: IssuePriority.URGENT,
    Severity.HIGH: IssuePriority.HIGH,
    Severity.MEDIUM: IssuePriority.MEDIUM,
    Severity.LOW: IssuePriority.LOW,
}


@dataclass(frozen=True, slots=True)
class Screenshot:
    """A PNG screenshot an exploratory session took as evidence.

    Attributes:
        data: The PNG's bytes.
        page_text: The text the page showed when the screenshot was taken, such as its
            accessibility snapshot, which the redactor checks for secrets.
    """

    data: bytes
    page_text: str = ""

    def __repr__(self) -> str:
        """Describe the screenshot without its bytes or page text.

        Returns:
            The screenshot's size.
        """
        return f"Screenshot({len(self.data)} bytes)"


@dataclass(frozen=True, slots=True)
class Finding:
    """One problem an exploratory session found.

    Attributes:
        title: A one-line summary of the problem.
        route: The URL or path where it happened.
        error_class: The kind of failure, such as `TypeError` or `http-500`, or an empty
            string for a problem with no error, such as a layout bug.
        message: The error message or the observed symptom.
        severity: How badly it hurts a user.
        steps: The steps that reproduce it, in order.
        expected: What should have happened.
        actual: What happened instead.
        account: The charter account the session was logged in as, or None.
        screenshots: The screenshots taken as evidence.
    """

    title: str
    route: str
    error_class: str
    message: str
    severity: Severity
    steps: tuple[str, ...]
    expected: str
    actual: str
    account: str | None = None
    screenshots: tuple[Screenshot, ...] = ()

    def __post_init__(self) -> None:
        """Validate the finding.

        Raises:
            ValueError: If the title, route, expected or actual behaviour is blank, or
                there are no steps.
        """
        if not self.title.strip() or not self.route.strip():
            msg = "a finding needs a title and a route"
            raise ValueError(msg)
        if not self.steps or any(not step.strip() for step in self.steps):
            msg = "a finding needs at least one non-blank reproduction step"
            raise ValueError(msg)
        if not self.expected.strip() or not self.actual.strip():
            msg = "a finding needs its expected and actual behaviour"
            raise ValueError(msg)

    @property
    def fingerprint(self) -> str:
        """The finding's identity across sessions, from its route, error and message."""
        return fingerprint(self.route, self.error_class, self.message)


@dataclass(frozen=True, slots=True)
class FindingGroup:
    """The findings of one run that share a fingerprint.

    Attributes:
        fingerprint: The shared fingerprint.
        finding: The first finding reported with it, whose details are filed.
        occurrences: How many findings of the run carried it.
    """

    fingerprint: str
    finding: Finding
    occurrences: int


class FilingAction(StrEnum):
    """What the filer did for one fingerprint."""

    FILED = "filed"
    COMMENTED = "commented"


@dataclass(frozen=True, slots=True)
class FilingOutcome:
    """The ticket a group of findings landed on.

    Attributes:
        fingerprint: The group's fingerprint.
        issue: The ticket filed or commented on.
        action: Whether a ticket was filed or an open one was commented on.
        occurrences: How many findings of the run the group held.
        screenshots_attached: How many screenshots were uploaded to the ticket.
        screenshots_withheld: How many screenshots the redactor withheld.
    """

    fingerprint: str
    issue: IssueKey
    action: FilingAction
    occurrences: int
    screenshots_attached: int = 0
    screenshots_withheld: int = 0


class ScreenshotRedactor(Protocol):
    """Cleans a screenshot before it is published, or withholds it."""

    def redact(self, screenshot: Screenshot) -> Screenshot | None:
        """Clean one screenshot.

        Args:
            screenshot: The screenshot as the session took it.

        Returns:
            The screenshot safe to publish, or None to withhold it.
        """
        ...


class PngScreenshotRedactor:
    """Strips a PNG's metadata and withholds any screenshot of a page that showed a secret.

    Pixels are not inspected. A screenshot is withheld whole when the text its page
    showed holds an exact secret the process registered or a distinctive token shape, so
    a session must pass each screenshot's page text along with it. Text, EXIF and ICC
    chunks are dropped from every PNG kept, since a capture tool can write a URL or a
    username there. Bytes that are not a well-formed PNG are withheld.
    """

    def __init__(self, known: Redactor | None = None) -> None:
        """Create a redactor.

        Args:
            known: The exact secrets the process holds, such as the QA accounts'
                passwords, or None to check token shapes only.
        """
        self._known = known

    def redact(self, screenshot: Screenshot) -> Screenshot | None:
        """Clean one screenshot.

        Args:
            screenshot: The screenshot as the session took it.

        Returns:
            The screenshot with its metadata stripped, or None when its page showed a
            secret or its bytes are not a PNG.
        """
        page_text = screenshot.page_text
        if page_text and redact_tokens(page_text, self._known) != page_text:
            return None
        stripped = strip_png_metadata(screenshot.data)
        if stripped is None:
            return None
        return replace(screenshot, data=stripped)


def strip_png_metadata(data: bytes) -> bytes | None:
    """Rebuild a PNG from its image chunks only.

    Args:
        data: The PNG's bytes.

    Returns:
        The PNG without text, EXIF, ICC or any other ancillary chunk that is not needed
        to render it, or None when the bytes are not a well-formed PNG.
    """
    if not data.startswith(PNG_SIGNATURE):
        return None
    kept = [PNG_SIGNATURE]
    offset = len(PNG_SIGNATURE)
    first = True
    while offset + 12 <= len(data):
        (length,) = struct.unpack_from(">I", data, offset)
        end = offset + 12 + length
        if end > len(data):
            return None
        chunk_type = data[offset + 4 : offset + 8]
        body = data[offset + 8 : offset + 8 + length]
        (crc,) = struct.unpack_from(">I", data, offset + 8 + length)
        if zlib.crc32(chunk_type + body) != crc or (first and chunk_type != b"IHDR"):
            return None
        first = False
        if chunk_type in PNG_KEPT_CHUNKS:
            kept.append(data[offset:end])
        offset = end
        if chunk_type == b"IEND":
            return b"".join(kept)
    return None


def normalize_route(route: str) -> str:
    """Reduce a URL or path to the route it exercises.

    Args:
        route: A URL or a path.

    Returns:
        The lowercased path without scheme, host, query or fragment, with each segment
        that holds a digit, other than a `v2` style version, replaced by `:id`.
    """
    path = urlsplit(route.strip()).path.lower()
    segments = [
        ID_PLACEHOLDER
        if any(char.isdigit() for char in segment) and not _VERSION_SEGMENT.match(segment)
        else segment
        for segment in path.split("/")
        if segment
    ]
    return "/" + "/".join(segments)


def normalize_message(message: str) -> str:
    """Reduce an error message to the part that names the bug.

    Args:
        message: The error message or symptom.

    Returns:
        The lowercased message with UUIDs and ULIDs replaced by `<id>`, hex strings by
        `<hex>`, numbers by `<n>`, and whitespace collapsed.
    """
    text = _UUID.sub("<id>", message.lower())
    text = _ULID.sub("<id>", text)
    text = _HEX.sub("<hex>", text)
    text = _NUMBER.sub("<n>", text)
    return _WHITESPACE.sub(" ", text).strip()


def fingerprint(route: str, error_class: str, message: str) -> str:
    """Compute a finding's fingerprint.

    Args:
        route: The URL or path where it happened.
        error_class: The kind of failure.
        message: The error message or symptom.

    Returns:
        A `qa-fp-` marker followed by 16 hex digits, equal for two findings whose
        normalized route, error class and normalized message match.
    """
    material = "\n".join(
        (normalize_route(route), error_class.strip().lower(), normalize_message(message))
    )
    digest = hashlib.sha256(material.encode()).hexdigest()[:FINGERPRINT_LENGTH]
    return f"{FINGERPRINT_PREFIX}{digest}"


def fingerprints_in(text: str) -> tuple[str, ...]:
    """Find the fingerprint markers a ticket's text carries.

    Args:
        text: A ticket's body.

    Returns:
        Each marker, in order of appearance.
    """
    return tuple(f"{FINGERPRINT_PREFIX}{digest}" for digest in _MARKER.findall(text))


def group_findings(findings: Iterable[Finding]) -> list[FindingGroup]:
    """Deduplicate a run's findings by fingerprint.

    Args:
        findings: The run's findings, in the order they were reported.

    Returns:
        One group per fingerprint, in order of first appearance, holding the first
        finding reported with it.
    """
    firsts: dict[str, Finding] = {}
    counts: dict[str, int] = {}
    for finding in findings:
        key = finding.fingerprint
        firsts.setdefault(key, finding)
        counts[key] = counts.get(key, 0) + 1
    return [FindingGroup(key, firsts[key], counts[key]) for key in firsts]


class FindingFiler:
    """Files a run's findings into one team of a tracker, one ticket per fingerprint."""

    def __init__(  # noqa: PLR0913
        self,
        tracker: Tracker,
        team_key: str,
        *,
        redactor: ScreenshotRedactor,
        known: Redactor | None = None,
        label: str = QA_LABEL,
        project_id: str | None = None,
    ) -> None:
        """Create a filer.

        Args:
            tracker: The scope's tracker, Linear or Standupless.
            team_key: The key prefix of the team whose triage receives the tickets.
            redactor: Cleans or withholds every screenshot before it is uploaded.
            known: The exact secrets to mask in every text published, or None.
            label: The label every ticket carries, and that open tickets are matched by.
            project_id: The project to file tickets into, or None.
        """
        self._tracker = tracker
        self._team_key = team_key
        self._redactor = redactor
        self._known = known
        self._label = label
        self._project_id = project_id

    async def file(self, findings: Iterable[Finding]) -> list[FilingOutcome]:
        """File a run's findings.

        Args:
            findings: The run's findings, in the order they were reported.

        Returns:
            One outcome per distinct fingerprint, in order of first appearance.

        Raises:
            KeyError: If the tracker has no team with the filer's team key.
        """
        groups = group_findings(findings)
        if not groups:
            return []
        open_tickets = await self._open_tickets()
        outcomes: list[FilingOutcome] = []
        for group in groups:
            existing = open_tickets.get(group.fingerprint)
            if existing is None:
                outcome = await self._file_new(group)
                open_tickets[group.fingerprint] = outcome.issue
            else:
                await self._tracker.comment(existing, self._scrub(occurrence_comment(group)))
                outcome = FilingOutcome(
                    group.fingerprint, existing, FilingAction.COMMENTED, group.occurrences
                )
            outcomes.append(outcome)
        return outcomes

    async def _open_tickets(self) -> dict[str, IssueKey]:
        """Map each fingerprint an open labelled ticket of the team carries to it.

        Returns:
            The lowest-keyed open ticket for each fingerprint.
        """
        scope = Scope(team_keys=frozenset({self._team_key}), labels=frozenset({self._label}))
        tickets: dict[str, IssueKey] = {}
        for issue in await self._tracker.list_scope(scope):
            for marker in fingerprints_in(issue.body):
                tickets.setdefault(marker, issue.key)
        return tickets

    async def _file_new(self, group: FindingGroup) -> FilingOutcome:
        """File a ticket for a fingerprint no open ticket carries, with its screenshots.

        Args:
            group: The findings to file.

        Returns:
            The outcome, counting the screenshots attached and withheld.
        """
        finding = group.finding
        draft = IssueDraft(
            team_key=self._team_key,
            title=self._scrub(_title(finding)),
            body=self._scrub(ticket_body(group)),
            labels=(self._label,),
            priority=finding.severity.priority,
            triage=True,
            project_id=self._project_id,
        )
        issue = await self._tracker.create_issue(draft)
        attached = 0
        for index, screenshot in enumerate(finding.screenshots, start=1):
            cleaned = self._redactor.redact(screenshot)
            if cleaned is None:
                continue
            filename = f"{group.fingerprint}-{index}.png"
            await self._tracker.upload_attachment(
                issue.key, FileUpload(filename, PNG_CONTENT_TYPE, cleaned.data)
            )
            attached += 1
        return FilingOutcome(
            group.fingerprint,
            issue.key,
            FilingAction.FILED,
            group.occurrences,
            screenshots_attached=attached,
            screenshots_withheld=len(finding.screenshots) - attached,
        )

    def _scrub(self, text: str) -> str:
        """Mask the known secrets and token shapes in text about to be published.

        Args:
            text: A title, body or comment.

        Returns:
            The text, redacted.
        """
        return redact_tokens(text, self._known)


def ticket_body(group: FindingGroup) -> str:
    """Render the description of a new ticket for a group of findings.

    Args:
        group: The findings to describe.

    Returns:
        The description as Markdown, ending with the group's fingerprint marker.
    """
    finding = group.finding
    lines = [
        f"**Severity:** {finding.severity.value}",
        f"**Route:** {_code(_display_route(finding.route))}",
    ]
    if finding.error_class.strip():
        lines.append(f"**Error:** {_code(finding.error_class.strip())}")
    if finding.account:
        lines.append(f"**Account:** {_code(finding.account)}")
    if group.occurrences > 1:
        lines.append(f"**Occurrences this run:** {group.occurrences}")
    lines += [
        "",
        "## Steps to reproduce",
        "",
        *(f"{number}. {step.strip()}" for number, step in enumerate(finding.steps, start=1)),
        "",
        "## Expected",
        "",
        finding.expected.strip(),
        "",
        "## Actual",
        "",
        finding.actual.strip(),
    ]
    if finding.message.strip():
        lines += ["", "## Message", "", _fenced(finding.message.strip())]
    lines += ["", "---", f"Filed by Omnissiah exploratory QA. Fingerprint: `{group.fingerprint}`"]
    return "\n".join(lines)


def occurrence_comment(group: FindingGroup) -> str:
    """Render the comment that records a new occurrence on an open ticket.

    Args:
        group: The findings that recurred.

    Returns:
        The comment as Markdown, ending with the group's fingerprint marker.
    """
    finding = group.finding
    times = "once" if group.occurrences == 1 else f"{group.occurrences} times"
    lines = [
        f"Seen again by exploratory QA, {times} in this run.",
        "",
        f"**Route:** {_code(_display_route(finding.route))}",
    ]
    if finding.account:
        lines.append(f"**Account:** {_code(finding.account)}")
    lines += [
        "",
        "**Steps:**",
        "",
        *(f"{number}. {step.strip()}" for number, step in enumerate(finding.steps, start=1)),
        "",
        f"**Actual:** {finding.actual.strip()}",
        "",
        f"Fingerprint: `{group.fingerprint}`",
    ]
    return "\n".join(lines)


def _title(finding: Finding) -> str:
    """Build a ticket title from a finding.

    Args:
        finding: The finding.

    Returns:
        The finding's title on one line, cut to `MAX_TITLE_LENGTH` characters.
    """
    title = _WHITESPACE.sub(" ", finding.title).strip()
    if len(title) <= MAX_TITLE_LENGTH:
        return title
    return title[: MAX_TITLE_LENGTH - 1].rstrip() + "…"


def _display_route(route: str) -> str:
    """Show a route without its query or fragment, which may carry tokens.

    Args:
        route: The URL or path.

    Returns:
        The URL's scheme, host and path, or the path alone.
    """
    parts = urlsplit(route.strip())
    if parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}{parts.path}"
    return parts.path or route.strip()


def _code(text: str) -> str:
    """Render text as inline code, whatever backticks it holds.

    Args:
        text: The text.

    Returns:
        The text wrapped in a backtick run longer than any inside it.
    """
    longest = max((len(run) for run in _BACKTICKS.findall(text)), default=0)
    fence = "`" * (longest + 1)
    return f"{fence} {text} {fence}" if longest else f"{fence}{text}{fence}"


def _fenced(text: str) -> str:
    """Render text as a code block, whatever backticks it holds.

    Args:
        text: The text.

    Returns:
        The text inside a fence longer than any backtick run within it.
    """
    longest = max((len(run) for run in _BACKTICKS.findall(text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"
