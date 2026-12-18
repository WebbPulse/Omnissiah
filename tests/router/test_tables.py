"""Tests for building an org's routing table from its manifest and registry, and publishing it."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

import httpx
import pytest
from typer.testing import CliRunner

from omnissiah.cli import app
from omnissiah.cli import routing as routing_cli
from omnissiah.cloud.ingress.signatures import Provider
from omnissiah.cloud.router.issues import TrackerIssuesSource
from omnissiah.cloud.router.routing import decode_table, encode_table, mentions
from omnissiah.cloud.router.tables import (
    OrgIdentity,
    TrackerApp,
    build_table,
    org_table,
    publish_table,
)
from omnissiah.core.manifest import Autonomy, Model, TrackerScope, TrackerScopeKind, parse_manifest
from omnissiah.core.models import AgentId, Scope
from omnissiah.core.registry import (
    ADHOC_AGENT_ID,
    ADHOC_TRACKER,
    PauseOrigin,
    Sme,
    SmeStatus,
)
from omnissiah.observability.redaction import Redactor
from tests.dynamodb_fakes import FakeDynamoDB
from tests.fakes import InMemoryRegistryStore
from tests.ingress.support import FakeSsm

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

pytestmark = [pytest.mark.anyio, pytest.mark.component]

MANIFEST: Final = """
version: 1
scopes:
  - id: api
    tracker: {kind: project, id: API}
    repos:
      - repo: acme/api
        paths: ["src/**", "docs/**"]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
  - id: web
    tracker: {kind: initiative, id: WEB}
    repos: [{repo: acme/web, paths: ["**"]}]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
  - id: legacy
    enabled: false
    tracker: {kind: project, id: LEGACY}
    repos: [{repo: acme/legacy, paths: ["**"]}]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
"""
API: Final = AgentId("project-API")
WEB: Final = AgentId("initiative-WEB")
LEGACY: Final = AgentId("project-LEGACY")
SITE: Final = AgentId("project-SITE")
LINEAR_APP: Final = TrackerApp(Provider.LINEAR, "linear-app-user", "omnissiah")
ORG: Final = "acme"
BUCKET: Final = "config-bucket"
LINEAR_SECRET: Final = "/omnissiah/trackers/linear"  # noqa: S105


def sme(
    tracker: TrackerScope,
    *,
    status: SmeStatus = SmeStatus.DORMANT,
    children: tuple[AgentId, ...] = (),
    paused_by: PauseOrigin | None = None,
) -> Sme:
    """Make a registry entry.

    Args:
        tracker: Its tracker scope.
        status: What it is doing.
        children: Its child SMEs.
        paused_by: Why it is paused.

    Returns:
        The entry.
    """
    return Sme(
        agent_id=AgentId(f"{tracker.kind.value}-{tracker.id}"),
        tracker=tracker,
        name=tracker.id,
        status=status,
        autonomy=Autonomy.PROPOSE,
        model=Model.OPUS,
        children=children,
        paused_by=paused_by,
    )


PROJECT_API: Final = TrackerScope(TrackerScopeKind.PROJECT, "API")
PROJECT_SITE: Final = TrackerScope(TrackerScopeKind.PROJECT, "SITE")
INITIATIVE_WEB: Final = TrackerScope(TrackerScopeKind.INITIATIVE, "WEB")
PROJECT_LEGACY: Final = TrackerScope(TrackerScopeKind.PROJECT, "LEGACY")
REGISTRY: Final = (
    sme(PROJECT_API),
    sme(INITIATIVE_WEB, children=(SITE,)),
    sme(PROJECT_SITE, status=SmeStatus.PAUSED, paused_by=PauseOrigin.MANIFEST),
    sme(PROJECT_LEGACY),
    sme(ADHOC_TRACKER),
)


def test_the_built_table_round_trips_through_the_codec() -> None:
    """The built table survives encoding and decoding unchanged."""
    identity = OrgIdentity(apps=(LINEAR_APP,), github_app_slug="omni-bot")
    table = build_table(parse_manifest(MANIFEST), REGISTRY, identity)

    assert decode_table(encode_table(table)) == table


def test_each_routable_sme_gets_its_repos_globs_scope_and_apps() -> None:
    """Every live SME the manifest names routes by its rules, its scope and the org's apps."""
    identity = OrgIdentity(apps=(LINEAR_APP,), github_app_slug="omni-bot")
    table = build_table(parse_manifest(MANIFEST), REGISTRY, identity)

    api, web, adhoc = table.agents
    assert api.agent_id == API
    assert api.repos == frozenset({"acme/api"})
    assert api.paths == frozenset({("acme/api", "src/**"), ("acme/api", "docs/**")})
    assert api.scope == Scope(project_ids=frozenset({"API"}))
    assert api.app_user_ids == frozenset({"linear-app-user"})
    assert api.handles == frozenset({(Provider.LINEAR, "omnissiah"), (Provider.GITHUB, "omni-bot")})
    assert web.agent_id == WEB
    assert web.scope is None
    assert adhoc.agent_id == ADHOC_AGENT_ID
    assert table.own_actor_ids == frozenset({"linear-app-user"})


