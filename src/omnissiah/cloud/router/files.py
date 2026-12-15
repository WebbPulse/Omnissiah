"""What the router reads of a pull request through the GitHub App: its files and checks.

The router reads a pull request's files to route it by the paths it touches. It acts as
the GitHub App, whose private key the router reads from SSM Parameter Store, and mints its
tokens with `GitHubAppAuth`, narrowed to reading pull requests and contents of the one
repository. The files are read with `GitHubForge.list_files`, which follows every page.

The router also lists the check runs on a pull request's head, every page of them, with a
token narrowed to reading checks, to confirm that every check on the head passed before it
delivers a `ci_passed` (`omnissiah.adapters.github.normalize.head_checks_change`).

A `FilesSource` opens one `PullRequestFiles` per invocation, since an HTTP client cannot
outlive the event loop it was made on, and `ChangedFiles` caches each pull request's files
by head commit for that invocation, so a batch of changes to one pull request reads its
files once. Check runs are never cached: a later change in the batch may be the run that
turned the head green.
"""

from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Protocol

import httpx

from omnissiah.adapters.aws.parameter_store import ParameterStoreError, ParameterStoreReader
from omnissiah.adapters.github._payload import GitHubApiError, as_list, as_object
from omnissiah.adapters.github.auth import (
    GITHUB_API_URL,
    GITHUB_API_VERSION,
    PAGE_SIZE,
    GitHubAppAuth,
    GitHubAuthError,
    RepoRef,
)
from omnissiah.adapters.github.forge import GitHubForge
from omnissiah.adapters.github.permissions import narrowed

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager

    from omnissiah.adapters.aws.parameter_store import ParameterStoreClient
    from omnissiah.adapters.github.auth import PermissionLevel, PrivateKeySource
    from omnissiah.core.models import Secret
    from omnissiah.observability.redaction import Redactor

logger = logging.getLogger(__name__)

ROUTER_PERMISSIONS: Final[Mapping[str, PermissionLevel]] = narrowed(
    pull_requests="read", contents="read"
)
CHECK_PERMISSIONS: Final[Mapping[str, PermissionLevel]] = narrowed(checks="read")
HTTP_TIMEOUT_SECONDS: Final = 5.0

_SHA: Final = re.compile(r"[0-9a-fA-F]{7,64}")


class PullRequestFilesError(Exception):
    """A pull request's files or checks could not be read."""


class PullRequestFiles(Protocol):
    """Lists the files a pull request changes and the check runs on a commit."""

    async def list_check_runs(self, repo: str, head_sha: str) -> Sequence[Mapping[str, object]]:
        """List every check run on a commit, as GitHub's REST API returns them.

        Args:
            repo: The repository, as `owner/name`.
            head_sha: The commit.

        Returns:
            The check run objects, every page of them.

        Raises:
            PullRequestFilesError: If the check runs cannot be read.
        """
        ...

    async def list_files(self, repo: str, number: int) -> Sequence[str]:
        """List the files a pull request changes.

        Args:
            repo: The repository, as `owner/name`.
            number: The pull request number.

        Returns:
            Repository-relative paths, every page of them.

        Raises:
            PullRequestFilesError: If the files cannot be read.
        """
        ...


class FilesSource(Protocol):
    """Opens a `PullRequestFiles` for the life of one invocation."""

    def session(self) -> AbstractAsyncContextManager[PullRequestFiles]:
        """Open a session.

        Returns:
            A context that yields the session and closes it on exit.
        """
        ...


type _CacheKey = tuple[str, int, str | None]
type _CheckRuns = tuple[Mapping[str, object], ...]


@dataclass(slots=True)
class ChangedFiles:
    """Caches each pull request's files by head commit, for one invocation.

    A failed read is cached too, so a batch does not retry a pull request it already
    failed to read.

    Attributes:
        source: Where the files are read from.
    """

    source: PullRequestFiles
    _cache: dict[_CacheKey, tuple[str, ...] | None] = field(
        default_factory=dict[_CacheKey, "tuple[str, ...] | None"]
    )

    async def of(self, repo: str, number: int, head_sha: str | None) -> tuple[str, ...] | None:
        """Read a pull request's files, once per head commit.

        Args:
            repo: The repository, as `owner/name`, matched case-insensitively.
            number: The pull request number.
            head_sha: The pull request's head commit, or None when the change does not
                name it.

        Returns:
            The files, or None when they cannot be read.
        """
        key: _CacheKey = (repo.casefold(), number, head_sha)
        if key in self._cache:
            return self._cache[key]
        try:
            files: tuple[str, ...] | None = tuple(await self.source.list_files(repo, number))
        except PullRequestFilesError as error:
            logger.warning("cannot read the files of %s#%d: %s", repo, number, error)
            files = None
        self._cache[key] = files
        return files

    async def check_runs(self, repo: str, head_sha: str) -> _CheckRuns | None:
        """Read every check run on a commit, afresh on each call.

        Args:
            repo: The repository, as `owner/name`.
            head_sha: The commit.

        Returns:
            The check run objects, or None when they cannot be read.
        """
        try:
            return tuple(await self.source.list_check_runs(repo, head_sha))
        except PullRequestFilesError as error:
            logger.warning("cannot read the check runs on %s@%s: %s", repo, head_sha, error)
            return None


