"""Tests for the scheduled registry sync the router runs for each org."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.adapters.linear.tracker import LinearTracker
from omnissiah.adapters.standupless import StanduplessTracker
from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.registry_store import DynamoRegistry
from omnissiah.cloud.router import entrypoint
from omnissiah.cloud.router.entrypoint import registry_syncer
from omnissiah.cloud.router.issues import TrackerIssuesSource, TrackerUnavailableError
from omnissiah.cloud.router.registry_sync import (
    RegistrySyncer,
    RegistrySyncError,
    is_registry_sync,
    manifest_key,
    org_manifest,
    tracker_opener,
)
from omnissiah.cloud.router.routing import RoutingTable, encode_table
from omnissiah.core.manifest import ManifestError, parse_manifest
from omnissiah.core.models import Actor, ActorKind, AgentId
from omnissiah.core.registry import (
    ADHOC_AGENT_ID,
    SmeStatus,
    TrackerProject,
    TrackerScopeState,
)
from omnissiah.observability.redaction import Redactor
from tests.dynamodb_fakes import FakeDynamoDB
from tests.fakes import InMemoryTracker
from tests.ingress.support import FakeSsm
from tests.router.support import FakeS3

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from omnissiah.core.interfaces import Tracker
    from omnissiah.core.manifest import Manifest

pytestmark = [pytest.mark.anyio, pytest.mark.component]

ORG: Final = "org-1"
OTHER_ORG: Final = "org-2"
BUCKET: Final = "omnissiah-config"
TABLE: Final = "omnissiah-registry"
WORKSPACE: Final = "ws1"
STANDUPLESS_SECRET: Final = "/omnissiah/trackers/standupless"  # noqa: S105
LINEAR_SECRET: Final = "/omnissiah/trackers/linear"  # noqa: S105
CORE: Final = AgentId("project-OMNI")
WEB: Final = AgentId("project-WEB")
BOT: Final = Actor("app-1", "omnissiah", ActorKind.APP)
MANIFEST: Final = """\
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
"""


@dataclass
class FakeTables:
    """Each org's routing table, as the router reads them.

    Attributes:
        tables: The table of each org that has one.
    """

    tables: dict[str, RoutingTable] = field(default_factory=dict[str, RoutingTable])

    def table(self, org_id: str) -> RoutingTable | None:
        """Read an org's routing table.

        Args:
            org_id: The org.

        Returns:
            The table, or None when the org has none.
        """
        return self.tables.get(org_id)


def tracker_with(*projects: TrackerProject) -> InMemoryTracker:
    """Build a tracker holding some projects.

    Args:
        *projects: The projects.

    Returns:
        The tracker.
    """
    tracker = InMemoryTracker(BOT)
    for project in projects:
        tracker.add_project(project)
    return tracker


@dataclass
class World:
    """The fake AWS and trackers a sync runs against.

    Attributes:
        dynamodb: The registry table.
        trackers: Each org's tracker.
        manifests: Each org's manifest text.
        opened: The routing table each tracker was opened for, in order.
    """

    dynamodb: FakeDynamoDB = field(default_factory=FakeDynamoDB)
    trackers: dict[str, InMemoryTracker] = field(default_factory=dict[str, InMemoryTracker])
    manifests: dict[str, str] = field(default_factory=dict[str, str])
    opened: list[RoutingTable | None] = field(default_factory=list[RoutingTable | None])

    def registry(self, org_id: str = ORG) -> DynamoRegistry:
        """Open an org's registry.

        Args:
            org_id: The org.

        Returns:
            The registry.
        """
        return DynamoRegistry(self.dynamodb, TABLE, org_id=org_id)

    def manifest(self, org_id: str) -> Manifest:
        """Parse an org's manifest.

        Args:
            org_id: The org.

        Returns:
            The manifest.
        """
        return parse_manifest(self.manifests[org_id], source=org_id)

    def syncer(self, tables: FakeTables | None = None) -> RegistrySyncer:
        """Build a syncer over the fakes, each org reading its own tracker.

        Args:
            tables: The routing tables, or None for none.

        Returns:
            The syncer.
        """
        routing = tables or FakeTables()
        by_table = {id(table): org for org, table in routing.tables.items()}

        @asynccontextmanager
        async def open_tracker(table: RoutingTable | None) -> AsyncGenerator[Tracker]:
            """Hand out the tracker of the org whose table this is.

            Args:
                table: The org's routing table.

            Yields:
                The tracker.
            """
            self.opened.append(table)
            assert table is not None
            yield self.trackers[by_table[id(table)]]

        return RegistrySyncer(
            tables=routing,
            manifests=self.manifest,
            registries=self.registry,
            trackers=open_tracker,
        )


def deployed(*org_ids: str) -> tuple[World, FakeTables]:
    """Deploy orgs with one open project each, OMNI named by the manifest.

    Args:
        *org_ids: The orgs.

    Returns:
        The world and the orgs' routing tables.
    """
    world = World()
    tables = FakeTables()
    for org_id in org_ids:
        world.manifests[org_id] = MANIFEST
        world.trackers[org_id] = tracker_with(
            TrackerProject("OMNI", "Omnissiah"), TrackerProject("WEB", "Site")
        )
        tables.tables[org_id] = RoutingTable(standupless_workspace_id=WORKSPACE)
    return world, tables


def test_only_the_schedules_event_is_a_registry_sync() -> None:
    """The schedule's event is recognised; SQS batches and other events are not."""
    assert is_registry_sync({"omnissiah": "registry-sync"})
    assert not is_registry_sync({"Records": []})
    assert not is_registry_sync({"omnissiah": "something-else"})


