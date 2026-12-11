"""Tests for the live e2e cleaners and the orphan sweeper against in-memory services."""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from omnissiah.adapters.linear import LinearClient
from omnissiah.adapters.linear.parse import as_object
from omnissiah.core.models import Secret
from tests.e2e.cleaners import GitHubCleaner, LinearCleaner, ProjectRemoval, StanduplessCleaner
from tests.e2e.isolation import (
    LeftoverKind,
    RunNamespace,
    older_than,
    only,
    sweep,
    sweep_until_settled,
)
from tests.e2e.live import (
    STANDUPLESS_SWEEP_KEY_MISSING,
    github_app_tenant,
    github_tenant,
    linear_tenant,
    open_cleaners,
    standupless_tenant,
)
from tests.e2e.sweep import main, run_sweep

pytestmark = [pytest.mark.anyio, pytest.mark.component]

type Json = dict[str, object]

NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)
OLD = RunNamespace.new(NOW - timedelta(days=2))
FRESH = RunNamespace.new(NOW - timedelta(minutes=5))
WORKSPACE = "ws1"
TEAM = "team1"
BASE = f"/api/workspaces/{WORKSPACE}"


def _body(request: httpx.Request) -> Json:
    """Decode a request's JSON body.

    Args:
        request: The request.

    Returns:
        The body.
    """
    decoded: Json = json.loads(request.content)
    return decoded


