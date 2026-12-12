"""Tests for the SME tree route: the root SME the chat talks to and the SMEs below it."""

import asyncio
from collections.abc import Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnissiah.adapters.linear.client import LinearClient
from omnissiah.adapters.standupless import StanduplessError
from omnissiah.core.interfaces import Tracker
from omnissiah.core.manifest import Autonomy, Manifest, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentId,
    Issue,
    IssueKey,
    Status,
    StatusCategory,
)
from omnissiah.core.registry import (
    ChangeKind,
    PauseOrigin,
    Sme,
    SmeChange,
    SmeStatus,
    TrackerInitiative,
    TrackerProject,
)
from omnissiah.core.team_scopes import ProjectPhase
from omnissiah.local import app as local_app
from omnissiah.local.app import CredentialCache, KeychainCredentials
from omnissiah.local.config import DEFAULT_TRACKER_CREDENTIAL_ENV, LocalConfig, TrackerKind
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.http import create_app, new_token
from omnissiah.local.http.routes import tree
from omnissiah.local.http.routes.tree import (
    CONSULTANT_REASON,
    OPTED_OUT_REASON,
    TRACKER_TTL,
    UNCONFIGURED_REASON,
    UNREGISTERED_REASON,
    TrackerState,
    TreeUnavailableError,
    read_tracker_state,
    tracker_reader,
)
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.observability import Redactor
from tests.fakes import InMemoryKeychain, InMemoryTracker

pytestmark = pytest.mark.component

PORT: Final = 8767
TOKEN: Final = new_token()
ORIGIN: Final = f"http://127.0.0.1:{PORT}"
STARTED: Final = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
SECRET: Final = "stup-secret-token-value"  # noqa: S105
BOT: Final = Actor("app-1", "omnissiah", ActorKind.APP)
PARSER_KINDS: Final = frozenset({"root", "team", "initiative", "project", "area"})
PARSER_STATES: Final = frozenset({"active", "paused", "killed"})
CONFIG: Final = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "standupless"
workspace_id = "ws-1"
"""
SCOPE_TAIL: Final = """\
    checks: []
    model: claude-opus-5-5