async def test_a_sync_registers_every_open_project_and_the_adhoc_sme() -> None:
    """The manifest's scope is dormant, an unnamed project paused, and ad-hoc exists."""
    world, tables = deployed(ORG)

    report = await world.syncer(tables).sync([ORG])

    smes = {sme.agent_id: sme for sme in await world.registry().list_smes()}
    assert set(smes) == {CORE, WEB, ADHOC_AGENT_ID}
    assert smes[CORE].status is SmeStatus.DORMANT
    assert smes[CORE].scope_ids == ("omnissiah",)
    assert smes[WEB].status is SmeStatus.PAUSED
    assert report == {"synced": {ORG: 3}}
    assert world.opened == [tables.tables[ORG]]


async def test_a_second_sync_changes_nothing() -> None:
    """A sync over an unchanged tracker and manifest applies no change."""
    world, tables = deployed(ORG)
    syncer = world.syncer(tables)
    await syncer.sync([ORG])
    puts = world.dynamodb.puts

    report = await syncer.sync([ORG])

    assert report == {"synced": {ORG: 0}}
    assert world.dynamodb.puts == puts


async def test_a_closed_project_is_retired_and_an_operator_pause_is_kept() -> None:
    """The sync retires a closed project's SME and leaves an operator's pause alone."""
    world, tables = deployed(ORG)
    syncer = world.syncer(tables)
    await syncer.sync([ORG])
    await world.registry().set_status(CORE, SmeStatus.PAUSED)
    world.trackers[ORG].add_project(TrackerProject("WEB", "Site", TrackerScopeState.CLOSED))

    await syncer.sync([ORG])

    registry = world.registry()
    assert (await registry.get(WEB)).status is SmeStatus.RETIRED
    assert (await registry.get(CORE)).status is SmeStatus.PAUSED


async def test_each_org_syncs_into_its_own_partition() -> None:
    """Two orgs' syncs never see each other's SMEs."""
    world, tables = deployed(ORG, OTHER_ORG)
    world.trackers[OTHER_ORG] = tracker_with(TrackerProject("OMNI", "Omnissiah"))

    await world.syncer(tables).sync([OTHER_ORG, ORG])

    other = {sme.agent_id for sme in await world.registry(OTHER_ORG).list_smes()}
    assert other == {CORE, ADHOC_AGENT_ID}
    assert WEB in {sme.agent_id for sme in await world.registry(ORG).list_smes()}


async def test_one_failing_org_does_not_stop_the_others() -> None:
    """Every other org syncs, then the failure is raised naming the org."""
    world, tables = deployed(ORG, OTHER_ORG)
    world.manifests[ORG] = "version: [not, a, manifest]"

    with pytest.raises(RegistrySyncError, match=ORG):
        await world.syncer(tables).sync([ORG, OTHER_ORG])

    assert await world.registry(ORG).list_smes() == []
    assert CORE in {sme.agent_id for sme in await world.registry(OTHER_ORG).list_smes()}


