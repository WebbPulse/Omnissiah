"""Workspace and area operating rules, read from configured sources at every wake.

The ownership config names where an operator keeps the house rules every SME follows:
workspace rules for all SMEs, area rules for the SMEs of one area, and operational
gotchas. Each source is a local file, a URL the operator controls, or a tracker
document. The rules are layered into an SME's system prompt in that order (workspace,
then area, then gotchas), ahead of its scope's standing directive.

Sources are read when a turn starts, through a short cache, so an edit takes effect at
the first wake after the cache expires and needs no restart. A source over the size cap
is refused, never truncated. A source that cannot be read falls back to the last good
copy read in this process; with none, the turn fails rather than run without its rules.

The rules are trusted as the operator's because only the config's owner or a designated
writer names their sources, and an SME can never write the config. A file source under a
directory an agent can write is refused by the reader. A tracker document's editors are
trusted like the operator: anyone who can edit it can change every SME's rules, so name
only documents whose editors the operator trusts. Every time a source's text changes,
its new version is recorded in the audit trail. Nothing in them lifts
the rules the prompt sets after them: autonomy, scope paths and required checks bind.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

from omnissiah.core.models import AgentId, AuditEvent, AuditOutcome

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from datetime import datetime

    from omnissiah.core.interfaces import AuditSink
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.ownership import OwnershipConfig

logger = logging.getLogger(__name__)

DEFAULT_MAX_BYTES: Final = 32 * 1024
DEFAULT_CACHE_SECONDS: Final = 30
VERSION_HASH_LENGTH: Final = 12
NO_RULES_VERSION: Final = "none"
RULES_AGENT: Final = AgentId("rules")
RULES_AUDIT_TOOL: Final = "operating_rules"


class RuleSourceKind(StrEnum):
    """Where a rule source is read from.

    Attributes:
        FILE: A file on the machine Omnissiah runs on, by absolute or home-relative path.
        URL: An HTTPS URL the operator controls.
        DOCUMENT: A document attached to a tracker project or initiative.
    """

    FILE = "file"
    URL = "url"
    DOCUMENT = "document"


class RuleLayer(StrEnum):
    """Which layer of operating rules a source belongs to, in prompt order.

    Attributes:
        WORKSPACE: Rules for every SME.
        AREA: Rules for the SMEs of one area.
        GOTCHAS: Operational gotchas, the memory-equivalent notes.
    """

    WORKSPACE = "workspace"
    AREA = "area"
    GOTCHAS = "gotchas"


@dataclass(frozen=True, slots=True)
class RuleSource:
    """One configured source of operating rules.

    Attributes:
        kind: Where it is read from.
        location: The file path, the URL, or the tracker document id.
        project: For a tracker document, the project or initiative it is attached to.
        title: A heading for its text in the prompt, or an empty string.
    """

    kind: RuleSourceKind
    location: str
    project: str = ""
    title: str = ""

    @property
    def label(self) -> str:
        """Name the source in messages and in the prompt."""
        if self.title:
            return self.title
        if self.kind is RuleSourceKind.DOCUMENT:
            return f"tracker document {self.location} in {self.project}"
        return f"{self.kind.value} {self.location}"


@dataclass(frozen=True, slots=True)
class RuleSettings:
    """The workspace-level rule settings of an ownership config.

    Attributes:
        workspace: The sources every SME reads.
        gotchas: The operational gotchas every SME reads.
        max_bytes: The largest a source may be, in UTF-8 bytes.
        cache_seconds: How long a read stays fresh; 0 reads every source on every wake.
    """

    workspace: tuple[RuleSource, ...] = ()
    gotchas: tuple[RuleSource, ...] = ()
    max_bytes: int = DEFAULT_MAX_BYTES
    cache_seconds: int = DEFAULT_CACHE_SECONDS


@dataclass(frozen=True, slots=True)
class RuleText:
    """The text read from one source.

    Attributes:
        layer: The layer it belongs to.
        source: Where it was read from.
        text: Its text, whole.
    """

    layer: RuleLayer
    source: RuleSource
    text: str


@dataclass(frozen=True, slots=True)
class OperatingRules:
    """The operating rules one SME's turn runs under, in prompt order.

    Attributes:
        sections: The text of each source, workspace first, then area, then gotchas.
    """

    sections: tuple[RuleText, ...] = ()

    @property
    def version(self) -> str:
        """Identify this set of rules: a hash of every source and text, or `none`."""
        if not self.sections:
            return NO_RULES_VERSION
        digest = hashlib.sha256()
        for section in self.sections:
            digest.update(f"{section.layer}\0{section.source.label}\0{section.text}\0".encode())
        return digest.hexdigest()[:VERSION_HASH_LENGTH]

    def layer(self, layer: RuleLayer) -> tuple[RuleText, ...]:
        """Select the sections of one layer.

        Args:
            layer: The layer.

        Returns:
            Its sections, in configured order.
        """
        return tuple(section for section in self.sections if section.layer is layer)


class RuleSourceError(Exception):
    """A rule source could not be used: unreadable, missing or over the size cap."""


class RuleSourceTooLargeError(RuleSourceError):
    """A rule source is over the size cap, so it is refused rather than truncated."""


class RuleReader(Protocol):
    """Reads one rule source's text."""

    async def read(self, source: RuleSource, max_bytes: int) -> str:
        """Read a source whole.

        Args:
            source: The source.
            max_bytes: The cap; a reader may stop reading once it is passed.

        Returns:
            The source's text.

        Raises:
            RuleSourceError: If it cannot be read or is over the cap.
        """
        ...


