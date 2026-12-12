"""Tests for workspace and area operating rules: config, ordering, size cap, cache and prompt."""

from dataclasses import dataclass, field
from datetime import timedelta

import pytest

from omnissiah.core.manifest import Manifest, parse_manifest
from omnissiah.core.ownership import OwnershipConfig, OwnershipError, parse_ownership
from omnissiah.core.prompt import PromptRole, PromptVersion, build_prompt, build_sme_prompt
from omnissiah.core.rules import (
    NO_RULES_VERSION,
    RULES_AGENT,
    RULES_AUDIT_TOOL,
    OperatingRules,
    RuleLayer,
    RuleSource,
    RuleSourceError,
    RuleSourceKind,
    RuleSourceTooLargeError,
    RulesResolver,
    operating_rules,
    rule_sources,
    text_version,
)
from tests.fakes import InMemoryAuditSink, ManualClock

pytestmark = [pytest.mark.anyio]

CONFIG = """
version: 1
owner: alice
rules:
  max_bytes: 64
  cache_seconds: 30
  workspace:
    - file: /etc/omnissiah/house-rules.txt
      title: House rules
    - url: https://rules.example.com/workspace.txt
  gotchas:
    - document: doc-gotchas
      project: proj-ops
areas:
  - id: platform
    teams: [PLAT]
    rules:
      - file: ~/platform-rules.txt
  - id: product
    teams: [PROD]
    rules:
      - url: https://rules.example.com/product.txt
"""

MANIFEST = """\
version: 1
scopes:
  - id: modules
    tracker: {kind: team, id: PLAT}
    repos:
      - repo: example/modules
        paths: ["**"]
    checks: []
    autonomy: propose
    model: claude-opus-5-5
"""


@dataclass
class FakeReader:
    """A rule reader over a mapping from source location to text, counting reads.

    Attributes:
        texts: The text of each source, by location.
        reads: How many times each location was read.
        failing: Locations that fail to read.
    """

    texts: dict[str, str]
    reads: dict[str, int] = field(default_factory=dict[str, int])
    failing: set[str] = field(default_factory=set[str])

    async def read(self, source: RuleSource, max_bytes: int) -> str:
        """Read one source from the mapping.

        Args:
            source: The source.
            max_bytes: The cap, ignored: the resolver checks it.

        Returns:
            Its text.

        Raises:
            RuleSourceError: If the source is set to fail.
        """
        del max_bytes
        self.reads[source.location] = self.reads.get(source.location, 0) + 1
        if source.location in self.failing:
            msg = f"{source.location} is down"
            raise RuleSourceError(msg)
        return self.texts[source.location]


TEXTS = {
    "/etc/omnissiah/house-rules.txt": "Branch from staging.",
    "https://rules.example.com/workspace.txt": "Never print secrets.",
    "doc-gotchas": "The API host 403s.",
    "~/platform-rules.txt": "Pin modules.",
    "https://rules.example.com/product.txt": "Ship the app.",
}


def _config() -> OwnershipConfig:
    """Parse the test config."""
    return parse_ownership(CONFIG)


def _resolver(
    reader: FakeReader,
    clock: ManualClock,
    config: OwnershipConfig | None = None,
    audit: InMemoryAuditSink | None = None,
) -> RulesResolver:
    """Build a resolver over a fixed config."""
    current = _config() if config is None else config

    async def load() -> OwnershipConfig:
        """Return the config in force."""
        return current

    return operating_rules(load, reader, clock=clock, manifest=_manifest(), audit=audit)


def test_config_names_workspace_area_and_gotcha_sources() -> None:
    """The schema accepts files, HTTPS URLs and tracker documents at each layer."""
    config = _config()
    assert config.rules.max_bytes == 64
    assert config.rules.workspace[0] == RuleSource(
        RuleSourceKind.FILE, "/etc/omnissiah/house-rules.txt", title="House rules"
    )
    assert config.rules.gotchas[0] == RuleSource(RuleSourceKind.DOCUMENT, "doc-gotchas", "proj-ops")
    assert config.areas[0].rules[0].kind is RuleSourceKind.FILE