@dataclass(slots=True)
class StanduplessServer:
    """An in-memory Standupless workspace API, paging issues two at a time.

    Like the real server, the projects listing reads only the first `project_rows`
    project rows, archived ones included, before it drops the archived ones.

    Attributes:
        issues: Issue id to title, in the e2e team.
        foreign: Issue id to title, in another team.
        projects: Project id to name, archived ones included, in row order.
        archived: The ids of the archived projects.
        project_rows: How many project rows the listing reads.
        labels: Label id to name, in the e2e team.
        documents: Document id to title, in the workspace.
        initiatives: Initiative id to name, led by the e2e team.
        seen: Every request's method and path.
        queries: Every listing request's path and query string.
        project_key: The key project deletes must send.
    """

    issues: dict[str, str] = field(default_factory=dict[str, str])
    foreign: dict[str, str] = field(default_factory=dict[str, str])
    projects: dict[str, str] = field(default_factory=dict[str, str])
    archived: set[str] = field(default_factory=set[str])
    project_rows: int = 1000
    labels: dict[str, str] = field(default_factory=dict[str, str])
    documents: dict[str, str] = field(default_factory=dict[str, str])
    initiatives: dict[str, str] = field(default_factory=dict[str, str])
    seen: list[str] = field(default_factory=list[str])
    queries: list[tuple[str, httpx.QueryParams]] = field(
        default_factory=list[tuple[str, httpx.QueryParams]]
    )
    project_key: str = "sl-key"

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Serve one request.

        Args:
            request: The request.

        Returns:
            The response.
        """
        path = request.url.path.removeprefix(BASE)
        self.seen.append(f"{request.method} {path}")
        if request.method == "GET":
            self.queries.append((path, request.url.params))
        deleting_project = request.method == "DELETE" and path.startswith("/projects/")
        key = self.project_key if deleting_project else "sl-key"
        assert request.headers["Authorization"] == f"Bearer {key}"
        if request.method == "DELETE":
            return self._delete(path)
        if request.method == "POST":
            return self._archive(path)
        if path == "/issues":
            return self._issues(request.url.params)
        if path == "/projects":
            return self._projects(request.url.params)
        listings = {
            "/documents": ("documents", "document_id", "title", self.documents),
            "/initiatives": ("initiatives", "initiative_id", "name", self.initiatives),
        }
        if path in listings:
            root, ident, text, store = listings[path]
            if path == "/initiatives":
                assert request.url.params["team_id"] == TEAM
            items = [{ident: key, text: value} for key, value in store.items()]
            return httpx.Response(200, json={root: items, "next_cursor": None})
        rows = [{"id": key, "name": name} for key, name in self.labels.items()]
        return httpx.Response(200, json={"labels": rows})

    def _issues(self, params: httpx.QueryParams) -> httpx.Response:
        """List issues filtered by team and content.

        Args:
            params: The query.

        Returns:
            One page.
        """
        assert params["team_id"] == TEAM
        matching = [
            {"id": key, "title": title}
            for key, title in self.issues.items()
            if params["content"] in title
        ]
        start = int(params.get("cursor", "0"))
        end = start + 2
        cursor = str(end) if end < len(matching) else None
        return httpx.Response(200, json={"issues": matching[start:end], "next_cursor": cursor})

    def _projects(self, params: httpx.QueryParams) -> httpx.Response:
        """List the projects among the first rows, archived ones only when asked.

        Args:
            params: The query.

        Returns:
            Every listed project, in one page.
        """
        include_archived = params.get("include_archived") == "true"
        rows = list(self.projects.items())[: self.project_rows]
        items = [
            {
                "project_id": key,
                "name": name,
                "archived_at": "2026-12-09T00:00:00Z" if key in self.archived else None,
            }
            for key, name in rows
            if include_archived or key not in self.archived
        ]
        return httpx.Response(200, json={"projects": items, "next_cursor": None})

    def _archive(self, path: str) -> httpx.Response:
        """Archive an issue or a project, hiding it from live listings.

        Args:
            path: The issue's or project's archive path.

        Returns:
            200, or 404 if it does not exist.
        """
        kind, _, ident = path.removesuffix("/archive").rpartition("/")
        if kind == "/projects":
            if ident not in self.projects:
                return httpx.Response(404, json={"detail": "not found"})
            self.archived.add(ident)
            return httpx.Response(200, json={})
        assert kind == "/issues"
        if self.issues.pop(ident, None) is None:
            return httpx.Response(404, json={"detail": "not found"})
        return httpx.Response(200, json={})

    def _delete(self, path: str) -> httpx.Response:
        """Delete a project, label, document or initiative; an issue needs an administrator.

        Args:
            path: The object's path.

        Returns:
            204, 403 for an issue, or 404 if the object is already gone.
        """
        kind, _, ident = path.rpartition("/")
        if kind == "/projects":
            self.archived.discard(ident)
        stores = {
            "/projects": self.projects,
            f"/teams/{TEAM}/labels": self.labels,
            "/documents": self.documents,
            "/initiatives": self.initiatives,
        }
        if kind not in stores:
            return httpx.Response(403, json={"detail": "team administrators only"})
        if stores[kind].pop(ident, None) is None:
            return httpx.Response(404, json={"detail": "not found"})
        return httpx.Response(204)


def _standupless(server: StanduplessServer) -> httpx.AsyncClient:
    """Open a client served by the in-memory workspace.

    Args:
        server: The workspace.

    Returns:
        The client.
    """
    return httpx.AsyncClient(
        base_url="https://sl.test",
        headers={"Authorization": "Bearer sl-key"},
        transport=httpx.MockTransport(server.handle),
    )


async def test_standupless_cleaner_lists_only_tagged_objects_across_pages() -> None:
    """Untagged objects are never listed, and every page of issues is read."""
    server = StanduplessServer(
        issues={
            "i1": OLD.title("a"),
            "i2": FRESH.title("b"),
            "i3": OLD.title("c"),
            "i4": "omx-e2e mention without a full tag",
            "i5": "a real ticket",
        },
        projects={"p1": OLD.name("project"), "p2": "Roadmap"},
        labels={"l1": FRESH.name("label"), "l2": "bug"},
        documents={"d1": OLD.title("document"), "d2": "Design notes"},
        initiatives={"n1": FRESH.name("initiative"), "n2": "Q1 goals"},
    )
    async with _standupless(server) as http:
        found = await StanduplessCleaner(http, WORKSPACE, TEAM).leftovers()

    assert {(item.kind, item.ident) for item in found} == {
        (LeftoverKind.ISSUE, "i1"),
        (LeftoverKind.ISSUE, "i2"),
        (LeftoverKind.ISSUE, "i3"),
        (LeftoverKind.PROJECT, "p1"),
        (LeftoverKind.LABEL, "l1"),
        (LeftoverKind.DOCUMENT, "d1"),
        (LeftoverKind.INITIATIVE, "n1"),
    }
    assert server.seen.count("GET /issues") == 2


async def test_a_run_scoped_standupless_cleaner_lists_only_its_runs_live_objects() -> None:
    """The run's tag is the issue filter, and archived projects are not read at all."""
    server = StanduplessServer(
        issues={"i1": OLD.title("a"), "i2": FRESH.title("b"), "i3": OLD.title("c")},
        projects={
            "p1": OLD.name("project"),
            "p2": FRESH.name("project"),
            "p3": FRESH.name("archived project"),
        },
        archived={"p3"},
    )
    async with _standupless(server) as http:
        found = await StanduplessCleaner(http, WORKSPACE, TEAM, run=OLD).leftovers()

    assert {(item.kind, item.ident) for item in found} == {
        (LeftoverKind.ISSUE, "i1"),
        (LeftoverKind.ISSUE, "i3"),
        (LeftoverKind.PROJECT, "p1"),
        (LeftoverKind.PROJECT, "p2"),
    }
    issue_filters = {params["content"] for path, params in server.queries if path == "/issues"}
    assert issue_filters == {OLD.tag}
    project_queries = [params for path, params in server.queries if path == "/projects"]
    assert project_queries
    assert all("include_archived" not in params for params in project_queries)


