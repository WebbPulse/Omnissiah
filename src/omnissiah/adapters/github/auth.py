"""GitHub App authentication: App JWTs and short-lived, repo-scoped installation tokens.

Omnissiah acts on GitHub as an App, never as a person. `GitHubAppAuth` signs a JWT with
the App's private key, looks up the App's installation on a repository, and mints an
installation token restricted to that one repository. Tokens are cached per repository
and permission set, and minted again a margin before they expire, so a caller always
receives a token with time left on it.

The private key comes from any `PrivateKeySource`: `FilePrivateKey` reads a PEM file in
local mode, and any `CredentialProvider` (a keychain or Secrets Manager) satisfies the
protocol too, so local and cloud modes share this code path and differ only in the
source. The key and every token stay wrapped in `Secret`, which redacts itself from
reprs, logs and tracebacks. Given a `Redactor`, the App also registers the key, each of
its lines and every token it mints, so none of them can surface in text it publishes.
`FilePrivateKey` refuses a key file that its group or other users can access.
"""

from __future__ import annotations

import asyncio
import re
import stat
from collections.abc import AsyncGenerator, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Literal, Protocol, Self, override

import httpx
import jwt

from omnissiah.adapters.github._payload import (
    GitHubApiError,
    as_object,
    get_datetime,
    get_int,
    get_str,
)
from omnissiah.core.models import Secret
from omnissiah.observability.redaction import Redactor

if TYPE_CHECKING:
    from pathlib import Path

GITHUB_API_URL = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
JWT_LIFETIME = timedelta(minutes=9)
JWT_BACKDATE = timedelta(seconds=60)
REFRESH_MARGIN = timedelta(minutes=5)
SHARED_MODE_BITS = 0o077

type PermissionLevel = Literal["read", "write", "admin"]
type Clock = Callable[[], datetime]

_NAME = re.compile(r"[A-Za-z0-9_.-]+")


class GitHubAuthError(GitHubApiError):
    """Authenticating as the App, or minting an installation token, failed."""


class AppNotInstalledError(GitHubAuthError):
    """The App is not installed on the repository."""


class PrivateKeySource(Protocol):
    """Anything that resolves the App's PEM private key, such as a `CredentialProvider`."""

    async def resolve(self) -> Secret | None:
        """Resolve the current private key.

        Returns:
            The PEM-encoded private key, or None if there is none.
        """
        ...


@dataclass(frozen=True, slots=True)
class FilePrivateKey:
    """Reads the App's PEM private key from a file on every resolve, so rotation needs no restart.

    Attributes:
        path: The PEM file.
    """

    path: Path

    async def resolve(self) -> Secret | None:
        """Read the private key.

        Returns:
            The PEM-encoded private key, or None if the file is empty.

        Raises:
            GitHubAuthError: If the file cannot be read, or its group or other users can
                access it.
        """
        try:
            mode = await asyncio.to_thread(lambda: self.path.stat().st_mode)
            text = await asyncio.to_thread(self.path.read_text, encoding="utf-8")
        except OSError as error:
            msg = f"cannot read the GitHub App private key file: {error.strerror}"
            raise GitHubAuthError(msg) from None
        if mode & SHARED_MODE_BITS:
            msg = (
                f"the GitHub App private key file {self.path} is accessible by group or "
                f"others (mode {stat.S_IMODE(mode):04o}); run `chmod 600 {self.path}`"
            )
            raise GitHubAuthError(msg)
        text = text.strip()
        return Secret(text) if text else None