def test_the_adhoc_sme_answers_the_apps_sessions_and_owns_no_scope_or_repo() -> None:
    """The ad-hoc SME routes last, answers the apps but not GitHub, and owns nothing."""
    identity = OrgIdentity(apps=(LINEAR_APP,), github_app_slug="omni-bot")
    table = build_table(parse_manifest(MANIFEST), REGISTRY, identity)

    adhoc = table.agents[-1]
    assert adhoc.agent_id == ADHOC_AGENT_ID
    assert adhoc.app_user_ids == frozenset({"linear-app-user"})
    assert adhoc.handles == frozenset({(Provider.LINEAR, "omnissiah")})
    assert (adhoc.scope, adhoc.repos, adhoc.paths) == (None, frozenset(), frozenset())


def test_a_retired_or_unregistered_adhoc_sme_gets_no_route() -> None:
    """Without a live ad-hoc SME in the registry, the table has no ad-hoc route."""
    retired = (*REGISTRY[:-1], sme(ADHOC_TRACKER, status=SmeStatus.RETIRED))

    for registry in (retired, REGISTRY[:-1]):
        table = build_table(parse_manifest(MANIFEST), registry, OrgIdentity())
        assert ADHOC_AGENT_ID not in {agent.agent_id for agent in table.agents}


def test_an_initiative_owns_its_live_child_projects() -> None:
    """An initiative's scope is its live child projects' issues."""
    registry = (sme(INITIATIVE_WEB, children=(SITE,)), sme(PROJECT_SITE))

    table = build_table(parse_manifest(MANIFEST), registry, OrgIdentity())

    scopes = {agent.agent_id: agent.scope for agent in table.agents}
    assert scopes[WEB] == Scope(project_ids=frozenset({"SITE"}))


def test_no_linear_app_yields_no_app_user_ids() -> None:
    """An org with no tracker app gives no agent an app user or an own actor."""
    table = build_table(parse_manifest(MANIFEST), REGISTRY, OrgIdentity())

    assert table.agents
    assert all(not agent.app_user_ids for agent in table.agents)
    assert table.own_actor_ids == frozenset()


def test_an_opted_out_scope_has_no_agent_in_the_table() -> None:
    """An opted-out scope's SME gets no route, even when the registry still lists it."""
    table = build_table(parse_manifest(MANIFEST), REGISTRY, OrgIdentity(apps=(LINEAR_APP,)))

    agents = {agent.agent_id for agent in table.agents}
    assert LEGACY not in agents
    assert "acme/legacy" not in {repo for agent in table.agents for repo in agent.repos}


def test_retired_and_manifest_paused_smes_get_no_route() -> None:
    """Only live SMEs the manifest names, and the ad-hoc SME, route."""
    registry = (sme(PROJECT_API, status=SmeStatus.RETIRED), *REGISTRY[1:])

    table = build_table(parse_manifest(MANIFEST), registry, OrgIdentity(apps=(LINEAR_APP,)))

    assert [agent.agent_id for agent in table.agents] == [WEB, ADHOC_AGENT_ID]


def test_a_listed_scope_the_registry_lacks_still_routes() -> None:
    """A manifest scope whose SME no sync has made yet routes as its project's SME."""
    table = build_table(parse_manifest(MANIFEST), (), OrgIdentity(apps=(LINEAR_APP,)))

    assert [agent.agent_id for agent in table.agents] == [API, WEB]
    assert table.agents[0].scope == Scope(project_ids=frozenset({"API"}))


def test_an_operator_paused_sme_keeps_its_route() -> None:
    """An SME an operator paused still routes, so its events wait on its queue."""
    registry = (sme(PROJECT_API, status=SmeStatus.PAUSED, paused_by=PauseOrigin.OPERATOR),)

    table = build_table(parse_manifest(MANIFEST), registry, OrgIdentity())

    assert API in {agent.agent_id for agent in table.agents}


def linear_viewer(request: httpx.Request) -> httpx.Response:
    """Answer the Linear viewer query as the app user.

    Args:
        request: The GraphQL request.

    Returns:
        The viewer.
    """
    assert b"viewer" in request.content
    return httpx.Response(200, json={"data": {"viewer": {"id": "lin-app-1", "name": "omni"}}})


