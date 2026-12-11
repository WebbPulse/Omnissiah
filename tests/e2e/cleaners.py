"""Cleaners that find and remove what e2e runs left on each live service.

Each cleaner lists only objects whose title, name or branch carries a well-formed run
tag, inside the e2e tenant it was built for: the Standupless `omnissiah-e2e` team and the
documents and initiatives of its workspace, the Linear e2e team and workspace, or the
sandbox GitHub repository. An untagged object is never listed,
so nothing else in those tenants can be removed.

A cleaner built for one run passes that run's tag to every server-side filter, so a
test's teardown reads only its own run's objects however many other runs left behind.
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING, Final
from urllib.parse import quote

import anyio

from omnissiah.adapters.linear.parse import (
    as_list,
    as_object,
    connection_next_cursor,
    connection_nodes,
    field_object,
    field_optional_str,
    field_str,
)
from tests.e2e.isolation import (
    TAG_PREFIX,
    Leftover,
    LeftoverKeptError,
    LeftoverKind,
    RunNamespace,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    import httpx

    from omnissiah.adapters.linear import LinearClient

PAGE_LIMIT: Final = 100
STANDUPLESS: Final = "standupless"
LINEAR: Final = "linear"
GITHUB: Final = "github"


class ProjectRemoval(Enum):
    """How a Standupless cleaner removes a tagged project.

    Deleting a project needs an administrator of its team, which the workspace key
    is not, so a cleaner without a key allowed to delete archives instead. An
    archived project drops out of the live listing every run teardown reads, and a
    later sweep with the delete key still finds and deletes it.
    """

    DELETE = "delete"
    ARCHIVE = "archive"


LINEAR_ISSUES: Final = """
query E2eIssues($team: ID!, $tag: String!, $after: String) {
  issues(first: 100, after: $after, filter: {team: {id: {eq: $team}}, title: {contains: $tag}}) {
    nodes { id title }
    pageInfo { hasNextPage endCursor }
  }
}
"""
LINEAR_PROJECTS: Final = """
query E2eProjects($tag: String!, $after: String) {
  projects(first: 100, after: $after, filter: {name: {contains: $tag}}) {
    nodes { id name }
    pageInfo { hasNextPage endCursor }
  }
}
"""
LINEAR_LABELS: Final = """
query E2eLabels($tag: String!, $after: String) {
  issueLabels(first: 100, after: $after, filter: {name: {contains: $tag}}) {
    nodes { id name }
    pageInfo { hasNextPage endCursor }
  }
}
"""
LINEAR_DOCUMENTS: Final = """
query E2eDocuments($tag: String!, $after: String) {
  documents(first: 100, after: $after, filter: {title: {contains: $tag}}) {
    nodes { id title }
    pageInfo { hasNextPage endCursor }
  }
}
"""
LINEAR_INITIATIVES: Final = """
query E2eInitiatives($tag: String!, $after: String) {
  initiatives(first: 100, after: $after, filter: {name: {contains: $tag}}) {
    nodes { id name }
    pageInfo { hasNextPage endCursor }
  }
}
"""
LINEAR_DELETES: Final = {
    LeftoverKind.ISSUE: ("E2eIssueDelete", "issueDelete"),
    LeftoverKind.DOCUMENT: ("E2eDocumentDelete", "documentDelete"),
    LeftoverKind.INITIATIVE: ("E2eInitiativeDelete", "initiativeDelete"),
    LeftoverKind.PROJECT: ("E2eProjectDelete", "projectDelete"),
    LeftoverKind.LABEL: ("E2eLabelDelete", "issueLabelDelete"),
}


def _listing_tag(run: RunNamespace | None) -> str:
    """The text a cleaner's server-side filters must contain.

    Args:
        run: The one run the cleaner lists, or None for every run.

    Returns:
        The run's tag, or the prefix every run's tag starts with.
    """
    return TAG_PREFIX if run is None else run.tag


def _tagged(system: str, kind: LeftoverKind, ident: str, label: str) -> Leftover | None:
    """Build a leftover from an object, if its label carries a run tag.

    Args:
        system: The service.
        kind: What the object is.
        ident: Its id.
        label: Its title, name or branch.

    Returns:
        The leftover, or None if the label holds no well-formed tag.
    """
    run = RunNamespace.find(label)
    return None if run is None else Leftover(system, kind, ident, label, run)


def _json(response: httpx.Response) -> object:
    """Fail on an error status, then decode a JSON body.

    Args:
        response: The response.

    Returns:
        The decoded body.
    """
    response.raise_for_status()
    decoded: object = response.json()
    return decoded


class StanduplessCleaner:
    """Archives tagged issues and projects, and deletes tagged labels, documents and initiatives.

    Projects are deleted instead of archived when the cleaner holds a key allowed to.
    """

    def __init__(  # noqa: PLR0913
        self,
        http: httpx.AsyncClient,
        workspace_id: str,
        team_id: str,
        project_http: httpx.AsyncClient | None = None,
        *,
        projects: ProjectRemoval = ProjectRemoval.DELETE,
        run: RunNamespace | None = None,
    ) -> None:
        """Create a cleaner.

        Args:
            http: A client whose base URL is the API and that sends the e2e API key.
            workspace_id: The e2e workspace.
            team_id: The e2e team, the only one the cleaner lists issues and labels in.
            project_http: A client that deletes projects with a key allowed to, or
                None to delete them through `http`.
            projects: Whether tagged projects are deleted or archived. An archiving
                cleaner keeps a project that is archived already.
            run: The one run to list, or None for every run. A run's listing leaves
                archived projects out, because a project the run archived is done with.
        """
        self._http = http
        self._tag = _listing_tag(run)
        self._include_archived = run is None
        self._project_http = http if project_http is None else project_http
        self._projects = projects
        self._archived_projects: set[str] = set()
        self._team_id = team_id
        self._base = f"/api/workspaces/{quote(workspace_id, safe='')}"

    @property
    def system(self) -> str:
        """The service's name."""
        return STANDUPLESS

    async def _pages(
        self, path: str, field: str, params: Mapping[str, str]
    ) -> list[Mapping[str, object]]:
        """Read every page of a cursor-paged listing.

        Args:
            path: The listing's path under the workspace.
            field: The field holding each page's items.
            params: The query for every page.

        Returns:
            The items of every page.
        """
        items: list[Mapping[str, object]] = []
        cursor: str | None = None
        while True:
            query = dict(params) | ({"cursor": cursor} if cursor else {})
            body = as_object(_json(await self._http.get(f"{self._base}{path}", params=query)), path)
            items.extend(as_object(item, field) for item in as_list(body.get(field), field))
            cursor = field_optional_str(body, "next_cursor")
            if not cursor:
                return items

    async def leftovers(self) -> list[Leftover]:
        """List the tagged issues, projects, labels, documents and initiatives.

        For every run, projects are listed archived ones included, so a deleting
        cleaner finds and deletes the projects earlier runs archived too.

        Returns:
            The tagged objects.
        """
        limit = str(PAGE_LIMIT)
        issues = await self._pages(
            "/issues", "issues", {"team_id": self._team_id, "content": self._tag, "limit": limit}
        )
        project_query = {"limit": limit} | (
            {"include_archived": "true"} if self._include_archived else {}
        )
        projects = await self._pages("/projects", "projects", project_query)
        self._archived_projects = {
            field_str(row, "project_id")
            for row in projects
            if field_optional_str(row, "archived_at") is not None
        }
        documents = await self._pages("/documents", "documents", {})
        initiatives = await self._pages(
            "/initiatives", "initiatives", {"team_id": self._team_id, "limit": limit}
        )
        labels = as_object(
            _json(
                await self._http.get(f"{self._base}/teams/{quote(self._team_id, safe='')}/labels")
            ),
            "labels",
        )
        found = [
            *(
                _tagged(
                    STANDUPLESS, LeftoverKind.ISSUE, field_str(row, "id"), field_str(row, "title")
                )
                for row in issues
            ),
            *(
                _tagged(
                    STANDUPLESS,
                    LeftoverKind.PROJECT,
                    field_str(row, "project_id"),
                    field_str(row, "name"),
                )
                for row in projects
            ),
            *(
                _tagged(
                    STANDUPLESS, LeftoverKind.LABEL, field_str(row, "id"), field_str(row, "name")
                )
                for row in (
                    as_object(item, "label") for item in as_list(labels.get("labels"), "labels")
                )
            ),
            *(
                _tagged(
                    STANDUPLESS,
                    LeftoverKind.DOCUMENT,
                    field_str(row, "document_id"),
                    field_str(row, "title"),
                )
                for row in documents
            ),
            *(
                _tagged(
                    STANDUPLESS,
                    LeftoverKind.INITIATIVE,
                    field_str(row, "initiative_id"),
                    field_str(row, "name"),
                )
                for row in initiatives
            ),
        ]
        return [leftover for leftover in found if leftover is not None]

    async def remove(self, leftover: Leftover) -> None:
        """Archive a tagged issue or project, or delete a tagged label, document or initiative.

        An issue is archived because deleting one needs its creator or a team
        administrator. A project is deleted when the cleaner holds a key allowed to,
        an administrator of its team, which leaves its issues in place; otherwise it
        is archived, which the workspace key may do.

        Args:
            leftover: The object.

        Raises:
            LeftoverKeptError: If it is a project this archiving cleaner found
                archived already.
        """
        ident = quote(leftover.ident, safe="")
        if leftover.kind is LeftoverKind.LABEL:
            path = f"{self._base}/teams/{quote(self._team_id, safe='')}/labels/{ident}"
            response = await self._http.delete(path)
        elif leftover.kind is LeftoverKind.DOCUMENT:
            response = await self._http.delete(f"{self._base}/documents/{ident}")
        elif leftover.kind is LeftoverKind.INITIATIVE:
            response = await self._http.delete(f"{self._base}/initiatives/{ident}")
        elif leftover.kind is LeftoverKind.PROJECT:
            response = await self._remove_project(leftover.ident)
        else:
            response = await self._http.post(f"{self._base}/issues/{ident}/archive")
        if response.status_code != 404:
            response.raise_for_status()

    async def _remove_project(self, project_id: str) -> httpx.Response:
        """Delete or archive one tagged project.

        Args:
            project_id: The project.

        Returns:
            The server's answer.

        Raises:
            LeftoverKeptError: If this cleaner archives and the project is archived.
        """
        path = f"{self._base}/projects/{quote(project_id, safe='')}"
        if self._projects is ProjectRemoval.DELETE:
            return await self._project_http.delete(path)
        if project_id in self._archived_projects:
            msg = "project is archived already"
            raise LeftoverKeptError(msg)
        return await self._http.post(f"{path}/archive")


