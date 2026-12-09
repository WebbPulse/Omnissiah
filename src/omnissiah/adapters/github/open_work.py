"""An `OpenWork` check over GitHub: whether an SME still has a pull request of its own open.

An SME's own pull request is one the App opened, from a branch of the same repository,
that changes files the SME's manifest scope owns. Ownership is decided by the same router
the poller uses, so the SME this check re-wakes is the one the poller wakes for the pull
request's reviews and checks. Only repositories the SME's scope names are asked, and only
open pull requests count, so a merged or closed one, a fork, a human's, or another SME's
leaves the SME without open work here.

Every request carries a read-only installation token scoped to one repository.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

from omnissiah.adapters.github._payload import (
    GitHubApiError,
    as_list,
    as_object,
    get_id,
    get_int,
    get_object,
    get_optional_object,
    get_optional_str,
    get_str,
)
from omnissiah.adapters.github.auth import GITHUB_API_URL, GITHUB_API_VERSION, RepoRef
from omnissiah.adapters.github.poller import PAGE_SIZE, READ_PERMISSIONS, manifest_router
from omnissiah.core.registry import sme_id

if TYPE_CHECKING:
    from collections.abc import Mapping

    import httpx

    from omnissiah.adapters.github.auth import GitHubAppAuth
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import AgentId


class GitHubOpenPullRequests:
    """Report whether an SME has an open pull request of its own, as an `OpenWork` check."""

    def __init__(
        self,
        manifest: Manifest,
        app: GitHubAppAuth,
        *,
        app_slug: str,
        client: httpx.AsyncClient,
        api_url: str = GITHUB_API_URL,
    ) -> None:
        """Configure the check.

        Args:
            manifest: The scope manifest, naming each SME's repositories and paths.
            app: The App whose read-only installation tokens authenticate every request.
            app_slug: The App's slug, so that only pull requests the App opened count.
            client: The HTTP client to call GitHub with.
            api_url: The GitHub REST API root, for GitHub Enterprise Server.
        """
        self._manifest = manifest
        self._router = manifest_router(manifest)
        self._app = app
        self._login = f"{app_slug}[bot]"
        self._client = client
        self._api_root = f"{api_url.rstrip('/')}/"
        self._auths: dict[str, httpx.Auth] = {}
        self._owners: dict[tuple[str, int, str], frozenset[AgentId]] = {}

    async def __call__(self, agent_id: AgentId) -> bool:
        """Check one SME now.

        Args:
            agent_id: The SME whose turn completed.

        Returns:
            True if a repository the SME's scope names has an open pull request the App
            opened that changes files the SME owns.

        Raises:
            GitHubApiError: If GitHub answers with an error status or an unexpected payload.
        """
        for repo in self._repos_of(agent_id):
            for item in await self._paginate(repo, "pulls", {"state": "open"}, "pull requests"):
                pull = as_object(item, "pull request")
                if self._is_own(pull) and agent_id in await self._owners_of(repo, pull):
                    return True
        return False

    def _repos_of(self, agent_id: AgentId) -> list[RepoRef]:
        """List the repositories an SME's manifest scope names.

        Args:
            agent_id: The SME.

        Returns:
            The repositories, sorted by full name, or none if no scope is the SME's.
        """
        names = {
            rule.repo
            for scope in self._manifest.scopes
            if sme_id(scope.tracker) == agent_id
            for rule in scope.repos
        }
        return [RepoRef.parse(name) for name in sorted(names)]

    def _is_own(self, pull: Mapping[str, object]) -> bool:
        """Tell whether the App opened a pull request from a branch of the same repository.

        Args:
            pull: The pull request object.

        Returns:
            True if the App is its author and its head is not a fork.
        """
        if get_id(get_object(pull, "user"), "login") != self._login:
            return False
        head_repo = get_optional_object(get_object(pull, "head"), "repo")
        base_repo = get_object(get_object(pull, "base"), "repo")
        return head_repo is not None and get_int(head_repo, "id") == get_int(base_repo, "id")

    async def _owners_of(self, repo: RepoRef, pull: Mapping[str, object]) -> frozenset[AgentId]:
        """Find the SMEs that own a pull request at its head commit, once per commit.

        Args:
            repo: The repository.
            pull: The pull request object.

        Returns:
            The owning SMEs, from the router over the files the pull request changes.
        """
        number = get_int(pull, "number")
        head_sha = get_str(get_object(pull, "head"), "sha")
        cache_key = (repo.full_name, number, head_sha)
        cached = self._owners.get(cache_key)
        if cached is not None:
            return cached
        files = await self._paginate(repo, f"pulls/{number}/files", {}, "files")
        paths = [get_str(as_object(item, "file"), "filename") for item in files]
        owners = self._router(repo, paths)
        self._owners[cache_key] = owners
        return owners

    async def _paginate(
        self, repo: RepoRef, path: str, params: Mapping[str, str], what: str
    ) -> list[object]:
        """Read every page of a repository list endpoint by following its `next` links.

        Args:
            repo: The repository.
            path: The path under the repository.
            params: Query parameters for the first page.
            what: What the items are, for error messages.

        Returns:
            The items of every page, in order.

        Raises:
            GitHubApiError: If GitHub answers with an error status, or a `next` link
                points outside the API, where the token must not go.
        """
        items: list[object] = []
        url: str | None = f"{self._api_root}repos/{repo.owner}/{repo.name}/{path}"
        page_params: Mapping[str, str] | None = {**params, "per_page": str(PAGE_SIZE)}
        while url is not None:
            if not url.startswith(self._api_root):
                msg = "refusing to send the installation token outside the GitHub API"
                raise GitHubApiError(msg)
            response = await self._client.get(
                url,
                params=page_params,
                auth=self._auth(repo),
                headers={
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": GITHUB_API_VERSION,
                },
            )
            _raise_for_status(response, f"GET {path}")
            items.extend(as_list(response.json(), what))
            url = response.links.get("next", {}).get("url")
            page_params = None
        return items

    def _auth(self, repo: RepoRef) -> httpx.Auth:
        """Get the read-only auth for a repository, built once.

        Args:
            repo: The repository.

        Returns:
            An auth that sends a read-only installation token scoped to the repository.
        """
        auth = self._auths.get(repo.full_name)
        if auth is None:
            auth = self._app.httpx_auth(repo, permissions=READ_PERMISSIONS)
            self._auths[repo.full_name] = auth
        return auth


def _raise_for_status(response: httpx.Response, what: str) -> None:
    """Fail on an error status, without echoing anything but GitHub's own message.

    Args:
        response: The response.
        what: The request, for the error message.

    Raises:
        GitHubApiError: If the status is 400 or above.
    """
    if response.status_code < HTTPStatus.BAD_REQUEST:
        return
    detail = ""
    try:
        detail = get_optional_str(as_object(response.json(), "error"), "message") or ""
    except (ValueError, GitHubApiError):
        detail = ""
    msg = f"GitHub {what} failed with {response.status_code}" + (f": {detail}" if detail else "")
    raise GitHubApiError(msg, status_code=response.status_code)
