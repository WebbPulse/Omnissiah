"""Tests for the local ownership config store: versions, audit, revert and refusals."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from omnissiah.cli import app
from omnissiah.core.manifest import (
    Autonomy,
    Manifest,
    Model,
    RepoRule,
    Scope,
    TrackerScope,
    TrackerScopeKind,
)
from omnissiah.core.models import AuditOutcome
from omnissiah.core.ownership import OwnershipError, Principal, PrincipalKind, WriteRefusedError
from omnissiah.core.rules import RuleSource, operating_rules
from omnissiah.local.ownership_store import (
    AUDIT_TOOL,
    DATABASE_NAME,
    MIGRATION_AUTHOR,
    OwnershipConflictError,
    OwnershipVersion,
    SqliteOwnershipStore,
    stored_config_problems,
)
from tests.fakes import InMemoryAuditSink, ManualClock

pytestmark = [pytest.mark.anyio, pytest.mark.component]

AT = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
FIRST = """
version: 1
owner: alice
writers: [bob]
areas:
  - id: platform
    teams: [PLAT]
tools:
  profiles:
    forge:
      binaries: [gh]
  scopes:
    modules: forge
"""
SECOND = FIRST.replace("teams: [PLAT]", "teams: [PLAT, INFRA]")
ALICE = Principal("alice", PrincipalKind.PERSON)
BOB = Principal("bob", PrincipalKind.PERSON)


def _store(tmp_path: Path, audit: InMemoryAuditSink | None = None) -> SqliteOwnershipStore:
    """Open a store with a fixed clock."""
    return SqliteOwnershipStore(tmp_path, audit, clock=lambda: AT)


class _StaleStore(SqliteOwnershipStore):
    """A store that read the config in force before another writer stored a version."""

    async def current_version(self) -> OwnershipVersion | None:
        """Report no config, as a writer that read before the first write would."""
        return None


def _manifest(*scope_ids: str) -> Manifest:
    """Build a manifest holding one project scope per id."""
    return Manifest(
        version=1,
        scopes=tuple(
            Scope(
                id=scope_id,
                tracker=TrackerScope(TrackerScopeKind.PROJECT, f"proj-{scope_id}"),
                repos=(RepoRule(repo="example/x", paths=("**",)),),
                checks=(),
                autonomy=Autonomy.PROPOSE,
                model=Model.OPUS,
            )
            for scope_id in scope_ids
        ),
    )


async def test_an_empty_store_has_no_config(tmp_path: Path) -> None:
    """An empty store has no config."""
    store = _store(tmp_path)
    assert await store.current() is None
    assert await store.history() == []


async def test_every_write_records_who_when_before_and_after(tmp_path: Path) -> None:
    """Every write records who when before and after."""
    audit = InMemoryAuditSink()
    store = _store(tmp_path, audit)
    await store.write(FIRST, ALICE)
    second = await store.write(SECOND, BOB)
    assert second.version == 2
    assert second.author == BOB
    assert second.written_at == AT
    assert second.before == FIRST
    assert second.text == SECOND
    current = await store.current()
    assert current is not None
    assert current.area_of_team("INFRA") is not None
    assert [(event.tool, event.agent_id, event.outcome) for event in audit.events] == [
        (AUDIT_TOOL, "alice", AuditOutcome.DONE),
        (AUDIT_TOOL, "bob", AuditOutcome.DONE),
    ]
    assert audit.events[1].target == "ownership config v2"


async def test_a_bad_change_can_be_reverted_to_a_previous_version(tmp_path: Path) -> None:
    """A bad change can be reverted to a previous version."""
    store = _store(tmp_path)
    await store.write(FIRST, ALICE)
    await store.write(SECOND, BOB)
    restored = await store.revert(1, ALICE)
    assert restored.version == 3
    assert restored.restores == 1
    assert restored.before == SECOND
    current = await store.current()
    assert current is not None
    assert current.area_of_team("INFRA") is None
    assert [version.version for version in await store.history()] == [1, 2, 3]


async def test_reverting_an_unknown_version_raises(tmp_path: Path) -> None:
    """Reverting an unknown version raises."""
    store = _store(tmp_path)
    await store.write(FIRST, ALICE)
    with pytest.raises(KeyError):
        await store.revert(9, ALICE)


async def test_an_sme_write_is_refused_audited_and_not_stored(tmp_path: Path) -> None:
    """An SME write is refused audited and not stored."""
    audit = InMemoryAuditSink()
    store = _store(tmp_path, audit)
    await store.write(FIRST, ALICE)
    sme = Principal("project-PLAT", PrincipalKind.AGENT)
    with pytest.raises(WriteRefusedError):
        await store.write(SECOND, sme)
    with pytest.raises(WriteRefusedError):
        await store.revert(1, sme)
    assert len(await store.history()) == 1
    assert [event.outcome for event in audit.events[1:]] == [
        AuditOutcome.DENIED,
        AuditOutcome.DENIED,
    ]


async def test_an_invalid_config_is_refused_and_not_stored(tmp_path: Path) -> None:
    """An invalid config is refused and not stored."""
    store = _store(tmp_path)
    with pytest.raises(OwnershipError):
        await store.write("version: 1\nowner: alice\nareas: [{}]\n", ALICE)
    assert await store.history() == []


async def test_versions_survive_reopening_the_store(tmp_path: Path) -> None:
    """Versions survive reopening the store."""
    store = _store(tmp_path)
    await store.write(FIRST, ALICE)
    store.close()
    reopened = _store(tmp_path)
    latest = await reopened.current_version()
    assert latest is not None
    assert latest.author == ALICE


def test_cli_sets_shows_lists_and_reverts(tmp_path: Path) -> None:
    """CLI sets shows lists and reverts."""
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(
        "version: 1\nscopes:\n  - id: modules\n    tracker: {kind: project, id: P}\n"
        "    repos: [{repo: example/modules, paths: ['**']}]\n    checks: []\n"
        "    model: claude-opus-5-5\n",
        encoding="utf-8",
    )
    config = tmp_path / "config.toml"
    config.write_text(
        f'manifest = "{manifest}"\ndata_dir = "{tmp_path / "data"}"\n\n'
        '[tracker]\nkind = "linear"\n',
        encoding="utf-8",
    )
    first = tmp_path / "first.yaml"
    first.write_text(FIRST, encoding="utf-8")
    second = tmp_path / "second.yaml"
    second.write_text(SECOND, encoding="utf-8")
    runner = CliRunner()
    base = ["ownership"]
    options = ["--config", str(config)]
    assert runner.invoke(app, [*base, "set", str(first), *options, "--as", "alice"]).exit_code == 0
    assert runner.invoke(app, [*base, "set", str(second), *options, "--as", "bob"]).exit_code == 0
    refused = runner.invoke(app, [*base, "set", str(first), *options, "--as", "mallory"])
    assert refused.exit_code == 1
    reverted = runner.invoke(app, [*base, "revert", "1", *options, "--as", "alice"])
    assert reverted.exit_code == 0
    assert "restores v1" in reverted.output
    history = runner.invoke(app, [*base, "history", *options])
    assert [line.split()[0] for line in history.output.splitlines()] == ["v1", "v2", "v3"]
    shown = runner.invoke(app, [*base, "show", *options])
    assert shown.output == FIRST


async def test_a_concurrent_write_fails_with_an_audited_conflict(tmp_path: Path) -> None:
    """A writer that lost the race gets a typed, audited conflict and stores nothing."""
    audit = InMemoryAuditSink()
    first = _store(tmp_path)
    late = _StaleStore(tmp_path, audit, clock=lambda: AT)
    await first.write(FIRST, ALICE)

    with pytest.raises(OwnershipConflictError) as raised:
        await late.write(SECOND, ALICE)

    assert raised.value.version == 1
    assert [version.text for version in await first.history()] == [FIRST]
    assert [(event.outcome, event.target) for event in audit.events] == [
        (AuditOutcome.DENIED, "ownership config")
    ]
    assert audit.events[0].detail == str(raised.value)


async def test_the_stored_config_is_checked_against_the_manifest(tmp_path: Path) -> None:
    """The stored config is checked against the manifest, and an empty store passes."""
    assert stored_config_problems(tmp_path, _manifest("other")) == []
    await _store(tmp_path).write(FIRST, ALICE)

    problems = stored_config_problems(tmp_path, _manifest("other"))

    assert problems == [
        "ownership config: tools.scopes.modules: 'modules' is not a scope in the manifest"
    ]
    assert stored_config_problems(tmp_path, _manifest("modules")) == []


LEGACY = FIRST.replace(
    "    teams: [PLAT]\n", "    teams: [PLAT]\n    scopes: [modules]\n    default_scope: modules\n"
)


async def _store_legacy(tmp_path: Path) -> None:
    """Store a config as it was written before area scopes were removed."""
    store = _store(tmp_path)
    try:
        await store.write(FIRST, ALICE)
    finally:
        store.close()
    with closing(sqlite3.connect(tmp_path / DATABASE_NAME)) as connection, connection:
        connection.execute("UPDATE ownership_versions SET document = ?", (LEGACY,))


async def test_a_stored_config_with_removed_keys_is_checked_without_them(tmp_path: Path) -> None:
    """A config stored before area scopes were removed is checked as if they were gone."""
    await _store_legacy(tmp_path)

    assert stored_config_problems(tmp_path, _manifest("modules")) == []
    assert stored_config_problems(tmp_path, _manifest("other")) == [
        "ownership config: tools.scopes.modules: 'modules' is not a scope in the manifest"
    ]


async def test_a_stored_config_with_removed_keys_is_read_and_migrated(tmp_path: Path) -> None:
    """The legacy version is read without its removed keys and migrated to the next version."""
    await _store_legacy(tmp_path)
    audit = InMemoryAuditSink()
    store = _store(tmp_path, audit)
    try:
        legacy = await store.current()
        migrated = await store.migrate()
        history = await store.history()
        again = await store.migrate()
        current = await store.current()
    finally:
        store.close()

    assert migrated is not None
    assert migrated.version == 2
    assert migrated.author == MIGRATION_AUTHOR
    assert migrated.before == LEGACY
    assert "scopes: [modules]" not in migrated.text
    assert "default_scope" not in migrated.text
    assert [version.text for version in history] == [LEGACY, migrated.text]
    assert again is None
    assert legacy == current
    assert current is not None
    assert current.areas[0].teams == ("PLAT",)
    (event,) = audit.events
    assert event.outcome is AuditOutcome.DONE
    assert event.target == "ownership config v2"
    assert event.detail == "migrated off areas[0].scopes, areas[0].default_scope"


async def test_a_current_config_is_not_migrated(tmp_path: Path) -> None:
    """A config with no removed keys, or no config at all, stores nothing."""
    store = _store(tmp_path)
    try:
        assert await store.migrate() is None
        await store.write(FIRST, ALICE)
        assert await store.migrate() is None
        assert len(await store.history()) == 1
    finally:
        store.close()


async def test_a_person_may_write_over_an_unmigrated_legacy_version(tmp_path: Path) -> None:
    """A write is checked against the legacy version read without its removed keys."""
    await _store_legacy(tmp_path)
    store = _store(tmp_path)
    try:
        stored = await store.write(SECOND, BOB)
    finally:
        store.close()

    assert stored.version == 2
    assert stored.before == LEGACY


async def test_reverting_to_a_legacy_version_restores_it_migrated(tmp_path: Path) -> None:
    """A version stored before keys were removed is restored without them."""
    await _store_legacy(tmp_path)
    store = _store(tmp_path)
    try:
        await store.write(SECOND, ALICE)
        restored = await store.revert(1, ALICE)
        current = await store.current()
    finally:
        store.close()

    assert restored.version == 3
    assert restored.restores == 1
    assert "scopes: [modules]" not in restored.text
    assert "default_scope" not in restored.text
    assert current is not None
    assert current.areas[0].teams == ("PLAT",)


class _TextReader:
    """A rule reader that returns each source's location as its text."""

    async def read(self, source: RuleSource, max_bytes: int) -> str:
        """Return the location.

        Args:
            source: The source.
            max_bytes: The cap, ignored.

        Returns:
            The source's location.
        """
        del max_bytes
        return source.location