class LinearCleaner:
    """Removes tagged issues, documents, initiatives, projects and labels from Linear e2e."""

    def __init__(
        self, client: LinearClient, team_id: str, *, run: RunNamespace | None = None
    ) -> None:
        """Create a cleaner.

        Args:
            client: A client acting as the e2e app actor.
            team_id: The e2e team, the only one the cleaner lists issues in.
            run: The one run to list, or None for every run.
        """
        self._client = client
        self._team_id = team_id
        self._tag = _listing_tag(run)

    @property
    def system(self) -> str:
        """The service's name."""
        return LINEAR

    async def _nodes(
        self, operation: str, query: str, root: str, variables: Mapping[str, str]
    ) -> list[Mapping[str, object]]:
        """Read every page of a connection.

        Args:
            operation: The query's operation name.
            query: The query.
            root: The connection's field.
            variables: The variables for every page.

        Returns:
            Every node.
        """
        nodes: list[Mapping[str, object]] = []
        after: str | None = None
        while True:
            data = await self._client.execute(operation, query, {**variables, "after": after})
            nodes.extend(connection_nodes(data, root))
            after = connection_next_cursor(data, root)
            if after is None:
                return nodes

    async def leftovers(self) -> list[Leftover]:
        """List the team's tagged issues and the workspace's other tagged objects.

        Returns:
            The tagged objects.
        """
        tagged = {"tag": self._tag}
        listings: dict[str, list[Mapping[str, object]]] = {}

        async def collect(
            operation: str, query: str, root: str, variables: Mapping[str, str]
        ) -> None:
            """Read one connection into the listings, keyed by its root field.

            Args:
                operation: The query's operation name.
                query: The query.
                root: The connection's field.
                variables: The variables for every page.
            """
            listings[root] = await self._nodes(operation, query, root, variables)

        async with anyio.create_task_group() as group:
            group.start_soon(
                collect, "E2eIssues", LINEAR_ISSUES, "issues", {"team": self._team_id} | tagged
            )
            group.start_soon(collect, "E2eProjects", LINEAR_PROJECTS, "projects", tagged)
            group.start_soon(collect, "E2eLabels", LINEAR_LABELS, "issueLabels", tagged)
            group.start_soon(collect, "E2eDocuments", LINEAR_DOCUMENTS, "documents", tagged)
            group.start_soon(collect, "E2eInitiatives", LINEAR_INITIATIVES, "initiatives", tagged)
        issues, projects, labels = listings["issues"], listings["projects"], listings["issueLabels"]
        documents, initiatives = listings["documents"], listings["initiatives"]
        found = [
            *(
                _tagged(LINEAR, LeftoverKind.ISSUE, field_str(node, "id"), field_str(node, "title"))
                for node in issues
            ),
            *(
                _tagged(
                    LINEAR, LeftoverKind.PROJECT, field_str(node, "id"), field_str(node, "name")
                )
                for node in projects
            ),
            *(
                _tagged(LINEAR, LeftoverKind.LABEL, field_str(node, "id"), field_str(node, "name"))
                for node in labels
            ),
            *(
                _tagged(
                    LINEAR, LeftoverKind.DOCUMENT, field_str(node, "id"), field_str(node, "title")
                )
                for node in documents
            ),
            *(
                _tagged(
                    LINEAR, LeftoverKind.INITIATIVE, field_str(node, "id"), field_str(node, "name")
                )
                for node in initiatives
            ),
        ]
        return [leftover for leftover in found if leftover is not None]

    async def remove(self, leftover: Leftover) -> None:
        """Delete one tagged object; a deleted issue goes to Linear's trash.

        Args:
            leftover: The object.

        Raises:
            RuntimeError: If Linear reports the deletion did not succeed.
        """
        operation, mutation = LINEAR_DELETES[leftover.kind]
        query = f"mutation {operation}($id: String!) {{ {mutation}(id: $id) {{ success }} }}"
        data = await self._client.execute(operation, query, {"id": leftover.ident})
        if field_object(data, mutation).get("success") is not True:
            msg = f"Linear {mutation} did not succeed"
            raise RuntimeError(msg)


