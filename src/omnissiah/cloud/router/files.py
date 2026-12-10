"""The files a pull request changes, read through the GitHub App for path routing.

The router reads a pull request's files to route it by the paths it touches. It acts as
the GitHub App, whose private key the router reads from Secrets Manager, and mints its
tokens with `GitHubAppAuth`, narrowed to reading pull requests and contents of the one
repository. The files are read with `GitHubForge.list_files`, which follows every page.

A `FilesSource` opens one `PullRequestFiles` per invocation, since an HTTP client cannot
outlive the event loop it was made on, and `ChangedFiles` caches each pull request's files
by head commit for that invocation, so a batch of changes to one pull request reads its
files once.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Protocol

import httpx

from omnissiah.adapters.aws.secrets_manager import SecretsManagerReader
from omnissiah.adapters.github._payload import GitHubApiError
from omnissiah.adapters.github.auth import (
    GITHUB_API_URL,
    GitHubAppAuth,
    GitHubAuthError,
    RepoRef,
)
from omnissiah.adapters.github.forge import GitHubForge
from omnissiah.core.charter import SecretRef, SecretStore
from omnissiah.core.qa_accounts import ProvisioningError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager

    from omnissiah.adapters.aws.secrets_manager import SecretsManagerClient
    from omnissiah.adapters.github.auth import PermissionLevel, PrivateKeySource
    from omnissiah.core.models import Secret
    from omnissiah.observability.redaction import Redactor

logger = logging.getLogger(__name__)

ROUTER_PERMISSIONS: Final[Mapping[str, PermissionLevel]] = {
    "pull_requests": "read",
    "contents": "read",
}
HTTP_TIMEOUT_SECONDS: Final = 5.0


class PullRequestFilesError(Exception):
    """A pull request's files could not be read."""


class PullRequestFiles(Protocol):
    """Lists the files a pull request changes."""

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


@dataclass(frozen=True, slots=True)
class SecretsManagerPrivateKey:
    """Reads the GitHub App's private key from Secrets Manager on every resolve.

    Attributes:
        client: A Secrets Manager client.
        secret_id: The secret's name or ARN.
    """

    client: SecretsManagerClient
    secret_id: str

    async def resolve(self) -> Secret | None:
        """Read the private key.

        Returns:
            The PEM-encoded private key.

        Raises:
            GitHubAuthError: If the secret cannot be read or holds no string.
        """
        reader = SecretsManagerReader(self.client)
        try:
            return await reader.read(SecretRef(SecretStore.AWS_SECRETS_MANAGER, self.secret_id))
        except ProvisioningError as error:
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