type RulesResolver = Callable[[Sequence[str]], Awaitable[OperatingRules]]
type RuleLoadHook = Callable[[RuleSource, str], Awaitable[None]]


def text_version(text: str) -> str:
    """Identify one source's text by a short hash.

    Args:
        text: The text.

    Returns:
        The first hex digits of its SHA-256.
    """
    return hashlib.sha256(text.encode()).hexdigest()[:VERSION_HASH_LENGTH]


def rule_load_audit_event(source: RuleSource, text: str, at: datetime) -> AuditEvent:
    """Describe a newly loaded version of a source for the audit trail.

    Args:
        source: The source.
        text: The text loaded.
        at: When it was loaded, timezone-aware.

    Returns:
        A read-only event whose target names the source and whose detail is its version.
    """
    return AuditEvent(
        agent_id=RULES_AGENT,
        tool=RULES_AUDIT_TOOL,
        outcome=AuditOutcome.DONE,
        at=at,
        target=source.label,
        detail=f"loaded {source.kind.value} version {text_version(text)}",
    )


def check_size(source: RuleSource, text: str, max_bytes: int) -> str:
    """Refuse a source's text when it is over the cap, rather than truncate it.

    Args:
        source: The source the text was read from.
        text: The text.
        max_bytes: The cap, in UTF-8 bytes.

    Returns:
        The text, unchanged.

    Raises:
        RuleSourceTooLargeError: If the text is over the cap.
    """
    size = len(text.encode())
    if size > max_bytes:
        msg = (
            f"rule source {source.label} is {size} bytes, over the cap of {max_bytes}; "
            "shorten it or raise rules.max_bytes, it is never truncated"
        )
        raise RuleSourceTooLargeError(msg)
    return text


def rule_sources(
    config: OwnershipConfig | None, scope_ids: Sequence[str], manifest: Manifest
) -> tuple[tuple[RuleLayer, RuleSource], ...]:
    """List the sources an SME reads, in prompt order.

    Args:
        config: The ownership config in force, or None if none was written.
        scope_ids: The SME's manifest scope ids.
        manifest: The scope manifest, so each scope's area is found through its team.

    Returns:
        The workspace sources, then those of every area that one of the scopes works,
        then the gotchas.
    """
    if config is None:
        return ()
    worked = {
        area.id
        for area in (config.area_of_scope(scope_id, manifest) for scope_id in scope_ids)
        if area is not None
    }
    area_sources = tuple(
        (RuleLayer.AREA, source)
        for area in config.areas
        if area.id in worked
        for source in area.rules
    )
    return (
        *((RuleLayer.WORKSPACE, source) for source in config.rules.workspace),
        *area_sources,
        *((RuleLayer.GOTCHAS, source) for source in config.rules.gotchas),
    )