async def test_an_unscoped_standupless_cleaner_reads_every_run_and_archived_projects() -> None:
    """The sweep's cleaner filters by the tag prefix and asks for archived projects."""
    server = StanduplessServer(issues={"i1": OLD.title("a")})
    async with _standupless(server) as http:
        await StanduplessCleaner(http, WORKSPACE, TEAM).leftovers()

    issue_filters = {params["content"] for path, params in server.queries if path == "/issues"}
    assert issue_filters == {"omx-e2e"}
    project_queries = [params for path, params in server.queries if path == "/projects"]
    assert project_queries
    assert all(params["include_archived"] == "true" for params in project_queries)


async def test_sweeping_standupless_by_age_spares_fresh_runs_and_untagged_objects() -> None:
    """Old runs' issues and projects go; a fresh run and real tickets stay."""
    server = StanduplessServer(
        issues={"i1": OLD.title("a"), "i2": FRESH.title("b"), "i5": "a real ticket"},
        projects={"p1": OLD.name("project"), "p2": "Roadmap"},
        labels={"l1": OLD.name("label")},
        documents={"d1": OLD.title("document"), "d2": "Design notes"},
        initiatives={"n1": OLD.name("initiative"), "n2": FRESH.name("initiative")},
    )
    async with _standupless(server) as http:
        report = await sweep([StanduplessCleaner(http, WORKSPACE, TEAM)], older_than(NOW))

    assert report.ok, report.summary()
    assert server.issues == {"i2": FRESH.title("b"), "i5": "a real ticket"}
    assert server.projects == {"p2": "Roadmap"}
    assert server.labels == {}
    assert server.documents == {"d2": "Design notes"}
    assert server.initiatives == {"n2": FRESH.name("initiative")}
    project_delete = server.seen.index("DELETE /projects/p1")
    assert server.seen.index("POST /issues/i1/archive") < project_delete
    assert server.seen.index("DELETE /documents/d1") < project_delete
    assert server.seen.index("DELETE /initiatives/n1") < project_delete
    assert not any(line.startswith("POST /projects") for line in server.seen)


async def test_standupless_cleaner_deletes_archived_projects_of_old_runs() -> None:
    """Projects an earlier cleaner archived are listed and deleted; untagged ones stay."""
    server = StanduplessServer(
        projects={
            "p1": OLD.name("archived project"),
            "p2": OLD.name("live project"),
            "p3": "Archived roadmap",
            "p4": FRESH.name("archived project"),
        },
        archived={"p1", "p3", "p4"},
    )
    async with _standupless(server) as http:
        report = await sweep([StanduplessCleaner(http, WORKSPACE, TEAM)], older_than(NOW))

    assert report.ok, report.summary()
    assert server.projects == {"p3": "Archived roadmap", "p4": FRESH.name("archived project")}
    assert server.archived == {"p3", "p4"}
    assert [item.ident for item in report.kept] == ["p4"]


async def test_sweeping_until_settled_reaches_projects_past_the_listing_window() -> None:
    """Each pass deletes the old projects in the window, letting the next pass see more."""
    old_projects = {f"p{index}": OLD.name(f"project {index}") for index in range(7)}
    server = StanduplessServer(
        projects={"real": "Roadmap", **old_projects, "fresh": FRESH.name("project")},
        archived=set(old_projects),
        project_rows=3,
    )
    async with _standupless(server) as http:
        cleaner = StanduplessCleaner(http, WORKSPACE, TEAM)
        report = await sweep_until_settled([cleaner], older_than(NOW))

    assert report.ok, report.summary()
    assert server.projects == {"real": "Roadmap", "fresh": FRESH.name("project")}
    assert sorted(item.ident for item in report.removed) == sorted(old_projects)
    assert [item.ident for item in report.kept] == ["fresh"]


async def test_sweeping_until_settled_stops_at_the_first_failing_pass() -> None:
    """A pass that fails ends the sweep and its failures are reported once."""
    server = StanduplessServer(issues={"i1": OLD.title("a")})

    def refuse_archive(request: httpx.Request) -> httpx.Response:
        """Serve the workspace, but refuse every archive.

        Args:
            request: The request.

        Returns:
            The response.
        """
        if request.method == "POST":
            server.seen.append(f"POST {request.url.path.removeprefix(BASE)}")
            return httpx.Response(403, json={"detail": "forbidden"})
        return server.handle(request)

    async with httpx.AsyncClient(
        base_url="https://sl.test",
        headers={"Authorization": "Bearer sl-key"},
        transport=httpx.MockTransport(refuse_archive),
    ) as http:
        cleaner = StanduplessCleaner(http, WORKSPACE, TEAM)
        report = await sweep_until_settled([cleaner], older_than(NOW), passes=5)

    assert len(report.failed) == 1
    assert report.removed == []
    assert server.seen.count("POST /issues/i1/archive") == 1