@dataclass(frozen=True, slots=True)
class RepoRef:
    """A GitHub repository, by owner and name.

    Attributes:
        owner: The user or organization that owns the repository.
        name: The repository's name.
    """

    owner: str
    name: str

    def __post_init__(self) -> None:
        """Reject names that could escape a URL path segment.

        Raises:
            ValueError: If the owner or name holds anything but letters, digits, `-`, `_`
                and `.`, or is `.` or `..`.
        """
        for part in (self.owner, self.name):
            if not _NAME.fullmatch(part) or part in {".", ".."}:
                msg = f"invalid GitHub owner or repository name: {part!r}"
                raise ValueError(msg)

    @classmethod
    def parse(cls, full_name: str) -> Self:
        """Parse an `owner/name` string.

        Args:
            full_name: The repository's full name.

        Returns:
            The repository.

        Raises:
            ValueError: If the string is not exactly `owner/name`.
        """
        owner, slash, name = full_name.partition("/")
        if not slash:
            msg = f"expected owner/name, got {full_name!r}"
            raise ValueError(msg)
        return cls(owner, name)

    @property
    def full_name(self) -> str:
        """The repository's `owner/name`."""
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True, slots=True)
class InstallationToken:
    """An installation access token restricted to one repository.

    Attributes:
        token: The token. Its repr is redacted.
        expires_at: When GitHub stops accepting it.
        repo: The one repository it can act on.
    """

    token: Secret
    expires_at: datetime
    repo: RepoRef


type _CacheKey = tuple[str, frozenset[tuple[str, PermissionLevel]]]