@pytest.mark.parametrize(
    "source",
    [
        "{file: relative/path.txt}",
        "{url: http://insecure.example.com/rules}",
        "{document: doc-1}",
        "{file: /a, url: https://b.example.com}",
    ],
)
def test_config_refuses_ambiguous_or_untrusted_sources(source: str) -> None:
    """Relative paths, plain HTTP, documents without a project and mixed sources fail."""
    with pytest.raises(OwnershipError):
        parse_ownership(f"version: 1\nowner: alice\nrules:\n  workspace: [{source}]\n")


def test_sources_are_ordered_workspace_then_area_then_gotchas() -> None:
    """An SME reads the workspace rules, then its own area's rules, then the gotchas."""
    layers = rule_sources(_config(), ["modules--python-lib"], _manifest())
    assert [(layer, source.location) for layer, source in layers] == [
        (RuleLayer.WORKSPACE, "/etc/omnissiah/house-rules.txt"),
        (RuleLayer.WORKSPACE, "https://rules.example.com/workspace.txt"),
        (RuleLayer.AREA, "~/platform-rules.txt"),
        (RuleLayer.GOTCHAS, "doc-gotchas"),
    ]


def test_an_sme_outside_every_area_reads_only_workspace_rules_and_gotchas() -> None:
    """Area rules reach only the SMEs of that area."""
    layers = rule_sources(_config(), ["elsewhere"], _manifest())
    assert RuleLayer.AREA not in {layer for layer, _ in layers}


def test_no_config_means_no_rules() -> None:
    """Without an ownership config there are no sources."""
    assert rule_sources(None, ["modules"], _manifest()) == ()


async def test_resolver_reads_every_source_in_order() -> None:
    """The resolver returns each source's text in prompt order."""
    rules = await _resolver(FakeReader(dict(TEXTS)), ManualClock())(["modules"])
    assert [section.text for section in rules.sections] == [
        "Branch from staging.",
        "Never print secrets.",
        "Pin modules.",
        "The API host 403s.",
    ]
    assert rules.version != NO_RULES_VERSION


async def test_an_oversized_source_is_refused_not_truncated() -> None:
    """A source over the cap fails the read with the size and the cap named."""
    texts = dict(TEXTS)
    texts["doc-gotchas"] = "x" * 65
    with pytest.raises(RuleSourceTooLargeError, match="65 bytes, over the cap of 64"):
        await _resolver(FakeReader(texts), ManualClock())(["modules"])


async def test_an_edit_applies_on_the_first_wake_after_the_cache_expires() -> None:
    """A source is cached for cache_seconds, then read again without a restart."""
    reader = FakeReader(dict(TEXTS))
    clock = ManualClock()
    resolve = _resolver(reader, clock)
    await resolve(["modules"])
    reader.texts["/etc/omnissiah/house-rules.txt"] = "Branch from main."
    cached = await resolve(["modules"])
    assert cached.sections[0].text == "Branch from staging."
    assert reader.reads["/etc/omnissiah/house-rules.txt"] == 1
    clock.advance(timedelta(seconds=30))
    fresh = await resolve(["modules"])
    assert fresh.sections[0].text == "Branch from main."
    assert fresh.version != cached.version


async def test_a_zero_cache_reads_every_wake() -> None:
    """With cache_seconds 0 every wake reads every source."""
    reader = FakeReader(dict(TEXTS))
    config = parse_ownership(CONFIG.replace("cache_seconds: 30", "cache_seconds: 0"))
    resolve = _resolver(reader, ManualClock(), config)
    await resolve(["modules"])
    await resolve(["modules"])
    assert reader.reads["doc-gotchas"] == 2