async def test_a_project_without_administrator_rights_is_a_reported_failure() -> None:
    """A refused project delete lands in the report rather than falling back to archiving."""

    def refuse_delete(request: httpx.Request) -> httpx.Response:
        """Serve one tagged project and refuse to delete it.

        Args:
            request: The request.

        Returns:
            The response.
        """
        if request.method == "DELETE":
            return httpx.Response(403, json={"detail": "team administrators only"})
        return httpx.Response(
            200,
            json={
                "issues": [],
                "projects": [{"project_id": "p1", "name": OLD.name("project")}],
                "labels": [],
                "documents": [],
                "initiatives": [],
            },
        )

    async with httpx.AsyncClient(
        base_url="https://sl.test", transport=httpx.MockTransport(refuse_delete)
    ) as http:
        report = await sweep([StanduplessCleaner(http, WORKSPACE, TEAM)], only(OLD))

    assert [what for what, _ in report.failed] == [f"standupless project {OLD.name('project')}"]
    assert "403" in report.failed[0][1]


async def test_standupless_removal_of_an_already_gone_object_succeeds() -> None:
    """A concurrent sweep deleting the same object first is not a failure."""
    server = StanduplessServer()
    async with _standupless(server) as http:
        cleaner = StanduplessCleaner(http, WORKSPACE, TEAM)
        server.issues["i1"] = OLD.title("a")
        (leftover,) = await cleaner.leftovers()
        server.issues.clear()
        await cleaner.remove(leftover)


async def test_standupless_server_errors_are_reported_not_raised() -> None:
    """A refused archive lands in the report's failures."""

    def refuse(request: httpx.Request) -> httpx.Response:
        """Serve one tagged issue and refuse to archive it.

        Args:
            request: The request.

        Returns:
            The response.
        """
        if request.method == "POST":
            return httpx.Response(403, json={"detail": "forbidden"})
        return httpx.Response(
            200,
            json={
                "issues": [{"id": "i1", "title": OLD.title("a")}],
                "projects": [],
                "labels": [],
                "documents": [],
                "initiatives": [],
            },
        )

    async with httpx.AsyncClient(
        base_url="https://sl.test", transport=httpx.MockTransport(refuse)
    ) as http:
        report = await sweep([StanduplessCleaner(http, WORKSPACE, TEAM)], only(OLD))

    assert not report.ok
    assert "403" in report.failed[0][1]


SWEEP_ENVIRON: Mapping[str, str] = {
    "STANDUPLESS_E2E_API_URL": "https://sl.test",
    "STANDUPLESS_E2E_WORKSPACE_ID": WORKSPACE,
    "STANDUPLESS_E2E_TEAM_ID": TEAM,
    "STANDUPLESS_E2E_API_KEY": "sl-key",
}


def _serve_tenants(monkeypatch: pytest.MonkeyPatch, server: StanduplessServer) -> None:
    """Route every client the live tenants open to the in-memory workspace.

    Args:
        monkeypatch: Restores the real client after the test.
        server: The workspace.
    """
    real = httpx.AsyncClient

    def served(*, base_url: str, headers: Mapping[str, str], timeout: float) -> httpx.AsyncClient:
        """Open a client like the tenant's, served by the workspace.

        Args:
            base_url: The API's base URL.
            headers: The headers, carrying the key.
            timeout: The timeout.

        Returns:
            The client.
        """
        return real(
            base_url=base_url,
            headers=headers,
            timeout=timeout,
            transport=httpx.MockTransport(server.handle),
        )

    monkeypatch.setattr(httpx, "AsyncClient", served)


def _sweep_server() -> StanduplessServer:
    """Build a workspace with an old run's issue and projects, a fresh one and a real one.

    Returns:
        The workspace.
    """
    return StanduplessServer(
        issues={"i1": OLD.title("a")},
        projects={
            "p1": OLD.name("project"),
            "p2": FRESH.name("project"),
            "p3": "Roadmap",
            "p4": "omx-e2e-20240101T000000Z project without a full tag",
        },
        project_key="sweep-key",
    )