"""
MANIFEST: Final = f"""\
version: 1
scopes:
  - id: hub
    tracker: {{kind: workspace, id: acme}}
    repos: []
{SCOPE_TAIL}\
  - id: omni-team
    tracker: {{kind: team, id: OMNI}}
    repos: [{{repo: WebbPulse/Omnissiah, paths: ["**"]}}]
{SCOPE_TAIL}\
  - id: launch
    tracker: {{kind: initiative, id: INIT1}}
    repos: [{{repo: WebbPulse/Omnissiah, paths: ["**"]}}]
{SCOPE_TAIL}\
  - id: omnissiah
    tracker: {{kind: project, id: P1}}
    repos: [{{repo: WebbPulse/Omnissiah, paths: ["**"]}}]
{SCOPE_TAIL}\
  - id: site
    tracker: {{kind: project, id: P2}}
    repos: [{{repo: WebbPulse/WebbPulse-Site, paths: ["**"]}}]
    enabled: false
{SCOPE_TAIL}"""
PROJECT_ONLY_MANIFEST: Final = f"""\
version: 1
scopes:
  - id: omnissiah
    tracker: {{kind: project, id: P1}}
    repos: [{{repo: WebbPulse/Omnissiah, paths: ["**"]}}]
{SCOPE_TAIL}"""
STATE: Final = TrackerState(
    projects=(
        TrackerProject("P1", "Orchestrator", team_keys=frozenset({"OMNI"})),
        TrackerProject("P2", "Site", team_keys=frozenset({"WEB"})),
        TrackerProject("P3", "Chat UI", team_keys=frozenset({"OMNI"})),
        TrackerProject("P4", "Old UI", phase=ProjectPhase.COMPLETED, team_keys=frozenset({"OMNI"})),
    ),
    initiatives=(
        TrackerInitiative("INIT1", "Launch", project_ids=frozenset({"P1"}), lead_team_key="OMNI"),
    ),
)
SMES: Final = (
    ("workspace-acme", TrackerScopeKind.WORKSPACE, "acme", "hub", SmeStatus.DORMANT),
    ("team-OMNI", TrackerScopeKind.TEAM, "OMNI", "omni-team", SmeStatus.DORMANT),
    ("initiative-INIT1", TrackerScopeKind.INITIATIVE, "INIT1", "launch", SmeStatus.PAUSED),
    ("project-P1", TrackerScopeKind.PROJECT, "P1", "omnissiah", SmeStatus.DORMANT),
    ("project-P4", TrackerScopeKind.PROJECT, "P4", "omni-team--p4", SmeStatus.DORMANT),
)

type Summary = dict[str, tuple[str, str, str | None, str | None]]


@dataclass(slots=True)
class FakeTrackerReader:
    """Stands in for the tracker read, counting how often the route calls it.

    Attributes:
        state: What the tracker holds.
        failure: Why the tracker cannot be read, or None when it can.
        reads: The manifest scope ids each call was given, in order.
    """

    state: TrackerState = STATE
    failure: str | None = None
    reads: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])

    async def __call__(self, config: LocalConfig, manifest: Manifest) -> TrackerState:
        """Read the tracker.

        Args:
            config: Unused.
            manifest: The manifest the route passed.

        Returns:
            The state.

        Raises:
            TreeUnavailableError: If `failure` is set.
        """
        del config
        self.reads.append(tuple(scope.id for scope in manifest.scopes))
        if self.failure is not None:
            raise TreeUnavailableError(self.failure)
        return self.state


@dataclass(slots=True)
class ManualClock:
    """A clock the test moves by hand.

    Attributes:
        now: The current time.
    """

    now: datetime = STARTED

    def __call__(self) -> datetime:
        """Read the clock.

        Returns:
            The current time.
        """
        return self.now


async def _register(data_dir: Path) -> None:
    """Register the hub, team, initiative and two project SMEs, the initiative paused.

    Args:
        data_dir: The data directory.
    """
    store = SqliteRegistryStore(data_dir)
    changes = [
        SmeChange(
            kind=ChangeKind.CREATED,
            after=Sme(
                agent_id=AgentId(agent_id),
                tracker=TrackerScope(kind, tracker_id),
                name=tracker_id,
                status=sme_status,
                autonomy=Autonomy.PROPOSE,
                model=Model.OPUS,
                scope_ids=(scope_id,),
                paused_by=PauseOrigin.OPERATOR if sme_status is SmeStatus.PAUSED else None,
            ),
        )
        for agent_id, kind, tracker_id, scope_id, sme_status in SMES
    ]
    try:
        await store.apply(changes)
    finally:
        store.close()


async def _kill(data_dir: Path, reason: str) -> None:
    """Engage the kill switch.

    Args:
        data_dir: The data directory.
        reason: Why.
    """
    store = SqliteRegistryStore(data_dir)
    try:
        await store.engage_kill_switch(reason, STARTED)
    finally:
        store.close()


def _install(tmp_path: Path, manifest: str = MANIFEST, *, register: bool = True) -> Path:
    """Write a config and manifest, and register the SMEs.

    Args:
        tmp_path: The directory to write into.
        manifest: The manifest's YAML.
        register: Whether to register the SMEs.

    Returns:
        The config file path.
    """
    (tmp_path / "manifest.yaml").write_text(manifest)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    if register:
        asyncio.run(_register(tmp_path / "data"))
    return path


def _app(config: Path, reader: FakeTrackerReader | None, clock: ManualClock) -> FastAPI:
    """Build the server's application, its tracker reads going to a fake.

    Args:
        config: The config file.
        reader: The fake tracker read, or None to keep the real one.
        clock: The service's clock.

    Returns:
        The application.
    """
    service = LocalConfigService(config, {}, clock=clock)
    app = create_app(service, token=TOKEN, port=PORT, bundle=config.parent / "no-bundle")
    if reader is not None:
        app.dependency_overrides[tracker_reader] = lambda: reader
    return app


def _client(
    tmp_path: Path,
    reader: FakeTrackerReader | None = None,
    *,
    manifest: str = MANIFEST,
    clock: ManualClock | None = None,
) -> TestClient:
    """Open a signed-in client over a fresh install.

    Args:
        tmp_path: The directory to write into.
        reader: The fake tracker read, or None to keep the real one.
        manifest: The manifest's YAML.
        clock: The service's clock; a fixed one by default.

    Returns:
        The client.
    """
    app = _app(_install(tmp_path, manifest), reader, clock or ManualClock())
    client = TestClient(app, base_url=ORIGIN)
    response = client.get("/session", params={"token": TOKEN}, follow_redirects=False)
    assert response.status_code == 303
    return client


def _nodes(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Walk a rendered node and every node below it.

    Args:
        node: The rendered node.

    Yields:
        Each node, parents before children.
    """
    yield node
    for child in node["children"]:
        yield from _nodes(child)


def _summary(body: dict[str, Any]) -> Summary:
    """Index each node's kind, state, reason and SME by id.

    Args:
        body: The route's response.

    Returns:
        The summary.
    """
    return {
        node["id"]: (node["kind"], node["state"], node["state_reason"], node["agent_id"])
        for node in _nodes(body["root"])
    }


