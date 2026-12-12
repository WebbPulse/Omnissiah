"""Each scope's standing directive, read from its tracker project or initiative every turn.

The directive is the section headed `Agent directive` in the long-form description of the
project or initiative an SME reports to. Everything under that heading, up to the next
heading of the same or a higher level, is the directive; the rest of the description is
for humans. Only ATX headings (`#` to `######`) count, and headings inside fenced code
blocks are ignored.

The directive is the scope owner's instructions only when its last author is a human
member of the workspace. A directive last edited by an app, an agent or an unknown author
is not rendered, and the manifest's `description` is used in its place, as it is when the
tracker has no directive at all. Each read is recorded in the audit trail with the version
used, so the activity log shows which directive every turn ran under.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import UTC
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from omnissiah.core.manifest import TrackerScopeKind
from omnissiah.core.models import AuditEvent, AuditOutcome, Directive

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import datetime

    from omnissiah.core.interfaces import AuditSink, Tracker
    from omnissiah.core.manifest import TrackerScope
    from omnissiah.core.models import AgentId

logger = logging.getLogger(__name__)

DIRECTIVE_HEADING: Final = "Agent directive"
DIRECTIVE_AUDIT_TOOL: Final = "scope_directive"
VERSION_HASH_LENGTH: Final = 12
UNTRACKED_KINDS: Final = frozenset(
    {TrackerScopeKind.ADHOC, TrackerScopeKind.TEAM, TrackerScopeKind.WORKSPACE}
)
UNTRUSTED_AUTHOR: Final = "the directive's last author is not a human member of the workspace"

_ATX_HEADING: Final = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_CLOSING_HASHES: Final = re.compile(r"(?:^|[ \t]+)#+$")
_FENCE: Final = re.compile(r"^ {0,3}(`{3,}|~{3,})")


class DirectiveSource(StrEnum):
    """Where the directive a turn ran under came from.

    Attributes:
        TRACKER: The `Agent directive` section of the tracker project or initiative.
        MANIFEST: The scope's `description` in the manifest, the fallback.
        NONE: Neither: the prompt carries no directive.
    """

    TRACKER = "tracker"
    MANIFEST = "manifest"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class EffectiveDirective:
    """The directive an SME's turn runs under, and what the tracker held.

    Attributes:
        source: Where the text came from.
        text: The directive's text, or an empty string when the source is NONE.
        version: The tracker directive's version, or `manifest` or `none`.
        tracker: The directive the tracker holds, used or not, or None if it holds none.
        rejected: Why the tracker's directive was not used, or an empty string.
    """

    source: DirectiveSource
    text: str
    version: str
    tracker: Directive | None = None
    rejected: str = ""

    @property
    def edit_url(self) -> str:
        """Where a person edits the tracker directive, or an empty string if unknown."""
        return "" if self.tracker is None else self.tracker.url


type DirectiveResolver = Callable[[AgentId, TrackerScope, str], Awaitable[EffectiveDirective]]


def _heading(line: str) -> tuple[int, str] | None:
    """Parse an ATX heading line.

    Args:
        line: One line of Markdown.

    Returns:
        The heading's level and its text without closing hashes, or None if the line is
        not a heading.
    """
    match = _ATX_HEADING.match(line)
    if match is None:
        return None
    title = _CLOSING_HASHES.sub("", match.group(2) or "")
    return len(match.group(1)), title.strip()


def _section_lines(description: str) -> list[str] | None:
    """Collect the lines of the `Agent directive` section.

    Args:
        description: The Markdown description.

    Returns:
        The lines between the heading and the next heading of the same or a higher
        level, or None if there is no such heading.
    """
    fence: str | None = None
    level: int | None = None
    lines: list[str] = []
    for line in description.splitlines():
        opened = _FENCE.match(line)
        if fence is not None:
            if opened is not None and opened.group(1)[0] == fence[0]:
                fence = None if len(opened.group(1)) >= len(fence) else fence
        elif opened is not None:
            fence = opened.group(1)
        else:
            heading = _heading(line)
            if heading is not None and level is not None and heading[0] <= level:
                return lines
            if heading is not None and level is None:
                if heading[1].casefold() == DIRECTIVE_HEADING.casefold():
                    level = heading[0]
                continue
        if level is not None:
            lines.append(line)
    return None if level is None else lines


def extract_directive(description: str | None) -> str | None:
    """Extract the `Agent directive` section from a project or initiative description.

    The heading matches at any level, ignoring case. The section runs to the next heading
    of the same or a higher level, or to the end of the description.

    Args:
        description: The description, as Markdown, or None if there is none.

    Returns:
        The section's text without its heading and surrounding blank lines, or None if
        there is no such section or it is empty.
    """
    if not description:
        return None
    lines = _section_lines(description)
    if lines is None:
        return None
    return "\n".join(lines).strip() or None


def directive_version(text: str, updated_at: datetime) -> str:
    """Name one directive text at one edit.

    Args:
        text: The directive's text.
        updated_at: When the description was last edited, timezone-aware.

    Returns:
        The text's truncated SHA-256 and the edit time in UTC, as `<hash>@<iso time>`.
    """
    digest = hashlib.sha256(text.encode()).hexdigest()[:VERSION_HASH_LENGTH]
    return f"{digest}@{updated_at.astimezone(UTC).isoformat()}"


def directive_from_description(
    description: str | None,
    *,
    updated_at: datetime,
    author_ids: tuple[str, ...],
    author_is_human: bool,
    url: str = "",
) -> Directive | None:
    """Build a tracker's directive from a project's or initiative's description.

    Args:
        description: The description, as Markdown, or None if there is none.
        updated_at: When the description was last edited, timezone-aware.
        author_ids: Whose edits made it, or empty if the tracker cannot say.
        author_is_human: Whether every one of them is a human member of the workspace.
        url: Where a person edits it in the tracker.

    Returns:
        The directive, or None if the description has no non-empty `Agent directive`
        section.
    """
    text = extract_directive(description)
    if text is None:
        return None
    return Directive(
        text=text,
        version=directive_version(text, updated_at),
        updated_at=updated_at,
        author_ids=author_ids,
        author_is_human=author_is_human and bool(author_ids),
        url=url,
    )


def resolve_directive(directive: Directive | None, fallback: str) -> EffectiveDirective:
    """Choose the directive a turn runs under.

    Args:
        directive: The tracker's directive, or None if it holds none.
        fallback: The manifest's description for the scope, or an empty string.

    Returns:
        The tracker's directive when a human member of the workspace last wrote it;
        otherwise the manifest's description, or no directive at all.
    """
    if directive is not None and directive.author_is_human:
        return EffectiveDirective(
            DirectiveSource.TRACKER, directive.text, directive.version, directive
        )
    rejected = "" if directive is None else UNTRUSTED_AUTHOR
    if fallback:
        return EffectiveDirective(
            DirectiveSource.MANIFEST, fallback, DirectiveSource.MANIFEST.value, directive, rejected
        )
    return EffectiveDirective(
        DirectiveSource.NONE, "", DirectiveSource.NONE.value, directive, rejected
    )


async def read_directive(
    tracker: Tracker, scope: TrackerScope, fallback: str
) -> EffectiveDirective:
    """Read a scope's directive from its tracker and choose what a turn runs under.

    The ad-hoc and workspace scopes have no tracker project or initiative, so they never
    read one: the workspace hub runs under its manifest description. A
    tracker directive that is not used is logged with the reason.

    Args:
        tracker: The tracker the scope reports to.
        scope: The tracker project or initiative.
        fallback: The manifest's description for the scope, or an empty string.

    Returns:
        The effective directive.
    """
    directive = None if scope.kind in UNTRACKED_KINDS else await tracker.scope_directive(scope)
    effective = resolve_directive(directive, fallback)
    if effective.rejected:
        logger.warning(
            "not using the directive on %s %s: %s; using %s",
            scope.kind.value,
            scope.id,
            effective.rejected,
            effective.source.value,
            extra={"directive_version": effective.version},
        )
    return effective


def directive_audit_event(
    agent_id: AgentId, scope: TrackerScope, effective: EffectiveDirective, at: datetime
) -> AuditEvent:
    """Describe one directive read for the audit trail.

    Args:
        agent_id: The SME whose turn read it.
        scope: The tracker project or initiative it was read from.
        effective: The directive the turn runs under.
        at: When it was read, timezone-aware.

    Returns:
        A read-only event whose target is the directive version and whose detail names
        the scope, the source and any reason the tracker directive was not used.
    """
    detail = f"{scope.kind.value} {scope.id}: {effective.source.value}"
    if effective.rejected:
        detail = f"{detail} ({effective.rejected})"
    return AuditEvent(
        agent_id=agent_id,
        tool=DIRECTIVE_AUDIT_TOOL,
        outcome=AuditOutcome.DONE,
        at=at,
        target=effective.version,
        detail=detail,
    )


def tracker_directives(
    tracker: Tracker, *, clock: Callable[[], datetime], audit: AuditSink | None = None
) -> DirectiveResolver:
    """Read each turn's directive from the tracker and record the version used.

    Args:
        tracker: The tracker the SMEs report to.
        clock: Returns the current, timezone-aware time.
        audit: Where each read is recorded, or None to record nothing.

    Returns:
        A resolver from an SME, its tracker scope and its manifest fallback to the
        effective directive.
    """

    async def resolve(agent_id: AgentId, scope: TrackerScope, fallback: str) -> EffectiveDirective:
        """Read one SME's directive and record it.

        Args:
            agent_id: The SME.
            scope: The tracker project or initiative it reports to.
            fallback: The manifest's description for its scope.

        Returns:
            The effective directive.
        """
        effective = await read_directive(tracker, scope, fallback)
        if audit is not None:
            await audit.record(directive_audit_event(agent_id, scope, effective, clock()))
        return effective

    return resolve