def _utc_now() -> datetime:
    """Return the current time.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


class GitHubAppAuth:
    """Mints and caches installation tokens for one GitHub App."""

    def __init__(  # noqa: PLR0913
        self,
        app_id: str,
        private_key: PrivateKeySource,
        *,
        client: httpx.AsyncClient,
        api_url: str = GITHUB_API_URL,
        clock: Clock = _utc_now,
        redactor: Redactor | None = None,
    ) -> None:
        """Configure the App.

        Args:
            app_id: The App's ID or client ID, which GitHub accepts as the JWT issuer.
            private_key: Where the App's PEM private key comes from.
            client: The HTTP client to call GitHub with.
            api_url: The GitHub REST API root, for GitHub Enterprise Server.
            clock: The current time, for tests.
            redactor: Where to register the private key and every minted token, so
                they are masked wherever text leaves the process.
        """
        self._app_id = app_id
        self._private_key = private_key
        self._client = client
        self._api_url = api_url.rstrip("/")
        self._clock = clock
        self._redactor = Redactor() if redactor is None else redactor
        self._installations: dict[str, int] = {}
        self._tokens: dict[_CacheKey, InstallationToken] = {}
        self._lock = asyncio.Lock()

    async def app_jwt(self) -> Secret:
        """Sign a JWT that authenticates as the App itself.

        Returns:
            A JWT valid for nine minutes, backdated a minute for clock drift.

        Raises:
            GitHubAuthError: If there is no private key or it cannot sign.
        """
        key = await self._private_key.resolve()
        if key is None:
            msg = "no GitHub App private key is configured"
            raise GitHubAuthError(msg)
        pem = key.reveal()
        self._redactor.add(pem)
        self._redactor.extend(line.strip() for line in pem.splitlines() if "-----" not in line)
        now = self._clock()
        claims = {
            "iat": int((now - JWT_BACKDATE).timestamp()),
            "exp": int((now + JWT_LIFETIME).timestamp()),
            "iss": self._app_id,
        }
        try:
            encoded = jwt.encode(claims, key.reveal(), algorithm="RS256")
        except (ValueError, TypeError, jwt.PyJWTError):
            msg = "the GitHub App private key is not a valid RSA PEM key"
            raise GitHubAuthError(msg) from None
        self._redactor.add(encoded)
        return Secret(encoded)

    async def installation_token(
        self,
        repo: RepoRef,
        *,
        permissions: Mapping[str, PermissionLevel] | None = None,
    ) -> InstallationToken:
        """Return a token that can act only on one repository.

        A cached token is reused until five minutes before it expires.

        Args:
            repo: The repository to scope the token to.
            permissions: Permissions to narrow the token to, such as
                `{"contents": "write"}`, or None for all the installation grants.

        Returns:
            The token.

        Raises:
            AppNotInstalledError: If the App is not installed on the repository.
            GitHubAuthError: If GitHub refuses to mint the token.
        """
        key: _CacheKey = (repo.full_name.lower(), frozenset((permissions or {}).items()))
        async with self._lock:
            cached = self._tokens.get(key)
            if cached is not None and self._clock() < cached.expires_at - REFRESH_MARGIN:
                return cached
            minted = await self._mint(repo, permissions)
            self._tokens[key] = minted
            return minted

    def httpx_auth(
        self,
        repo: RepoRef,
        *,
        permissions: Mapping[str, PermissionLevel] | None = None,
    ) -> httpx.Auth:
        """Build an httpx auth that sends a repo-scoped installation token on each request.

        Args:
            repo: The repository to scope the token to.
            permissions: Permissions to narrow the token to, or None for all.

        Returns:
            An auth to pass to httpx requests.
        """
        return _InstallationAuth(self, repo, permissions)

    async def _mint(
        self, repo: RepoRef, permissions: Mapping[str, PermissionLevel] | None
    ) -> InstallationToken:
        """Mint a fresh token for one repository.

        Args:
            repo: The repository to scope the token to.
            permissions: Permissions to narrow the token to, or None for all.

        Returns:
            The new token.

        Raises:
            GitHubAuthError: If GitHub refuses to mint the token.
        """
        installation_id = await self._installation_id(repo)
        body: dict[str, object] = {"repositories": [repo.name]}
        if permissions:
            body["permissions"] = dict(permissions)
        response = await self._client.post(
            f"{self._api_url}/app/installations/{installation_id}/access_tokens",
            headers=await self._app_headers(),
            json=body,
        )
        if response.status_code != HTTPStatus.CREATED:
            if response.status_code == HTTPStatus.NOT_FOUND:
                self._installations.pop(repo.full_name.lower(), None)
            msg = f"GitHub refused an installation token for {repo.full_name}"
            raise GitHubAuthError(msg, status_code=response.status_code)
        payload = as_object(response.json(), "installation token")
        token = get_str(payload, "token")
        self._redactor.add(token)
        return InstallationToken(
            token=Secret(token),
            expires_at=get_datetime(payload, "expires_at"),
            repo=repo,
        )

    async def _installation_id(self, repo: RepoRef) -> int:
        """Find the App's installation on a repository, once per repository.

        Args:
            repo: The repository.

        Returns:
            The installation ID.

        Raises:
            AppNotInstalledError: If the App is not installed on the repository.
            GitHubAuthError: If GitHub refuses the lookup.
        """
        cache_key = repo.full_name.lower()
        cached = self._installations.get(cache_key)
        if cached is not None:
            return cached
        response = await self._client.get(
            f"{self._api_url}/repos/{repo.owner}/{repo.name}/installation",
            headers=await self._app_headers(),
        )
        if response.status_code == HTTPStatus.NOT_FOUND:
            msg = f"the GitHub App is not installed on {repo.full_name}"
            raise AppNotInstalledError(msg, status_code=response.status_code)
        if response.status_code != HTTPStatus.OK:
            msg = f"GitHub refused the installation lookup for {repo.full_name}"
            raise GitHubAuthError(msg, status_code=response.status_code)
        installation_id = get_int(as_object(response.json(), "installation"), "id")
        self._installations[cache_key] = installation_id
        return installation_id

    async def _app_headers(self) -> dict[str, str]:
        """Build the headers that authenticate as the App.

        Returns:
            The headers, with a fresh JWT.
        """
        return {
            "Authorization": f"Bearer {(await self.app_jwt()).reveal()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
        }


class _InstallationAuth(httpx.Auth):
    """An httpx auth flow that sets a repo-scoped installation token on each request."""

    def __init__(
        self,
        app: GitHubAppAuth,
        repo: RepoRef,
        permissions: Mapping[str, PermissionLevel] | None,
    ) -> None:
        """Bind the flow to one repository.

        Args:
            app: The App to mint tokens with.
            repo: The repository to scope tokens to.
            permissions: Permissions to narrow tokens to, or None for all.
        """
        self._app = app
        self._repo = repo
        self._permissions = permissions

    @override
    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        """Authenticate a request with the current installation token.

        Args:
            request: The outgoing request.

        Yields:
            The request, with its Authorization header set.
        """
        token = await self._app.installation_token(self._repo, permissions=self._permissions)
        request.headers["Authorization"] = f"Bearer {token.token.reveal()}"
        yield request