def _team_manifest() -> Manifest:
    """Build a manifest with one team scope reporting to PLAT."""
    return Manifest(
        version=1,
        scopes=(
            Scope(
                id="modules",
                tracker=TrackerScope(TrackerScopeKind.TEAM, "PLAT"),
                repos=(RepoRule(repo="example/x", paths=("**",)),),
                checks=(),
                autonomy=Autonomy.PROPOSE,
                model=Model.OPUS,
            ),
        ),
    )


async def test_operating_rules_follow_the_live_version_from_a_legacy_one(tmp_path: Path) -> None:
    """Rules resolve from a legacy stored version and pick up the next write at once."""
    with_rules = LEGACY.replace(
        "    teams: [PLAT]\n", "    teams: [PLAT]\n    rules:\n      - file: /rules/old.txt\n"
    )
    await _store_legacy(tmp_path)
    with closing(sqlite3.connect(tmp_path / DATABASE_NAME)) as connection, connection:
        connection.execute("UPDATE ownership_versions SET document = ?", (with_rules,))
    store = _store(tmp_path)
    try:
        resolve = operating_rules(
            store.current, _TextReader(), clock=ManualClock(), manifest=_team_manifest()
        )
        before = await resolve(["modules"])
        await store.write(
            FIRST.replace(
                "    teams: [PLAT]\n",
                "    teams: [PLAT]\n    rules:\n      - file: /rules/new.txt\n",
            ),
            ALICE,
        )
        after = await resolve(["modules"])
    finally:
        store.close()

    assert [section.text for section in before.sections] == ["/rules/old.txt"]
    assert [section.text for section in after.sections] == ["/rules/new.txt"]