def linear_source() -> TrackerIssuesSource:
    """Make tracker credentials holding a Linear API key, answered by a fake Linear.

    Returns:
        The source.
    """
    return TrackerIssuesSource(
        ssm=FakeSsm({LINEAR_SECRET: json.dumps({"api_key": "lin_api_test_key"})}),
        redactor=Redactor(),
        linear_secret=LINEAR_SECRET,
        transport=httpx.MockTransport(linear_viewer),
    )


async def test_the_org_table_reads_the_linear_app_from_its_install() -> None:
    """The Linear app user comes from the app's install, not from configuration."""
    registry = InMemoryRegistryStore()
    registry.smes[API] = sme(PROJECT_API)

    table = await org_table(parse_manifest(MANIFEST), registry, linear_source())

    api = next(agent for agent in table.agents if agent.agent_id == API)
    assert api.app_user_ids == frozenset({"lin-app-1"})
    assert (Provider.LINEAR, "omni") in api.handles
    assert table.own_actor_ids == frozenset({"lin-app-1"})


async def test_the_org_table_without_a_linear_credential_has_no_app() -> None:
    """Without a Linear credential, no app user is read or routed."""
    source = TrackerIssuesSource(ssm=FakeSsm(), redactor=Redactor())

    table = await org_table(parse_manifest(MANIFEST), InMemoryRegistryStore(), source)

    assert all(not agent.app_user_ids for agent in table.agents)


@dataclass
class FakeBucket:
    """An S3 bucket that records each write.

    Attributes:
        objects: Each object's bytes and media type, by bucket and key.
    """

    objects: dict[tuple[str, str], tuple[bytes, str]] = field(
        default_factory=dict[tuple[str, str], tuple[bytes, str]]
    )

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
            Key: The key.
            Body: The bytes.
            ContentType: The media type.

        Returns:
            An empty response.
        """
        self.objects[Bucket, Key] = (Body, ContentType)
        return {}


def test_publishing_writes_the_encoded_table_to_the_orgs_key() -> None:
    """The table lands where the router reads it."""
    bucket = FakeBucket()
    table = build_table(parse_manifest(MANIFEST), REGISTRY, OrgIdentity(apps=(LINEAR_APP,)))

    key = publish_table(bucket, BUCKET, ORG, table)

    assert key == "orgs/acme/routing.json"
    body, content_type = bucket.objects[BUCKET, key]
    assert decode_table(body) == table
    assert content_type == "application/json"


def cli_clients(monkeypatch: pytest.MonkeyPatch, bucket: FakeBucket) -> None:
    """Point the CLI at fake AWS clients.

    Args:
        monkeypatch: The patcher.
        bucket: The config bucket.
    """
    clients = routing_cli.RoutingClients(
        s3=bucket,
        dynamodb=FakeDynamoDB(),
        ssm=FakeSsm({LINEAR_SECRET: json.dumps({"api_key": "lin_api_test_key"})}),
    )

    def fake_clients(region: str, profile: str | None) -> routing_cli.RoutingClients:
        """Return the fake clients.

        Args:
            region: Ignored.
            profile: Ignored.

        Returns:
            The clients.
        """
        del region, profile
        return clients

    monkeypatch.setattr(routing_cli, "aws_clients", fake_clients)


def cli_args(manifest: Path, *extra: str) -> list[str]:
    """Build the command's arguments.

    Args:
        manifest: The manifest file.
        *extra: More arguments.

    Returns:
        The arguments.
    """
    return [
        "routing-table",
        "--org",
        ORG,
        "--manifest",
        str(manifest),
        "--bucket",
        BUCKET,
        "--region",
        "us-west-2",
        *extra,
    ]


def test_the_cli_publishes_the_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The command writes the org's table to the config bucket and names each agent."""
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(MANIFEST, encoding="utf-8")
    bucket = FakeBucket()
    cli_clients(monkeypatch, bucket)

    result = CliRunner().invoke(app, cli_args(manifest, "--github-app-slug", "omni-bot"))

    assert result.exit_code == 0, result.output
    assert "Published s3://config-bucket/orgs/acme/routing.json." in result.output
    assert "project-API" in result.output
    table = decode_table(bucket.objects[BUCKET, "orgs/acme/routing.json"][0])
    assert {agent.agent_id for agent in table.agents} == {API, WEB}


READ_OPERATIONS: Final = {
    "dynamodb": frozenset(
        {"get_item", "batch_get_item", "transact_get_items", "query", "scan", "describe_table"}
    ),
    "ssm": frozenset({"get_parameter", "get_parameters", "get_parameters_by_path"}),
    "s3": frozenset[str](),
}