def _parents(body: dict[str, Any]) -> dict[str, str]:
    """Map each node id below the root to its parent's id.

    Args:
        body: The route's response.

    Returns:
        The parents.
    """
    return {child["id"]: node["id"] for node in _nodes(body["root"]) for child in node["children"]}


def test_the_tree_nests_teams_initiatives_and_projects_under_the_hub(tmp_path: Path) -> None:
    """Projects sit under their initiative, then their team; teams sit under the hub."""
    body = _client(tmp_path, FakeTrackerReader()).get("/api/chat/tree").json()
    assert body["error"] == ""
    root = body["root"]
    assert (root["id"], root["kind"], root["name"]) == ("hub", "root", "acme")
    assert _parents(body) == {
        "omni-team": "hub",
        "site": "hub",
        "launch": "omni-team",
        "omnissiah": "launch",
        "omni-team--p3": "omni-team",
        "omni-team--p4": "omni-team",
    }


def test_each_node_says_whether_its_sme_can_take_turns(tmp_path: Path) -> None:
    """A registered SME is active; a pause, an opt-out or a missing SME makes it paused."""
    body = _client(tmp_path, FakeTrackerReader()).get("/api/chat/tree").json()
    assert _summary(body) == {
        "hub": ("root", "active", None, "workspace-acme"),
        "omni-team": ("team", "active", None, "team-OMNI"),
        "launch": ("initiative", "paused", "Paused by an operator", "initiative-INIT1"),
        "omnissiah": ("project", "active", None, "project-P1"),
        "site": ("project", "paused", OPTED_OUT_REASON, None),
        "omni-team--p3": ("project", "paused", UNREGISTERED_REASON, None),
        "omni-team--p4": ("project", "active", CONSULTANT_REASON, "project-P4"),
    }


def test_the_tracker_names_each_node(tmp_path: Path) -> None:
    """Initiative and project nodes carry the tracker's names."""
    body = _client(tmp_path, FakeTrackerReader()).get("/api/chat/tree").json()
    names = {node["id"]: node["name"] for node in _nodes(body["root"])}
    assert names["launch"] == "Launch"
    assert names["omnissiah"] == "Orchestrator"
    assert names["omni-team--p3"] == "Chat UI"


def test_an_engaged_kill_switch_kills_every_node(tmp_path: Path) -> None:
    """While the kill switch is engaged, every SME is killed, with the operator's reason."""
    client = _client(tmp_path, FakeTrackerReader())
    asyncio.run(_kill(tmp_path / "data", "runaway spend"))
    nodes = list(_nodes(client.get("/api/chat/tree").json()["root"]))
    assert {node["state"] for node in nodes} == {"killed"}
    assert {node["state_reason"] for node in nodes} == {"The kill switch is engaged: runaway spend"}


def test_without_a_workspace_scope_the_root_is_a_paused_stand_in(tmp_path: Path) -> None:
    """With no hub configured, the root stands in for the workspace and no SME serves it."""
    client = _client(tmp_path, FakeTrackerReader(), manifest=PROJECT_ONLY_MANIFEST)
    body = client.get("/api/chat/tree").json()
    root = body["root"]
    assert (root["id"], root["kind"], root["state"]) == ("root:workspace", "root", "paused")
    assert root["state_reason"] == UNCONFIGURED_REASON
    assert root["agent_id"] is None
    assert [child["id"] for child in root["children"]] == ["omnissiah"]


def test_an_unreadable_tracker_serves_the_manifest_tree_and_says_why(tmp_path: Path) -> None:
    """When the tracker cannot be read, the tree holds the manifest's scopes and the error."""
    reader = FakeTrackerReader(failure="tracker is down")
    body = _client(tmp_path, reader).get("/api/chat/tree").json()
    assert body["error"] == "tracker is down"
    assert set(_summary(body)) == {"hub", "omni-team", "launch", "omnissiah", "site"}


def test_a_tracker_read_is_reused_until_it_goes_stale(tmp_path: Path) -> None:
    """The tracker is read once per `TRACKER_TTL`, however often the UI polls."""
    reader = FakeTrackerReader()
    clock = ManualClock()
    client = _client(tmp_path, reader, clock=clock)
    assert client.get("/api/chat/tree").status_code == 200
    clock.now = STARTED + TRACKER_TTL - timedelta(seconds=1)
    assert client.get("/api/chat/tree").status_code == 200
    assert len(reader.reads) == 1
    clock.now = STARTED + TRACKER_TTL
    assert client.get("/api/chat/tree").status_code == 200
    assert len(reader.reads) == 2