@dataclass(frozen=True, slots=True)
class ParameterStorePrivateKey:
    """Reads the GitHub App's private key from a SecureString parameter on every resolve.

    Attributes:
        client: An SSM client.
        name: The parameter's name or ARN.
    """

    client: ParameterStoreClient
    name: str

    async def resolve(self) -> Secret | None:
        """Read the private key.

        Returns:
            The PEM-encoded private key.

        Raises:
            GitHubAuthError: If the parameter cannot be read or holds no string.
        """
        try:
            return await ParameterStoreReader(self.client).read(self.name)
        except ParameterStoreError as error:
            raise GitHubAuthError(str(error)) from None


@dataclass(frozen=True, slots=True)
class GitHubPullRequestFiles:
    """Lists a pull request's files as the GitHub App, with read-only tokens.

    Attributes:
        app: The App whose installation tokens authenticate each request.
        client: The HTTP client to call GitHub with.
        api_url: The GitHub REST API root.
    """

    app: GitHubAppAuth
    client: httpx.AsyncClient
    api_url: str = GITHUB_API_URL

    async def list_files(self, repo: str, number: int) -> Sequence[str]:
        """List the files a pull request changes.

        Args:
            repo: The repository, as `owner/name`.
            number: The pull request number.

        Returns:
            Repository-relative paths, every page of them; a rename lists both paths.

        Raises:
            PullRequestFilesError: If the repository name is malformed, the App is not
                installed on it, or GitHub fails or has no such pull request.
        """
        try:
            forge = GitHubForge(
                RepoRef.parse(repo),
                self.app,
                client=self.client,
                api_url=self.api_url,
                permissions=ROUTER_PERMISSIONS,
            )
            return await forge.list_files(number)
        except KeyError:
            msg = f"{repo} has no pull request {number}"
            raise PullRequestFilesError(msg) from None
        except (ValueError, GitHubApiError, httpx.HTTPError) as error:
            msg = f"{type(error).__name__}: {error}"
            raise PullRequestFilesError(msg) from None

    async def list_check_runs(self, repo: str, head_sha: str) -> Sequence[Mapping[str, object]]:
        """List every check run on a commit, following each page's `next` link.

        Args:
            repo: The repository, as `owner/name`.
            head_sha: The commit.

        Returns:
            The check run objects, every page of them.

        Raises:
            PullRequestFilesError: If the repository name or commit is malformed, the App
                is not installed on the repository, a page link leaves the API, or GitHub
                fails or answers with a malformed page.
        """
        if _SHA.fullmatch(head_sha) is None:
            msg = "the head commit is not a SHA"
            raise PullRequestFilesError(msg)
        try:
            ref = RepoRef.parse(repo)
        except ValueError as error:
            raise PullRequestFilesError(str(error)) from None
        url: str | None = (
            f"{self.api_url}/repos/{ref.owner}/{ref.name}/commits/{head_sha}/check-runs"
        )
        params: Mapping[str, str] | None = {"per_page": str(PAGE_SIZE)}
        runs: list[Mapping[str, object]] = []
        while url is not None:
            if not url.startswith(f"{self.api_url}/"):
                msg = "a check runs page link leaves the GitHub API"
                raise PullRequestFilesError(msg)
            items, url = await self._check_runs_page(ref, url, params)
            runs.extend(items)
            params = None
        return tuple(runs)

    async def _check_runs_page(
        self, repo: RepoRef, url: str, params: Mapping[str, str] | None
    ) -> tuple[list[Mapping[str, object]], str | None]:
        """Read one page of a commit's check runs, with a token narrowed to reading checks.

        Args:
            repo: The repository.
            url: The page's URL, inside the API.
            params: The query parameters, for the first page only.

        Returns:
            The page's check run objects, and the next page's URL, or None on the last.

        Raises:
            PullRequestFilesError: If the App is not installed on the repository, or
                GitHub fails or answers with a malformed page.
        """
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
        }
        auth = self.app.httpx_auth(repo, permissions=CHECK_PERMISSIONS)
        try:
            response = await self.client.get(url, params=params, headers=headers, auth=auth)
            response.raise_for_status()
            page = as_object(response.json(), "check runs page")
            items = [
                as_object(item, "check run")
                for item in as_list(page.get("check_runs"), "check_runs")
            ]
        except (ValueError, GitHubApiError, httpx.HTTPError) as error:
            msg = f"{type(error).__name__}: {error}"
            raise PullRequestFilesError(msg) from None
        return items, response.links.get("next", {}).get("url")


@dataclass(frozen=True, slots=True)
class GitHubFilesSource:
    """Opens a GitHub session per invocation, as the App.

    Attributes:
        app_id: The App's ID or client ID.
        private_key: Where the App's private key comes from.
        redactor: Where the key and every minted token are registered for masking.
        api_url: The GitHub REST API root.
        transport: The HTTP transport, or None for the network.
    """

    app_id: str
    private_key: PrivateKeySource
    redactor: Redactor
    api_url: str = GITHUB_API_URL
    transport: httpx.AsyncBaseTransport | None = None

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[PullRequestFiles]:
        """Open an HTTP client and the App over it, closing the client on exit.

        Yields:
            The session.
        """
        async with httpx.AsyncClient(
            timeout=HTTP_TIMEOUT_SECONDS, transport=self.transport
        ) as client:
            app = GitHubAppAuth(
                self.app_id,
                self.private_key,
                client=client,
                api_url=self.api_url,
                redactor=self.redactor,
            )
            yield GitHubPullRequestFiles(app=app, client=client, api_url=self.api_url)