@dataclass(frozen=True, slots=True)
class RecordingClient:
    """A boto3 client stand-in that records each operation before passing it to a fake.

    Attributes:
        service: The AWS service the client speaks to.
        fake: The fake that answers the calls.
        calls: Every call's service and operation, shared across clients, in order.
    """

    service: str
    fake: object
    calls: list[tuple[str, str]]

    def __getattr__(self, operation: str) -> Callable[..., object]:
        """Record an operation and return a callable that forwards it to the fake.

        Args:
            operation: The boto3 operation name.

        Returns:
            A callable that records the call, then makes it on the fake.
        """

        def call(*args: object, **kwargs: object) -> object:
            self.calls.append((self.service, operation))
            method: Callable[..., object] = getattr(self.fake, operation)
            return method(*args, **kwargs)

        return call


@dataclass(slots=True)
class RecordingSession:
    """A boto3 session stand-in whose clients record every operation.

    Attributes:
        fakes: The fake that answers each service.
        calls: Every call's service and operation, in order.
        profiles: The profile each session was opened with.
    """

    fakes: Mapping[str, object]
    calls: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    profiles: list[str | None] = field(default_factory=list[str | None])

    def __call__(self, *, profile_name: str | None, region_name: str) -> RecordingSession:
        """Open the session as boto3.Session would.

        Args:
            profile_name: The AWS profile.
            region_name: Ignored.

        Returns:
            This session.
        """
        del region_name
        self.profiles.append(profile_name)
        return self

    def client(self, service: str) -> RecordingClient:
        """Return a recording client for a service.

        Args:
            service: The AWS service.

        Returns:
            The client.
        """
        return RecordingClient(service, self.fakes[service], self.calls)


def test_the_cli_dry_run_prints_without_publishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run prints the encoded table and makes no S3, DynamoDB or SSM write."""
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(MANIFEST, encoding="utf-8")
    bucket = FakeBucket()
    session = RecordingSession(
        {
            "s3": bucket,
            "dynamodb": FakeDynamoDB(),
            "ssm": FakeSsm({LINEAR_SECRET: json.dumps({"api_key": "lin_api_test_key"})}),
        }
    )
    monkeypatch.setattr(routing_cli.boto3, "Session", session)

    result = CliRunner().invoke(
        app, cli_args(manifest, "--dry-run", "--profile", "Omnissiah-Staging/AgentToolkit")
    )

    assert result.exit_code == 0, result.output
    assert decode_table(result.output.strip()).agents
    assert session.profiles == ["Omnissiah-Staging/AgentToolkit"]
    assert ("dynamodb", "query") in session.calls
    writes = [
        (service, operation)
        for service, operation in session.calls
        if operation not in READ_OPERATIONS[service]
    ]
    assert writes == []
    assert bucket.objects == {}


def test_the_cli_help_names_the_profile_each_mode_needs() -> None:
    """The help tells the operator which AWS profile a dry run and a publish need."""
    result = CliRunner().invoke(app, ["routing-table", "--help"])

    assert result.exit_code == 0, result.output
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    output = " ".join(plain.replace("│", " ").split())
    assert "Omnissiah-<Env>/AgentToolkit" in output
    assert "Omnissiah-<Env>/AdministratorAccess" in output


def test_the_cli_reports_an_unreadable_tracker_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tracker credential that cannot be read fails the command without publishing."""
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(MANIFEST, encoding="utf-8")
    bucket = FakeBucket()
    cli_clients(monkeypatch, bucket)

    result = CliRunner().invoke(app, cli_args(manifest, "--linear-parameter", "/missing"))

    assert result.exit_code == 1
    assert "building the routing table failed" in result.output
    assert bucket.objects == {}


@pytest.mark.parametrize("provider", [Provider.LINEAR, Provider.GITHUB])
def test_a_mention_alias_routes_to_the_agents_the_handle_does(provider: Provider) -> None:
    """The org's alias reaches the same SMEs as its app's handle, on every provider."""
    identity = OrgIdentity(
        apps=(LINEAR_APP,), github_app_slug="omnissiah", mention_aliases=("omni",)
    )
    table = build_table(parse_manifest(MANIFEST), REGISTRY, identity)

    by_alias = table.by_handles(provider, mentions(provider, "@omni please look"))

    assert by_alias
    assert by_alias == table.by_handles(provider, mentions(provider, "@omnissiah please look"))
    assert not table.by_handles(provider, mentions(provider, "@omnibus please look"))


def test_an_org_with_no_aliases_routes_no_alias() -> None:
    """Without configured aliases the alias reaches no SME."""
    identity = OrgIdentity(apps=(LINEAR_APP,), github_app_slug="omnissiah")
    table = build_table(parse_manifest(MANIFEST), REGISTRY, identity)

    assert not table.by_handles(Provider.LINEAR, mentions(Provider.LINEAR, "@omni please look"))
