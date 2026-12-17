"""Build an org's routing table from its manifest and registry, and publish it.

`build_table` is pure. It gives every live SME of the registry, and every opted-in
manifest scope's SME the registry does not hold yet, a route, project SMEs first and then
by agent ID, so a session's change goes to the most specific scope that holds its issue:

- its repositories and path globs from the opted-in manifest scopes attached to it;
- its tracker scope: a project SME owns its project's issues, and an initiative SME the
  issues of its live child projects;
- the org's tracker apps' user IDs, whose agent sessions it answers, and the apps' and
  the GitHub App's handles, by which a comment mentions it. The org's mention aliases,
  such as `omni`, are handles too, on every provider the org has an app on, so an alias
  wakes exactly the agents the app's own handle does.

The ad-hoc SME, when the registry holds it and it is not retired, gets a route last, with
the tracker apps' user IDs and handles and no repository or scope, so a summons on an
issue outside every scope goes to it. It has no GitHub handle, so a GitHub mention, which
no scope picks, does not reach it. Retired SMEs and SMEs the manifest paused get no route.
The table carries, as `hubs`, each routed agent of a scope the manifest derived from a
team scope and the team scope's routed agent (`derived_hubs`), so the router narrows a
pull request's owners as the local poller does. The table then
goes through `without_opted_out`, so an opted-out scope's SME gets no route either, even
when a stale registry still lists it. The tracker apps' user IDs are also the table's own
actor IDs, so Omnissiah's own comments wake no one.

`linear_app` and `standupless_app` read a tracker app's identity from its install, with
the credential the router reads issues with, and `org_table` wires them to a registry.
`publish_table` writes the encoded table to
the config bucket at `orgs/<org_id>/routing.json`, where the router reads it.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol

import httpx

from omnissiah.adapters.linear.client import LinearClient
from omnissiah.adapters.linear.parse import field_id, field_object, field_str
from omnissiah.cloud.ingress.signatures import Provider
from omnissiah.cloud.router.aws import table_key
from omnissiah.cloud.router.issues import HTTP_TIMEOUT_SECONDS
from omnissiah.cloud.router.routing import (
    AgentRoute,
    RoutingTable,
    derived_hubs,
    encode_table,
    without_opted_out,
)
from omnissiah.core.manifest import TrackerScopeKind
from omnissiah.core.models import Scope
from omnissiah.core.registry import ADHOC_AGENT_ID, PauseOrigin, SmeStatus, sme_id

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from omnissiah.cloud.router.issues import TrackerIssuesSource
    from omnissiah.core.manifest import Manifest, TrackerScope
    from omnissiah.core.manifest import Scope as ManifestScope
    from omnissiah.core.models import AgentId
    from omnissiah.core.registry import Sme

LINEAR_APP_VIEWER: Final = "query RoutingAppViewer { viewer { id name } }"
TABLE_CONTENT_TYPE: Final = "application/json"


@dataclass(frozen=True, slots=True)
class TrackerApp:
    """One tracker app an org's SMEs act as.

    Attributes:
        provider: The tracker.
        user_id: The app user's ID, which owns the app's agent sessions.
        handle: The handle a comment mentions the app by, or None when it has none.
    """

    provider: Provider
    user_id: str
    handle: str | None = None


@dataclass(frozen=True, slots=True)
class OrgIdentity:
    """Who an org's SMEs are on each provider.

    Attributes:
        apps: The tracker apps the SMEs act as.
        github_app_slug: The GitHub App's slug, mentioned as `@<slug>`, or None.
        standupless_workspace_id: The Standupless workspace the org's issues are read
            from, or None when the org has none.
        mention_aliases: The extra handles, without `@`, that mention the org's apps as
            their own handles do.
    """

    apps: tuple[TrackerApp, ...] = ()
    github_app_slug: str | None = None
    standupless_workspace_id: str | None = None
    mention_aliases: tuple[str, ...] = ()


def build_table(manifest: Manifest, smes: Sequence[Sme], identity: OrgIdentity) -> RoutingTable:
    """Build an org's routing table from its manifest, registry and app identities.

    Args:
        manifest: The org's scope manifest.
        smes: The org's registry.
        identity: The org's tracker apps and GitHub App.

    Returns:
        The table, with an agent per routable SME, project SMEs first and then by agent
        ID, the ad-hoc SME last, and without the agents of opted-out scopes.
    """
    attached: dict[AgentId, list[ManifestScope]] = defaultdict(list)
    for scope in manifest.opted_in().scopes:
        attached[sme_id(scope.tracker)].append(scope)
    retired = {sme.agent_id for sme in smes if sme.status is SmeStatus.RETIRED}
    live = {
        sme.agent_id: sme
        for sme in smes
        if sme.status is not SmeStatus.RETIRED
        and sme.paused_by is not PauseOrigin.MANIFEST
        and sme.agent_id != ADHOC_AGENT_ID
    }
    trackers: dict[AgentId, TrackerScope] = {
        agent_id: scopes[0].tracker
        for agent_id, scopes in attached.items()
        if agent_id not in retired and agent_id not in live
    }
    trackers.update({agent_id: sme.tracker for agent_id, sme in live.items()})
    app_users = frozenset(app.user_id for app in identity.apps)
    handles = _handles(identity)
    scoped = tuple(
        AgentRoute(
            agent_id=agent_id,
            app_user_ids=app_users,
            repos=frozenset(rule.repo for scope in attached[agent_id] for rule in scope.repos),
            handles=handles,
            paths=frozenset(
                (rule.repo, glob)
                for scope in attached[agent_id]
                for rule in scope.repos
                for glob in rule.paths
            ),
            scope=_issue_scope(trackers[agent_id], live.get(agent_id), live),
        )
        for agent_id in sorted(
            trackers, key=lambda a: (trackers[a].kind is not TrackerScopeKind.PROJECT, a)
        )
    )
    adhoc = any(
        sme.agent_id == ADHOC_AGENT_ID and sme.status is not SmeStatus.RETIRED for sme in smes
    )
    tracker_handles = frozenset(h for h in handles if h[0] is not Provider.GITHUB)
    fallback = AgentRoute(ADHOC_AGENT_ID, app_user_ids=app_users, handles=tracker_handles)
    agents = (*scoped, fallback) if adhoc else scoped
    table = RoutingTable(
        agents=agents,
        own_actor_ids=app_users,
        standupless_workspace_id=identity.standupless_workspace_id,
        hubs=derived_hubs(manifest, (agent.agent_id for agent in agents)),
    )
    return without_opted_out(table, manifest)


def _handles(identity: OrgIdentity) -> frozenset[tuple[Provider, str]]:
    """Collect the handles a comment mentions the org's SMEs by.

    Args:
        identity: The org's tracker apps and GitHub App.

    Returns:
        Each handle, by provider, the mention aliases on every provider with an app.
    """
    found = {(app.provider, app.handle) for app in identity.apps if app.handle}
    providers = {app.provider for app in identity.apps}
    if identity.github_app_slug:
        found.add((Provider.GITHUB, identity.github_app_slug))
        providers.add(Provider.GITHUB)
    found.update((provider, alias) for provider in providers for alias in identity.mention_aliases)
    return frozenset(found)


def _issue_scope(
    tracker: TrackerScope, sme: Sme | None, live: Mapping[AgentId, Sme]
) -> Scope | None:
    """Find the issues an SME owns.

    Args:
        tracker: The SME's tracker scope.
        sme: The SME's registry entry, or None when the registry does not hold it yet.
        live: The registry's routable SMEs, by agent ID.

    Returns:
        The SME's project's issues; for an initiative, its live child projects' issues;
        None when it owns no project.
    """
    if tracker.kind is TrackerScopeKind.PROJECT:
        return Scope(project_ids=frozenset({tracker.id}))
    children: Iterable[AgentId] = () if sme is None else sme.children
    projects = frozenset(
        live[child].tracker.id
        for child in children
        if child in live and live[child].tracker.kind is TrackerScopeKind.PROJECT
    )
    return Scope(project_ids=projects) if projects else None


async def linear_app(
    source: TrackerIssuesSource, *, transport: httpx.AsyncBaseTransport | None = None
) -> TrackerApp:
    """Read the Linear app's user from its install, with the router's Linear credential.

    Args:
        source: The router's tracker credentials.
        transport: The HTTP transport, or None for the network.

    Returns:
        The app, mentioned by its user name.

    Raises:
        TrackerUnavailableError: If no Linear credential is configured or readable.
        IssueLookupError: If Linear refuses to mint a token.
        LinearError: If Linear refuses the read.
    """
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS, transport=transport) as http:
        token, kind = await source.linear_token(http)
        client = LinearClient(token, token_kind=kind, http=http)
        data = await client.execute("RoutingAppViewer", LINEAR_APP_VIEWER)
    viewer = field_object(data, "viewer")
    return TrackerApp(Provider.LINEAR, field_id(viewer, "id"), field_str(viewer, "name"))


async def standupless_app(source: TrackerIssuesSource, workspace_id: str) -> TrackerApp:
    """Read the Standupless app user from its install, with the router's credential.

    Args:
        source: The router's tracker credentials.
        workspace_id: The org's Standupless workspace.

    Returns:
        The app, with no handle.

    Raises:
        TrackerUnavailableError: If no Standupless credential is configured.
        StanduplessAPIError: If Standupless refuses the read.
    """
    tracker = source.standupless(workspace_id)
    try:
        actor = await tracker.whoami()
    finally:
        await tracker.aclose()
    return TrackerApp(Provider.STANDUPLESS, actor.actor_id)


class TablePutClient(Protocol):
    """The slice of a boto3 S3 client that publishes a routing table."""

    def put_object(
        self,
        *,
        Bucket: str,  # noqa: N803
        Key: str,  # noqa: N803
        Body: bytes,  # noqa: N803
        ContentType: str,  # noqa: N803
    ) -> Mapping[str, object]:
        """Write an object.

        Args:
            Bucket: The bucket.
            Key: The object's key.
            Body: The object's bytes.
            ContentType: The object's media type.

        Returns:
            The response.
        """
        ...


def publish_table(client: TablePutClient, bucket: str, org_id: str, table: RoutingTable) -> str:
    """Write an org's routing table to the config bucket, where the router reads it.

    Args:
        client: An S3 client.
        bucket: The config bucket.
        org_id: The org.
        table: The table.

    Returns:
        The key written, `orgs/<org_id>/routing.json`.
    """
    key = table_key(org_id)
    client.put_object(
        Bucket=bucket,
        Key=key,
        Body=encode_table(table).encode(),
        ContentType=TABLE_CONTENT_TYPE,
    )
    return key


class SmeLister(Protocol):
    """The slice of a registry store a routing table is built from."""

    async def list_smes(self) -> list[Sme]:
        """List every SME.

        Returns:
            The SMEs.
        """
        ...


async def org_table(  # noqa: PLR0913
    manifest: Manifest,
    registry: SmeLister,
    source: TrackerIssuesSource,
    *,
    standupless_workspace_id: str | None = None,
    github_app_slug: str | None = None,
    mention_aliases: Sequence[str] = (),
) -> RoutingTable:
    """Build an org's routing table from its manifest, its registry and its apps' installs.

    The Linear app is read when the source holds a Linear credential, and the Standupless
    app when the org names a Standupless workspace.

    Args:
        manifest: The org's scope manifest.
        registry: The org's registry.
        source: The router's tracker credentials.
        standupless_workspace_id: The org's Standupless workspace, or None.
        github_app_slug: The GitHub App's slug, or None.
        mention_aliases: The org's mention aliases, without `@`.

    Returns:
        The table.

    Raises:
        TrackerUnavailableError: If a tracker's credential is missing or unreadable.
        IssueLookupError: If Linear refuses to mint a token.
        LinearError: If Linear refuses the read.
        StanduplessAPIError: If Standupless refuses the read.
    """
    apps: list[TrackerApp] = []
    if source.linear_secret:
        apps.append(await linear_app(source, transport=source.transport))
    if standupless_workspace_id:
        apps.append(await standupless_app(source, standupless_workspace_id))
    identity = OrgIdentity(
        apps=tuple(apps),
        github_app_slug=github_app_slug,
        standupless_workspace_id=standupless_workspace_id,
        mention_aliases=tuple(mention_aliases),
    )
    return build_table(manifest, await registry.list_smes(), identity)