async def test_the_sweep_deletes_projects_with_the_sweep_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Old tagged projects go with the sweep key; fresh and untagged ones stay."""
    server = _sweep_server()
    _serve_tenants(monkeypatch, server)
    environ = {**SWEEP_ENVIRON, "STANDUPLESS_E2E_SWEEP_API_KEY": "sweep-key"}

    report = await run_sweep(environ, older_than(NOW, timedelta(hours=2)))

    assert report.ok, report.summary()
    assert server.issues == {}
    assert set(server.projects) == {"p2", "p3", "p4"}
    assert [item.ident for item in report.removed] == ["i1", "p1"]
    assert [item.ident for item in report.kept] == ["p2"]
    assert server.seen.count("DELETE /projects/p1") == 1
    assert STANDUPLESS_SWEEP_KEY_MISSING not in capsys.readouterr().out


async def test_the_sweep_archives_projects_without_the_sweep_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the sweep key old projects are archived with the workspace key, never deleted."""
    server = _sweep_server()
    _serve_tenants(monkeypatch, server)

    report = await run_sweep(
        {**SWEEP_ENVIRON, "STANDUPLESS_E2E_SWEEP_API_KEY": ""}, older_than(NOW, timedelta(hours=2))
    )

    assert report.ok, report.summary()
    assert server.issues == {}
    assert set(server.projects) == {"p1", "p2", "p3", "p4"}
    assert server.archived == {"p1"}
    assert not any(line.startswith("DELETE /projects") for line in server.seen)
    assert [item.ident for item in report.removed] == ["i1", "p1"]
    assert sorted(item.ident for item in report.kept) == ["p1", "p2"]
    assert capsys.readouterr().out == (
        "archiving standupless projects instead of deleting them: "
        "STANDUPLESS_E2E_SWEEP_API_KEY is not set\n"
    )


async def test_an_archiving_cleaner_keeps_projects_archived_already() -> None:
    """A project an earlier pass archived is kept, not archived again."""
    server = StanduplessServer(
        projects={"p1": OLD.name("archived project"), "p2": OLD.name("live project")},
        archived={"p1"},
    )
    async with _standupless(server) as http:
        cleaner = StanduplessCleaner(http, WORKSPACE, TEAM, projects=ProjectRemoval.ARCHIVE)
        report = await sweep_until_settled([cleaner], only(OLD))

    assert report.ok, report.summary()
    assert server.archived == {"p1", "p2"}
    assert [item.ident for item in report.removed] == ["p2"]
    assert server.seen.count("POST /projects/p2/archive") == 1
    assert "POST /projects/p1/archive" not in server.seen


async def test_a_run_teardown_archives_projects_without_the_sweep_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The workspace key may not delete projects, so a run's teardown archives its own."""
    server = StanduplessServer(projects={"p1": OLD.name("project")}, project_key="sweep-key")
    _serve_tenants(monkeypatch, server)

    async with AsyncExitStack() as stack:
        cleaners = await open_cleaners(stack, SWEEP_ENVIRON, run=OLD)
        report = await sweep(cleaners, only(OLD))

    assert report.ok, report.summary()
    assert server.archived == {"p1"}
    assert not any(line.startswith("DELETE /projects") for line in server.seen)
    assert capsys.readouterr().out == ""


async def test_a_run_teardown_deletes_projects_with_the_sweep_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With the sweep key set, a run's teardown deletes its projects with that key."""
    server = StanduplessServer(projects={"p1": OLD.name("project")}, project_key="sweep-key")
    _serve_tenants(monkeypatch, server)
    environ = {**SWEEP_ENVIRON, "STANDUPLESS_E2E_SWEEP_API_KEY": "sweep-key"}

    async with AsyncExitStack() as stack:
        report = await sweep(await open_cleaners(stack, environ, run=OLD), only(OLD))

    assert report.ok, report.summary()
    assert server.projects == {}
    assert capsys.readouterr().out == ""


async def test_a_run_teardown_lists_only_its_own_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cleaners opened for a run remove its objects while reading only its tag."""
    server = StanduplessServer(issues={"i1": OLD.title("a"), "i2": FRESH.title("b")})
    _serve_tenants(monkeypatch, server)

    async with AsyncExitStack() as stack:
        report = await sweep(await open_cleaners(stack, SWEEP_ENVIRON, run=OLD), only(OLD))

    assert report.ok, report.summary()
    assert server.issues == {"i2": FRESH.title("b")}
    assert report.kept == []
    issue_filters = {params["content"] for path, params in server.queries if path == "/issues"}
    assert issue_filters == {OLD.tag}


@dataclass(slots=True)
class LinearServer:
    """An in-memory Linear GraphQL API for the e2e team.

    Attributes:
        issues: Issue id to title.
        projects: Project id to name.
        labels: Label id to name.
        documents: Document id to title.
        initiatives: Initiative id to name.
        operations: Every operation's name and variables.
    """

    issues: dict[str, str] = field(default_factory=dict[str, str])
    projects: dict[str, str] = field(default_factory=dict[str, str])
    labels: dict[str, str] = field(default_factory=dict[str, str])
    documents: dict[str, str] = field(default_factory=dict[str, str])
    initiatives: dict[str, str] = field(default_factory=dict[str, str])
    operations: list[tuple[str, Mapping[str, object]]] = field(
        default_factory=list[tuple[str, Mapping[str, object]]]
    )

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Serve one GraphQL operation, paging one node at a time.

        Args:
            request: The request.

        Returns:
            The response.
        """
        body = _body(request)
        operation = str(body["operationName"])
        typed = as_object(body["variables"], "variables")
        self.operations.append((operation, typed))
        listings = {
            "E2eIssues": ("issues", self.issues, "title"),
            "E2eProjects": ("projects", self.projects, "name"),
            "E2eLabels": ("issueLabels", self.labels, "name"),
            "E2eDocuments": ("documents", self.documents, "title"),
            "E2eInitiatives": ("initiatives", self.initiatives, "name"),
        }
        if operation in listings:
            root, store, key = listings[operation]
            tag = str(typed["tag"])
            nodes = [{"id": ident, key: text} for ident, text in store.items() if tag in text]
            start = int(str(typed.get("after") or "0"))
            more = start + 1 < len(nodes)
            info = {"hasNextPage": more, "endCursor": str(start + 1) if more else None}
            page = {"nodes": nodes[start : start + 1], "pageInfo": info}
            return httpx.Response(200, json={"data": {root: page}})
        deletes = {
            "E2eIssueDelete": ("issueDelete", self.issues),
            "E2eProjectDelete": ("projectDelete", self.projects),
            "E2eLabelDelete": ("issueLabelDelete", self.labels),
            "E2eDocumentDelete": ("documentDelete", self.documents),
            "E2eInitiativeDelete": ("initiativeDelete", self.initiatives),
        }
        mutation, store = deletes[operation]
        removed = store.pop(str(typed["id"]), None) is not None
        return httpx.Response(200, json={"data": {mutation: {"success": removed}}})