class GitHubCleaner:
    """Closes tagged pull requests and deletes tagged branches in the sandbox repository."""

    def __init__(
        self, http: httpx.AsyncClient, repo: str, *, run: RunNamespace | None = None
    ) -> None:
        """Create a cleaner.

        Args:
            http: A client whose base URL is the GitHub API and that sends a token
                allowed to write the sandbox repository's contents and pull requests.
            repo: The sandbox repository, as `owner/name`.
            run: The one run to list, or None for every run.
        """
        self._http = http
        self._repo = repo
        self._ref_prefix = f"{TAG_PREFIX}-" if run is None else f"{run.tag}/"

    @property
    def system(self) -> str:
        """The service's name."""
        return GITHUB

    async def leftovers(self) -> list[Leftover]:
        """List open pull requests from tagged branches, and the tagged branches.

        Returns:
            The tagged objects.
        """
        pulls = as_list(
            _json(
                await self._http.get(
                    f"/repos/{self._repo}/pulls", params={"state": "open", "per_page": PAGE_LIMIT}
                )
            ),
            "pulls",
        )
        refs = as_list(
            _json(
                await self._http.get(
                    f"/repos/{self._repo}/git/matching-refs/heads/{self._ref_prefix}"
                )
            ),
            "refs",
        )
        found: list[Leftover | None] = []
        for item in pulls:
            pull = as_object(item, "pull")
            head = field_str(field_object(pull, "head"), "ref")
            number = pull.get("number")
            if isinstance(number, int):
                found.append(_tagged(GITHUB, LeftoverKind.PULL_REQUEST, str(number), head))
        for item in refs:
            ref = field_str(as_object(item, "ref"), "ref").removeprefix("refs/heads/")
            found.append(_tagged(GITHUB, LeftoverKind.BRANCH, ref, ref))
        return [leftover for leftover in found if leftover is not None]

    async def remove(self, leftover: Leftover) -> None:
        """Close a tagged pull request, or delete a tagged branch.

        Args:
            leftover: The object.
        """
        if leftover.kind is LeftoverKind.PULL_REQUEST:
            response = await self._http.patch(
                f"/repos/{self._repo}/pulls/{leftover.ident}", json={"state": "closed"}
            )
        else:
            response = await self._http.delete(
                f"/repos/{self._repo}/git/refs/heads/{quote(leftover.ident, safe='/')}"
            )
        if response.status_code not in {404, 422}:
            response.raise_for_status()