@dataclass(slots=True)
class _Cached:
    """One source's last good read.

    Attributes:
        text: The text read.
        read_at: When it was read.
        max_bytes: The cap it was read under.
    """

    text: str
    read_at: datetime
    max_bytes: int


@dataclass(slots=True)
class RuleCache:
    """Reads rule sources through a time-bounded cache, keeping the last good copy.

    Attributes:
        reader: Reads a source.
        clock: Returns the current, timezone-aware time.
        on_load: Called with each source and its text when a read finds text that differs
            from the last good copy, or the first time it is read.
        entries: The last good read of each source.
    """

    reader: RuleReader
    clock: Callable[[], datetime]
    on_load: RuleLoadHook | None = None
    entries: dict[RuleSource, _Cached] = field(default_factory=dict[RuleSource, _Cached])

    async def read(self, source: RuleSource, settings: RuleSettings) -> str:
        """Read one source, from the cache while it is fresh.

        Args:
            source: The source.
            settings: The cap and cache lifetime in force.

        Returns:
            The source's text.

        Raises:
            RuleSourceError: If the source is over the cap, or cannot be read and no
                earlier read of it succeeded.
        """
        now = self.clock()
        cached = self.entries.get(source)
        fresh = timedelta(seconds=settings.cache_seconds)
        if (
            cached is not None
            and cached.max_bytes == settings.max_bytes
            and now - cached.read_at < fresh
        ):
            return cached.text
        try:
            text = check_size(
                source, await self.reader.read(source, settings.max_bytes), settings.max_bytes
            )
        except RuleSourceTooLargeError:
            raise
        except RuleSourceError as error:
            if cached is None:
                raise
            logger.warning("using the last good copy of %s: %s", source.label, error)
            return check_size(source, cached.text, settings.max_bytes)
        self.entries[source] = _Cached(text, now, settings.max_bytes)
        if self.on_load is not None and (cached is None or cached.text != text):
            await self.on_load(source, text)
        return text


def operating_rules(
    config: Callable[[], Awaitable[OwnershipConfig | None]],
    reader: RuleReader,
    *,
    clock: Callable[[], datetime],
    manifest: Manifest,
    audit: AuditSink | None = None,
) -> RulesResolver:
    """Resolve each SME's operating rules when its turn starts.

    Args:
        config: Reads the ownership config in force, afresh on every call.
        reader: Reads one rule source.
        clock: Returns the current, timezone-aware time.
        manifest: The scope manifest, so each scope's area is found through its team.
        audit: Where each newly loaded version of a source is recorded, or None.

    Returns:
        A resolver from an SME's scope ids to its operating rules.
    """

    async def record(source: RuleSource, text: str) -> None:
        """Record a newly loaded version of a source.

        Args:
            source: The source.
            text: Its text.
        """
        if audit is not None:
            await audit.record(rule_load_audit_event(source, text, clock()))

    cache = RuleCache(reader, clock, record)

    async def resolve(scope_ids: Sequence[str]) -> OperatingRules:
        """Read one SME's rules.

        Args:
            scope_ids: The SME's manifest scope ids.

        Returns:
            Its rules, in prompt order.
        """
        current = await config()
        if current is None:
            return OperatingRules()
        sections = [
            RuleText(layer, source, await cache.read(source, current.rules))
            for layer, source in rule_sources(current, scope_ids, manifest)
        ]
        return OperatingRules(tuple(sections))

    return resolve