async def test_linear_cleaner_sweeps_only_the_selected_run() -> None:
    """The team filter is sent, every page is read, and other runs' objects stay."""
    server = LinearServer(
        issues={"a": OLD.title("x"), "b": FRESH.title("y"), "c": OLD.title("z")},
        projects={"p": OLD.name("project"), "q": "Real project"},
        labels={"l": OLD.name("label")},
        documents={"d": OLD.title("document"), "e": FRESH.title("document"), "f": "Spec"},
        initiatives={"n": OLD.name("initiative"), "m": "Real initiative"},
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(server.handle))
    client = LinearClient(Secret("lin-token"), http=http)
    try:
        report = await sweep([LinearCleaner(client, TEAM)], only(OLD))
    finally:
        await client.aclose()

    assert report.ok, report.summary()
    assert server.issues == {"b": FRESH.title("y")}
    assert server.projects == {"q": "Real project"}
    assert server.labels == {}
    assert server.documents == {"e": FRESH.title("document"), "f": "Spec"}
    assert server.initiatives == {"m": "Real initiative"}
    deletions = [name for name, _ in server.operations if name.endswith("Delete")]
    assert deletions.index("E2eDocumentDelete") < deletions.index("E2eProjectDelete")
    assert deletions.index("E2eInitiativeDelete") < deletions.index("E2eProjectDelete")
    issue_queries = [variables for name, variables in server.operations if name == "E2eIssues"]
    assert len(issue_queries) == 3
    assert all(variables["team"] == TEAM for variables in issue_queries)


async def test_a_run_scoped_linear_cleaner_filters_every_listing_by_its_tag() -> None:
    """Every listing query carries the run's tag, so other runs' objects are never read."""
    server = LinearServer(
        issues={"a": OLD.title("x"), "b": FRESH.title("y")},
        projects={"p": OLD.name("project"), "q": FRESH.name("project")},
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(server.handle))
    client = LinearClient(Secret("lin-token"), http=http)
    try:
        found = await LinearCleaner(client, TEAM, run=OLD).leftovers()
    finally:
        await client.aclose()

    assert {item.ident for item in found} == {"a", "p"}
    tags = {variables["tag"] for _, variables in server.operations if "tag" in variables}
    assert tags == {OLD.tag}


async def test_linear_unsuccessful_deletion_is_a_failure() -> None:
    """A deletion Linear reports as unsuccessful is not counted as removed."""
    server = LinearServer(issues={"a": OLD.title("x")})
    http = httpx.AsyncClient(transport=httpx.MockTransport(server.handle))
    client = LinearClient(Secret("lin-token"), http=http)
    try:
        cleaner = LinearCleaner(client, TEAM)
        (leftover,) = await cleaner.leftovers()
        server.issues.clear()
        with pytest.raises(RuntimeError, match="issueDelete did not succeed"):
            await cleaner.remove(leftover)
    finally:
        await client.aclose()


