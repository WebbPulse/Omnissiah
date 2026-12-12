"""Keep each org's SME registry in the DynamoDB registry table in step with its tracker.

The local service syncs its SQLite registry on a timer. In the cloud an EventBridge
schedule invokes the router with `{"omnissiah": "registry-sync"}`, and the router runs the
same `sync_registry` for every org it syncs, against that org's `DynamoRegistry`:

- the scope manifest is read from the config bucket at `orgs/<org_id>/manifest.yaml`;
- the tracker is Standupless when the org's routing table names a Standupless workspace,
  and otherwise Linear when the router holds a Linear credential.

Without a sync the registry holds no SMEs, so the router's gates start no turn and the
cloud `status` lists nothing. Each org syncs on its own: one org's failure is logged and
the others still sync, and the invocation then fails so the router's error alarm fires.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol, TypedDict

import httpx

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.router.aws import Body
from omnissiah.cloud.router.issues import HTTP_TIMEOUT_SECONDS, TrackerUnavailableError
from omnissiah.core.manifest import parse_manifest
from omnissiah.core.registry import sync_registry

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable, Mapping
    from contextlib import AbstractAsyncContextManager

    from omnissiah.cloud.router.aws import S3Client
    from omnissiah.cloud.router.issues import TrackerIssuesSource
    from omnissiah.cloud.router.routing import RoutingTable
    from omnissiah.core.interfaces import RegistryStore, Tracker
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.registry import RegistrySync

logger = logging.getLogger(__name__)

EVENT_KEY: Final = "omnissiah"
REGISTRY_SYNC: Final = "registry-sync"


class RegistrySyncError(Exception):
    """One or more orgs failed to sync; every other org was still synced."""


class SyncReport(TypedDict):
    """What a scheduled sync answers.

    Attributes:
        synced: How many SME changes each org's sync applied.
    """

    synced: dict[str, int]


class RoutingTableReader(Protocol):
    """Reads an org's routing table, as `S3RoutingTables` does."""

    def table(self, org_id: str) -> RoutingTable | None:
        """Read an org's routing table.

        Args:
            org_id: The org.

        Returns:
            The table, or None when the org has none.
        """
        ...


type TrackerOpener = Callable[[RoutingTable | None], AbstractAsyncContextManager[Tracker]]


def is_registry_sync(event: Mapping[str, object]) -> bool:
    """Tell whether a Lambda event is the scheduled registry sync.

    Args:
        event: The event the router was invoked with.

    Returns:
        True for the schedule's `{"omnissiah": "registry-sync"}`, False for anything else.
    """
    return event.get(EVENT_KEY) == REGISTRY_SYNC


def manifest_key(org_id: str) -> str:
    """Name the S3 object that holds an org's scope manifest.

    Args:
        org_id: The org.

    Returns:
        `orgs/<org_id>/manifest.yaml`.
    """
    return f"orgs/{org_id}/manifest.yaml"


def org_manifest(client: S3Client, bucket: str, org_id: str) -> Manifest:
    """Read an org's scope manifest from the config bucket.

    Args:
        client: An S3 client.
        bucket: The config bucket.
        org_id: The org.

    Returns:
        The manifest.

    Raises:
        StoreError: If the object cannot be read.
    """
    key = manifest_key(org_id)
    try:
        body = client.get_object(Bucket=bucket, Key=key).get("Body")
        data = body.read() if isinstance(body, Body) else b""
    except Exception as error:  # noqa: BLE001
        msg = f"reading {key} failed with {type(error).__name__}"
        raise StoreError(msg) from None
    return parse_manifest(data.decode(), source=key)


def tracker_opener(source: TrackerIssuesSource | None) -> TrackerOpener:
    """Choose how each org's tracker is opened from the router's credentials.

    Args:
        source: The router's tracker credentials, or None when it holds none.

    Returns:
        Opens the tracker an org's routing table points at, closing it on exit.
    """

    @asynccontextmanager
    async def open_tracker(table: RoutingTable | None) -> AsyncGenerator[Tracker]:
        """Open the org's tracker.

        Args:
            table: The org's routing table, or None when it has none.

        Yields:
            Standupless for the workspace the table names, or else Linear.

        Raises:
            TrackerUnavailableError: If the router holds no credential for either.
        """
        workspace = None if table is None else table.standupless_workspace_id
        if source is not None and source.standupless_secret and workspace:
            standupless = source.standupless(workspace)
            try:
                yield standupless
            finally:
                await standupless.aclose()
            return
        if source is not None and source.linear_secret:
            async with httpx.AsyncClient(
                timeout=HTTP_TIMEOUT_SECONDS, transport=source.transport
            ) as http:
                yield await source.linear(http)
            return
        msg = "the router holds no tracker credential this org can sync from"
        raise TrackerUnavailableError(msg)

    return open_tracker


@dataclass(frozen=True, slots=True)
class RegistrySyncer:
    """Syncs each org's registry with its tracker and manifest.

    Attributes:
        tables: Each org's routing table, which names its Standupless workspace.
        manifests: Reads an org's scope manifest.
        registries: Opens an org's registry.
        trackers: Opens the tracker an org's routing table points at.
    """

    tables: RoutingTableReader
    manifests: Callable[[str], Manifest]
    registries: Callable[[str], RegistryStore]
    trackers: TrackerOpener

    async def sync_org(self, org_id: str) -> RegistrySync:
        """Sync one org's registry.

        Args:
            org_id: The org.

        Returns:
            The sync's outcome, after its changes are stored.
        """
        manifest = self.manifests(org_id)
        async with self.trackers(self.tables.table(org_id)) as tracker:
            return await sync_registry(tracker, self.registries(org_id), manifest)

    async def sync(self, org_ids: Iterable[str]) -> SyncReport:
        """Sync every org, each on its own.

        Args:
            org_ids: The orgs.

        Returns:
            How many changes each org's sync applied.

        Raises:
            RegistrySyncError: If any org failed, after every other org was synced.
        """
        synced: dict[str, int] = {}
        failed: list[str] = []
        for org_id in sorted(org_ids):
            try:
                result = await self.sync_org(org_id)
            except Exception as error:  # noqa: BLE001
                logger.warning("registry sync for org %s failed: %s", org_id, error)
                failed.append(org_id)
                continue
            synced[org_id] = len(result.changes)
            logger.info(
                "registry synced",
                extra={
                    "org_id": org_id,
                    "smes": len(result.smes),
                    "changes": [change.agent_id for change in result.changes],
                    "orphaned_scopes": list(result.orphaned_scopes),
                },
            )
        if failed:
            msg = f"the registry sync failed for {', '.join(failed)}"
            raise RegistrySyncError(msg)
        return SyncReport(synced=synced)
