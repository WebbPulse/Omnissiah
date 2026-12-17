"""`omnissiah routing-table`: build an org's routing table and publish it to the config bucket.

The command reads the org's scope manifest from a file, its registry from the DynamoDB
registry table, and its tracker apps' identities from their installs, through the SSM
parameters the router reads tracker credentials from. AWS access comes from the
environment or a named profile; no secret is printed.

A dry run only reads, so it runs as `Omnissiah-<Env>/AgentToolkit`. Publishing writes to
the config bucket, so it runs as `Omnissiah-<Env>/AdministratorAccess`.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path  # noqa: TC003
from typing import TYPE_CHECKING, Annotated

import boto3
import httpx
import typer

from omnissiah.adapters.linear.client import LinearError
from omnissiah.adapters.standupless import StanduplessAPIError
from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.registry_store import CorruptRegistryItemError, DynamoRegistry
from omnissiah.cloud.router.issues import (
    IssueLookupError,
    TrackerIssuesSource,
    TrackerUnavailableError,
)
from omnissiah.cloud.router.routing import encode_table
from omnissiah.cloud.router.tables import org_table, publish_table
from omnissiah.core.manifest import ManifestError, load_manifest
from omnissiah.observability.redaction import Redactor

if TYPE_CHECKING:
    from omnissiah.adapters.aws.parameter_store import ParameterStoreClient
    from omnissiah.cloud.registry_store import RegistryTableClient
    from omnissiah.cloud.router.routing import RoutingTable
    from omnissiah.cloud.router.tables import TablePutClient

ROUTING_TABLE_HELP = (
    "Build an org's routing table from its manifest, registry and tracker apps, and publish "
    "it to the config bucket at orgs/<org>/routing.json, where the router reads it. "
    "A --dry-run only reads: run it as --profile Omnissiah-<Env>/AgentToolkit. Publishing "
    "writes: run it as --profile Omnissiah-<Env>/AdministratorAccess."
)
_FAILURES = (
    StoreError,
    CorruptRegistryItemError,
    TrackerUnavailableError,
    IssueLookupError,
    LinearError,
    StanduplessAPIError,
    httpx.HTTPError,
)


@dataclass(frozen=True, slots=True)
class RoutingClients:
    """The AWS clients the command calls.

    Attributes:
        s3: The config bucket's client.
        dynamodb: The registry table's client.
        ssm: The tracker credentials' client.
    """

    s3: TablePutClient
    dynamodb: RegistryTableClient
    ssm: ParameterStoreClient


def aws_clients(region: str, profile: str | None) -> RoutingClients:
    """Build boto3 clients for a deployment's region and profile.

    Args:
        region: The deployment's AWS region.
        profile: The AWS profile, or None for the environment's credentials.

    Returns:
        The clients.
    """
    session = boto3.Session(profile_name=profile, region_name=region)
    return RoutingClients(
        s3=session.client("s3"), dynamodb=session.client("dynamodb"), ssm=session.client("ssm")
    )


def summary_lines(table: RoutingTable) -> list[str]:
    """Describe a routing table, one line per agent.

    Args:
        table: The table.

    Returns:
        One line per agent, naming its repositories, app users and scope.
    """
    if not table.agents:
        return ["No agent is routable: the table routes nothing."]
    lines: list[str] = []
    for agent in table.agents:
        projects = sorted(agent.scope.project_ids) if agent.scope is not None else []
        lines.append(
            f"{agent.agent_id}: repos {sorted(agent.repos)}, "
            f"app users {sorted(agent.app_user_ids)}, projects {projects}"
        )
    return lines


def routing_table_command(  # noqa: PLR0913
    *,
    org: Annotated[str, typer.Option("--org", help="The org whose table to build.")],
    manifest: Annotated[
        Path, typer.Option("--manifest", help="The org's scope manifest file.", exists=True)
    ],
    bucket: Annotated[str, typer.Option("--bucket", help="The config bucket.")],
    region: Annotated[str, typer.Option("--region", help="The deployment's AWS region.")],
    registry_table: Annotated[
        str, typer.Option("--registry-table", help="The registry table.")
    ] = "omnissiah-registry",
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="The AWS profile, if not the environment's: Omnissiah-<Env>/AgentToolkit for "
            "--dry-run, Omnissiah-<Env>/AdministratorAccess to publish.",
        ),
    ] = None,
    linear_parameter: Annotated[
        str,
        typer.Option(
            "--linear-parameter",
            help="The SSM parameter holding the Linear app's credential, or empty for none.",
        ),
    ] = "",
    standupless_parameter: Annotated[
        str,
        typer.Option(
            "--standupless-parameter",
            help="The SSM parameter holding the Standupless key, or empty for none.",
        ),
    ] = "",
    standupless_workspace: Annotated[
        str | None,
        typer.Option("--standupless-workspace", help="The org's Standupless workspace."),
    ] = None,
    github_app_slug: Annotated[
        str | None, typer.Option("--github-app-slug", help="The GitHub App's slug.")
    ] = None,
    mention_alias: Annotated[
        list[str] | None,
        typer.Option(
            "--mention-alias",
            help="An extra handle, without @, that summons the org's SMEs as the apps' own "
            "handles do, such as omni. Repeat for several.",
        ),
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print the table instead of publishing it.")
    ] = False,
) -> None:
    """Build an org's routing table and publish it.

    A dry run reads the registry table and the tracker credentials and writes nothing, so
    it needs only the `Omnissiah-<Env>/AgentToolkit` profile. Publishing puts the table in
    the config bucket and needs `Omnissiah-<Env>/AdministratorAccess`.

    Args:
        org: The org.
        manifest: The org's scope manifest file.
        bucket: The config bucket.
        region: The deployment's AWS region.
        registry_table: The registry table.
        profile: The AWS profile, or None for the environment's credentials.
            `Omnissiah-<Env>/AgentToolkit` for a dry run,
            `Omnissiah-<Env>/AdministratorAccess` to publish.
        linear_parameter: The Linear credential's SSM parameter, or empty for none.
        standupless_parameter: The Standupless key's SSM parameter, or empty for none.
        standupless_workspace: The org's Standupless workspace, or None.
        github_app_slug: The GitHub App's slug, or None.
        mention_alias: The org's mention aliases, or None for none.
        dry_run: Whether to print the table instead of publishing it.

    Raises:
        Exit: If the manifest is invalid or a read or write fails.
    """
    try:
        parsed = load_manifest(manifest)
    except ManifestError as error:
        typer.echo(f"Error: {manifest}: {error}", err=True)
        raise typer.Exit(1) from None
    clients = aws_clients(region, profile)
    source = TrackerIssuesSource(
        ssm=clients.ssm,
        redactor=Redactor(),
        standupless_secret=standupless_parameter,
        linear_secret=linear_parameter,
    )
    registry = DynamoRegistry(clients.dynamodb, registry_table, org_id=org)
    try:
        table = asyncio.run(
            org_table(
                parsed,
                registry,
                source,
                standupless_workspace_id=standupless_workspace,
                github_app_slug=github_app_slug,
                mention_aliases=mention_alias or (),
            )
        )
    except _FAILURES as error:
        typer.echo(f"Error: building the routing table failed: {error}", err=True)
        raise typer.Exit(1) from None
    if dry_run:
        typer.echo(encode_table(table))
        return
    key = publish_table(clients.s3, bucket, org, table)
    for line in summary_lines(table):
        typer.echo(line)
    typer.echo(f"Published s3://{bucket}/{key}.")