def test_the_manifest_is_read_from_the_orgs_key() -> None:
    """The manifest lives at orgs/<org>/manifest.yaml in the config bucket."""
    s3 = FakeS3({(BUCKET, manifest_key(ORG)): MANIFEST.encode()})

    manifest = org_manifest(s3, BUCKET, ORG)

    assert manifest_key(ORG) == "orgs/org-1/manifest.yaml"
    assert [scope.id for scope in manifest.scopes] == ["omnissiah"]


def test_a_missing_or_invalid_manifest_fails() -> None:
    """A read failure is a store error and a bad manifest a manifest error."""
    with pytest.raises(StoreError, match="AwsError"):
        org_manifest(FakeS3(), BUCKET, ORG)
    bad = FakeS3({(BUCKET, manifest_key(ORG)): b"version: 1\nscopes: nope\n"})
    with pytest.raises(ManifestError):
        org_manifest(bad, BUCKET, ORG)


def source(*, standupless: bool = True, linear: bool = True) -> TrackerIssuesSource:
    """Build the router's tracker credentials over fake parameters.

    Args:
        standupless: Whether it holds a Standupless key.
        linear: Whether it holds a Linear API key.

    Returns:
        The source.
    """
    return TrackerIssuesSource(
        ssm=FakeSsm(
            {
                STANDUPLESS_SECRET: "sk-standupless-key",
                LINEAR_SECRET: json.dumps({"api_key": "lin_api_key"}),
            }
        ),
        redactor=Redactor(),
        standupless_secret=STANDUPLESS_SECRET if standupless else "",
        linear_secret=LINEAR_SECRET if linear else "",
    )


async def test_an_org_with_a_standupless_workspace_syncs_from_standupless() -> None:
    """The routing table's workspace picks Standupless over Linear."""
    table = RoutingTable(standupless_workspace_id=WORKSPACE)

    async with tracker_opener(source())(table) as tracker:
        assert isinstance(tracker, StanduplessTracker)


@pytest.mark.parametrize(
    "table", [None, RoutingTable(), RoutingTable(standupless_workspace_id=WORKSPACE)]
)
async def test_an_org_without_standupless_syncs_from_linear(table: RoutingTable | None) -> None:
    """Without a workspace, or without a Standupless key, the org syncs from Linear."""
    holds_standupless = table is None or table.standupless_workspace_id is None

    async with tracker_opener(source(standupless=holds_standupless))(table) as tracker:
        assert isinstance(tracker, LinearTracker)


@pytest.mark.parametrize("held", [None, source(standupless=True, linear=False)])
async def test_an_org_with_no_usable_tracker_is_unavailable(
    held: TrackerIssuesSource | None,
) -> None:
    """No credential, or Standupless without a workspace, cannot sync."""
    with pytest.raises(TrackerUnavailableError):
        async with tracker_opener(held)(RoutingTable()):
            pass


async def test_the_router_wires_the_sync_from_its_environment() -> None:
    """The listed orgs sync from the config bucket into the registry table."""
    s3 = FakeS3(
        {
            (BUCKET, manifest_key(ORG)): MANIFEST.encode(),
            (BUCKET, f"orgs/{ORG}/routing.json"): encode_table(RoutingTable()).encode(),
        }
    )
    dynamodb = FakeDynamoDB()
    environ = {
        "ROUTING_BUCKET": BUCKET,
        "REGISTRY_TABLE": TABLE,
        "REGISTRY_SYNC_ORG_IDS": f" {ORG} , ",
    }

    syncer, orgs = registry_syncer(environ, s3=s3, dynamodb=dynamodb, issues=None)

    assert orgs == frozenset({ORG})
    with pytest.raises(RegistrySyncError, match=ORG):
        await syncer.sync(orgs)
    assert s3.reads == 2


def test_the_router_syncs_no_org_unless_told_to() -> None:
    """Without `REGISTRY_SYNC_ORG_IDS` the sync needs no registry table and syncs nothing."""
    syncer, orgs = registry_syncer(
        {"ROUTING_BUCKET": BUCKET}, s3=FakeS3(), dynamodb=FakeDynamoDB(), issues=None
    )

    assert orgs == frozenset()
    assert isinstance(syncer, RegistrySyncer)


def test_the_handler_runs_the_sync_for_the_schedules_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The schedule's event syncs the registry instead of handling a batch."""
    world, tables = deployed(ORG)
    monkeypatch.setattr(
        entrypoint, "_registry_syncer", lambda: (world.syncer(tables), frozenset({ORG}))
    )

    response = entrypoint.handler({"omnissiah": "registry-sync"}, None)

    assert response == {"synced": {ORG: 3}}