def test_a_failed_tracker_read_is_retried_on_the_next_poll(tmp_path: Path) -> None:
    """A failure is not cached, so the next poll reads the tracker again."""
    reader = FakeTrackerReader(failure="tracker is down")
    client = _client(tmp_path, reader)
    assert client.get("/api/chat/tree").json()["error"] == "tracker is down"
    reader.failure = None
    assert client.get("/api/chat/tree").json()["error"] == ""
    assert len(reader.reads) == 2


def test_every_node_fits_the_frontend_tree_parser(tmp_path: Path) -> None:
    """Every node carries the fields the UI parses, with a kind and state it accepts."""
    body = _client(tmp_path, FakeTrackerReader()).get("/api/chat/tree").json()
    assert set(body) == {"root", "error"}
    for node in _nodes(body["root"]):
        assert set(node) == {"id", "name", "kind", "state", "state_reason", "agent_id", "children"}
        assert node["kind"] in PARSER_KINDS
        assert node["state"] in PARSER_STATES


def test_the_tree_needs_a_session(tmp_path: Path) -> None:
    """The tree is an API route, so it needs the session cookie."""
    app = _app(_install(tmp_path), FakeTrackerReader(), ManualClock())
    assert TestClient(app, base_url=ORIGIN).get("/api/chat/tree").status_code == 401


def test_the_real_reader_gives_teamless_projects_their_issues_teams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manifest project the tracker gives no team takes the teams of its issues."""
    fake = InMemoryTracker(BOT)
    fake.add_project(TrackerProject("P1", "Orchestrator"))
    fake.add_project(TrackerProject("P9", "Elsewhere"))
    fake.add_initiative(TrackerInitiative("INIT1", "Launch", project_ids=frozenset({"P1"})))
    todo = Status("Todo", StatusCategory.UNSTARTED)
    fake.add_issue(Issue(IssueKey("OMNI-7"), "Wire the tree", todo, project_id="P1"))
    fake.add_issue(Issue(IssueKey("WEB-3"), "Unscoped", todo, project_id="P9"))

    async def opener(
        config: LocalConfig,
        credentials: KeychainCredentials,
        stack: AsyncExitStack,
        redactor: Redactor,
    ) -> tuple[Tracker, LinearClient | None]:
        """Open the fake tracker.

        Args:
            config: Unused.
            credentials: Unused.
            stack: Unused.
            redactor: Unused.

        Returns:
            The fake tracker and no Linear client.
        """
        del config, credentials, stack, redactor
        return fake, None

    monkeypatch.setattr(local_app, "SystemKeychain", InMemoryKeychain)
    monkeypatch.setattr(local_app, "PROCESS_CREDENTIALS", CredentialCache())
    monkeypatch.setattr(tree, "open_tracker", opener)
    service = LocalConfigService(_install(tmp_path, register=False), {})
    config = service.load()
    state = asyncio.run(read_tracker_state(config, service.manifest(config)))
    teams = {project.project_id: project.team_keys for project in state.projects}
    assert teams == {"P1": frozenset({"OMNI"}), "P9": frozenset()}
    assert [initiative.initiative_id for initiative in state.initiatives] == ["INIT1"]


def test_a_tracker_failure_never_shows_the_tracker_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real reader redacts the tracker token from a failure before the tree shows it."""

    async def failing_opener(
        config: LocalConfig,
        credentials: KeychainCredentials,
        stack: AsyncExitStack,
        redactor: Redactor,
    ) -> tuple[Tracker, LinearClient | None]:
        """Fail the way a tracker that echoes its credential would.

        Args:
            config: Unused.
            credentials: The tracker token's provider.
            stack: Unused.
            redactor: Unused.

        Raises:
            StanduplessError: Always, quoting the token.
        """
        del config, stack, redactor
        secret = credentials.lookup()
        token = "" if secret is None else secret.reveal()
        msg = f"401 for bearer {token}"
        raise StanduplessError(msg)

    monkeypatch.setenv(DEFAULT_TRACKER_CREDENTIAL_ENV[TrackerKind.STANDUPLESS], SECRET)
    monkeypatch.setattr(local_app, "SystemKeychain", InMemoryKeychain)
    monkeypatch.setattr(local_app, "PROCESS_CREDENTIALS", CredentialCache())
    monkeypatch.setattr(tree, "open_tracker", failing_opener)
    body = _client(tmp_path).get("/api/chat/tree").json()
    assert body["error"].startswith("401 for bearer ")
    assert SECRET not in body["error"]
    assert body["root"]["id"] == "hub"