@dataclass(slots=True)
class GitHubServer:
    """An in-memory sandbox repository.

    Attributes:
        pulls: Open pull request number to head branch.
        branches: Branch names.
        seen: Every request's method and path.
        project_key: The key project deletes must send.
    """

    pulls: dict[int, str] = field(default_factory=dict[int, str])
    branches: set[str] = field(default_factory=set[str])
    seen: list[str] = field(default_factory=list[str])
    project_key: str = "sl-key"

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Serve one request.

        Args:
            request: The request.

        Returns:
            The response.
        """
        path = request.url.path.removeprefix("/repos/o/sandbox")
        self.seen.append(f"{request.method} {path}")
        if request.method == "PATCH":
            assert _body(request) == {"state": "closed"}
            self.pulls.pop(int(path.rpartition("/")[2]))
            return httpx.Response(200, json={})
        if request.method == "DELETE":
            branch = path.removeprefix("/git/refs/heads/")
            if branch not in self.branches:
                return httpx.Response(422, json={"message": "Reference does not exist"})
            self.branches.discard(branch)
            return httpx.Response(204)
        if path == "/pulls":
            pulls = [{"number": key, "head": {"ref": ref}} for key, ref in self.pulls.items()]
            return httpx.Response(200, json=pulls)
        prefix = path.removeprefix("/git/matching-refs/heads/")
        refs = [{"ref": f"refs/heads/{name}"} for name in self.branches if name.startswith(prefix)]
        return httpx.Response(200, json=refs)


async def test_github_cleaner_closes_pull_requests_before_deleting_their_branches() -> None:
    """Tagged pull requests close first; untagged ones and other runs' branches stay."""
    old_branch, fresh_branch = OLD.branch("fix"), FRESH.branch("fix")
    server = GitHubServer(
        pulls={1: old_branch, 2: "feature/real", 3: fresh_branch},
        branches={old_branch, fresh_branch, "main"},
    )
    async with httpx.AsyncClient(
        base_url="https://gh.test", transport=httpx.MockTransport(server.handle)
    ) as http:
        cleaner = GitHubCleaner(http, "o/sandbox")
        report = await sweep([cleaner], only(OLD))
        await cleaner.remove(report.removed[-1])

    assert report.ok, report.summary()
    assert server.pulls == {2: "feature/real", 3: fresh_branch}
    assert server.branches == {fresh_branch, "main"}
    assert server.seen.index("PATCH /pulls/1") < server.seen.index(
        f"DELETE /git/refs/heads/{old_branch}"
    )


async def test_a_run_scoped_github_cleaner_reads_only_its_runs_branches() -> None:
    """The matching-refs prefix is the run's branch directory, not every run's."""
    old_branch, fresh_branch = OLD.branch("fix"), FRESH.branch("fix")
    server = GitHubServer(branches={old_branch, fresh_branch, "main"})
    async with httpx.AsyncClient(
        base_url="https://gh.test", transport=httpx.MockTransport(server.handle)
    ) as http:
        found = await GitHubCleaner(http, "o/sandbox", run=OLD).leftovers()

    assert [item.ident for item in found] == [old_branch]
    assert f"GET /git/matching-refs/heads/{OLD.tag}/" in server.seen


def test_tenants_are_configured_only_when_every_setting_is_present() -> None:
    """A partial configuration counts as absent, so it skips rather than half-runs."""
    full: Mapping[str, str] = {
        "STANDUPLESS_E2E_API_URL": "https://sl.test",
        "STANDUPLESS_E2E_WORKSPACE_ID": WORKSPACE,
        "STANDUPLESS_E2E_TEAM_ID": TEAM,
        "STANDUPLESS_E2E_API_KEY": "sl-key",
        "LINEAR_E2E_CLIENT_ID": "cid",
        "LINEAR_E2E_CLIENT_SECRET": "csecret",
        "OMNISSIAH_E2E_SANDBOX_REPO": "o/sandbox",
        "OMNISSIAH_E2E_GITHUB_TOKEN": "gh-token",
    }
    standupless = standupless_tenant(full)
    assert standupless is not None
    assert standupless.api_key.reveal() == "sl-key"
    assert standupless.team_id == TEAM
    linear = linear_tenant(full)
    assert linear is not None
    assert linear.team_id == ""
    github = github_tenant(full)
    assert github is not None
    assert github.repo == "o/sandbox"
    assert standupless_tenant({**full, "STANDUPLESS_E2E_API_KEY": ""}) is None
    assert linear_tenant({}) is None
    assert github_tenant({"OMNISSIAH_E2E_SANDBOX_REPO": "o/sandbox"}) is None


async def test_open_cleaners_builds_one_per_configured_tenant() -> None:
    """Standupless and GitHub need no network to build; Linear without a team is skipped."""
    environ = {
        "STANDUPLESS_E2E_API_URL": "https://sl.test",
        "STANDUPLESS_E2E_WORKSPACE_ID": WORKSPACE,
        "STANDUPLESS_E2E_TEAM_ID": TEAM,
        "STANDUPLESS_E2E_API_KEY": "sl-key",
        "LINEAR_E2E_CLIENT_ID": "cid",
        "LINEAR_E2E_CLIENT_SECRET": "csecret",
        "OMNISSIAH_E2E_SANDBOX_REPO": "o/sandbox",
        "OMNISSIAH_E2E_GITHUB_TOKEN": "gh-token",
    }
    async with AsyncExitStack() as stack:
        cleaners = await open_cleaners(stack, environ)
        assert [cleaner.system for cleaner in cleaners] == ["standupless", "github"]