async def test_an_unreadable_source_falls_back_to_its_last_good_copy() -> None:
    """A source that fails after a good read keeps serving that read."""
    reader = FakeReader(dict(TEXTS))
    clock = ManualClock()
    resolve = _resolver(reader, clock)
    await resolve(["modules"])
    reader.failing.add("doc-gotchas")
    clock.advance(timedelta(minutes=5))
    rules = await resolve(["modules"])
    assert rules.layer(RuleLayer.GOTCHAS)[0].text == "The API host 403s."


async def test_an_unreadable_source_never_read_fails_the_turn() -> None:
    """With no good copy the read fails, so no turn runs without its rules."""
    reader = FakeReader(dict(TEXTS), failing={"doc-gotchas"})
    with pytest.raises(RuleSourceError, match="down"):
        await _resolver(reader, ManualClock())(["modules"])


async def test_config_changes_apply_on_the_next_wake() -> None:
    """The config is read on every wake, so a new source applies at once."""
    configs: list[OwnershipConfig | None] = [None]

    async def load() -> OwnershipConfig | None:
        """Return the config in force."""
        return configs[-1]

    resolve = operating_rules(
        load, FakeReader(dict(TEXTS)), clock=ManualClock(), manifest=_manifest()
    )
    assert (await resolve(["modules"])).sections == ()
    configs.append(_config())
    assert len((await resolve(["modules"])).sections) == 4


def _manifest() -> Manifest:
    """Parse the test manifest."""
    return parse_manifest(MANIFEST)


async def _rules() -> OperatingRules:
    """Read the test rules for the modules scope."""
    return await _resolver(FakeReader(dict(TEXTS)), ManualClock())(["modules"])


async def test_prompt_carries_workspace_rules_ahead_of_the_directive() -> None:
    """Workspace, area and gotcha sections come in order, all before the directive."""
    prompt = build_sme_prompt(_manifest(), "modules", directive="Ship it.", rules=await _rules())
    positions = [
        prompt.index(marker)
        for marker in (
            "# Workspace operating rules",
            "## House rules",
            "Branch from staging.",
            "Never print secrets.",
            "# Area operating rules",
            "Pin modules.",
            "# Operational gotchas",
            "The API host 403s.",
            "# Directive",
            "Ship it.",
        )
    ]
    assert positions == sorted(positions)


async def test_build_prompt_passes_rules_to_sme_roles() -> None:
    """The role dispatcher renders the rules for an SME."""
    prompt = build_prompt(_manifest(), "modules", PromptRole.PROJECT_SME, rules=await _rules())
    assert "# Workspace operating rules" in prompt


def test_prompt_without_rules_is_unchanged() -> None:
    """No rules, or an empty set, renders exactly the prompt without them."""
    manifest = _manifest()
    plain = build_sme_prompt(manifest, "modules")
    assert build_sme_prompt(manifest, "modules", rules=OperatingRules()) == plain
    assert "operating rules" not in plain


async def test_a_version_before_rules_cannot_drop_them() -> None:
    """A published version without rule sections refuses rules rather than drop them."""
    with pytest.raises(ValueError, match="no operating rules sections"):
        build_sme_prompt(_manifest(), "modules", PromptVersion.V2, rules=await _rules())


async def test_each_changed_version_of_a_source_is_audited_once() -> None:
    """A first load and each change record a version; an unchanged re-read does not."""
    reader = FakeReader(dict(TEXTS))
    clock = ManualClock()
    audit = InMemoryAuditSink()
    config = parse_ownership(CONFIG.replace("cache_seconds: 30", "cache_seconds: 0"))
    resolve = _resolver(reader, clock, config, audit)
    await resolve(["modules"])
    assert len(audit.events) == len(rule_sources(config, ["modules"], _manifest()))
    audit.events.clear()
    await resolve(["modules"])
    assert audit.events == []
    reader.texts["doc-gotchas"] = "The API host now answers."
    await resolve(["modules"])
    [event] = audit.events
    assert event.agent_id == RULES_AGENT
    assert event.tool == RULES_AUDIT_TOOL
    assert event.target == "tracker document doc-gotchas in proj-ops"
    assert event.detail == f"loaded document version {text_version('The API host now answers.')}"