APP_ENVIRON: Mapping[str, str] = {
    "OMNISSIAH_E2E_SANDBOX_REPO": "o/sandbox",
    "OMNISSIAH_E2E_GITHUB_APP_ID": "123",
    "OMNISSIAH_E2E_GITHUB_APP_PRIVATE_KEY": "pem",
}


async def test_the_github_app_tenant_needs_repo_id_and_key() -> None:
    """The App tenant is configured only with the repository, App ID and private key."""
    tenant = github_app_tenant(APP_ENVIRON)
    assert tenant is not None
    assert tenant.repo.full_name == "o/sandbox"
    assert tenant.app_id == "123"
    resolved = await tenant.resolve()
    assert resolved is not None
    assert resolved.reveal() == "pem"
    assert github_app_tenant({**APP_ENVIRON, "OMNISSIAH_E2E_GITHUB_APP_PRIVATE_KEY": ""}) is None
    assert github_app_tenant({"OMNISSIAH_E2E_SANDBOX_REPO": "o/sandbox"}) is None


def test_the_github_app_tenant_rejects_a_malformed_repository() -> None:
    """A sandbox repository that is not `owner/name` fails loudly instead of skipping."""
    with pytest.raises(ValueError, match="owner/name"):
        github_app_tenant({**APP_ENVIRON, "OMNISSIAH_E2E_SANDBOX_REPO": "sandbox"})


async def test_open_cleaners_cleans_the_sandbox_as_the_app_without_a_token() -> None:
    """With only App credentials the sandbox still gets a GitHub cleaner."""
    async with AsyncExitStack() as stack:
        cleaners = await open_cleaners(stack, APP_ENVIRON)
        assert [cleaner.system for cleaner in cleaners] == ["github"]


async def test_open_cleaners_builds_one_github_cleaner_when_both_are_set() -> None:
    """A token and App credentials together still clean the sandbox once."""
    environ = {**APP_ENVIRON, "OMNISSIAH_E2E_GITHUB_TOKEN": "gh-token"}
    async with AsyncExitStack() as stack:
        cleaners = await open_cleaners(stack, environ)
        assert [cleaner.system for cleaner in cleaners] == ["github"]


def test_the_sweeper_succeeds_with_nothing_configured(capsys: pytest.CaptureFixture[str]) -> None:
    """With no tenant configured the sweep removes nothing and exits cleanly."""
    assert main(["--max-age-hours", "2"], {}) == 0
    assert capsys.readouterr().out == "removed 0, kept 0, failed 0\n"


def test_the_sweeper_removes_exactly_one_github_run_however_young(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--run` sweeps a cancelled run attempt's objects and leaves every other run's."""
    cancelled = RunNamespace.for_environment(
        {"GITHUB_RUN_ID": "9001", "GITHUB_RUN_ATTEMPT": "2"}, datetime.now(UTC)
    )
    earlier_attempt = RunNamespace.for_environment(
        {"GITHUB_RUN_ID": "9001", "GITHUB_RUN_ATTEMPT": "1"}, datetime.now(UTC)
    )
    server = StanduplessServer(
        issues={"i1": cancelled.title("a"), "i2": earlier_attempt.title("b"), "i3": OLD.title("c")},
        projects={"p1": cancelled.name("project"), "p2": FRESH.name("project")},
        project_key="sweep-key",
    )
    _serve_tenants(monkeypatch, server)
    environ = {**SWEEP_ENVIRON, "STANDUPLESS_E2E_SWEEP_API_KEY": "sweep-key"}

    assert main(["--run", "9001-2"], environ) == 0

    assert set(server.issues) == {"i2", "i3"}
    assert set(server.projects) == {"p2"}
    assert capsys.readouterr().out.startswith("removed 2, kept ")


@pytest.mark.parametrize("run", ["9001", "9001-0", "0-1", "abc-1", "9001-2-3", ""])
def test_the_sweeper_refuses_a_run_that_is_not_a_github_run_attempt(run: str) -> None:
    """A malformed `--run` is refused before anything is listed."""
    with pytest.raises(SystemExit) as refused:
        main(["--run", run], {})
    assert refused.value.code == 2


def test_the_sweeper_takes_a_run_or_an_age_but_not_both() -> None:
    """`--run` and `--max-age-hours` are alternative selections."""
    with pytest.raises(SystemExit) as refused:
        main(["--run", "9001-2", "--max-age-hours", "24"], {})
    assert refused.value.code == 2


def test_the_sweeper_refuses_an_age_a_run_in_flight_could_have() -> None:
    """An age under two hours is refused before anything is listed."""
    with pytest.raises(SystemExit) as refused:
        main(["--max-age-hours", "1.5"], {})
    assert refused.value.code == 2
