"""Clients and cleaners for the live e2e tenants, built from the e2e environment.

Each tenant is configured only when all of its variables are set. The e2e workflow
sets them from the `e2e` GitHub Environment; anywhere else they are absent and the
tenant is simply missing.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import httpx

from omnissiah.adapters.github.auth import GITHUB_API_URL
from omnissiah.adapters.linear import LinearClient
from omnissiah.adapters.linear.app_token import mint_app_token
from omnissiah.core.models import Secret
from tests.e2e.cleaners import GitHubCleaner, LinearCleaner, StanduplessCleaner

if TYPE_CHECKING:
    from collections.abc import Mapping
    from contextlib import AsyncExitStack

    from tests.e2e.isolation import Cleaner

REQUIRED_FLAG: Final = "OMNISSIAH_E2E_REQUIRED"
LINEAR_CLIENT_ID: Final = "LINEAR_E2E_CLIENT_ID"
LINEAR_CLIENT_SECRET: Final = "LINEAR_E2E_CLIENT_SECRET"  # noqa: S105
LINEAR_TEAM_ID: Final = "LINEAR_E2E_TEAM_ID"
STANDUPLESS_API_KEY: Final = "STANDUPLESS_E2E_API_KEY"
STANDUPLESS_API_URL: Final = "STANDUPLESS_E2E_API_URL"
STANDUPLESS_WORKSPACE_ID: Final = "STANDUPLESS_E2E_WORKSPACE_ID"
STANDUPLESS_TEAM_ID: Final = "STANDUPLESS_E2E_TEAM_ID"
GITHUB_TOKEN: Final = "OMNISSIAH_E2E_GITHUB_TOKEN"  # noqa: S105
GITHUB_REPO: Final = "OMNISSIAH_E2E_SANDBOX_REPO"
TIMEOUT_SECONDS: Final = 30.0


@dataclass(frozen=True, slots=True)
class StanduplessTenant:
    """The Standupless e2e workspace.

    Attributes:
        api_url: The API's base URL.
        workspace_id: The `omnissiah-e2e` workspace.
        team_id: The team e2e issues live in.
        api_key: The workspace key.
    """

    api_url: str
    workspace_id: str
    team_id: str
    api_key: Secret

    def client(self) -> httpx.AsyncClient:
        """Open a client that sends the workspace key.

        Returns:
            The client, which the caller closes.
        """
        return httpx.AsyncClient(
            base_url=self.api_url,
            headers={"Authorization": f"Bearer {self.api_key.reveal()}"},
            timeout=TIMEOUT_SECONDS,
        )


@dataclass(frozen=True, slots=True)
class LinearTenant:
    """The Linear e2e workspace.

    Attributes:
        client_id: The e2e app's OAuth client id.
        client_secret: The e2e app's OAuth client secret.
        team_id: The team e2e issues live in, or empty if not configured.
    """

    client_id: str
    client_secret: Secret
    team_id: str

    async def client(self) -> LinearClient:
        """Mint an app-actor token and open a client with it.

        Returns:
            The client, which the caller closes.
        """
        return LinearClient(await mint_app_token(self.client_id, self.client_secret))


@dataclass(frozen=True, slots=True)
class GitHubTenant:
    """The sandbox GitHub repository.

    Attributes:
        repo: The repository, as `owner/name`.
        token: A token allowed to write its contents and pull requests.
    """

    repo: str
    token: Secret

    def client(self) -> httpx.AsyncClient:
        """Open a client that sends the token.

        Returns:
            The client, which the caller closes.
        """
        return httpx.AsyncClient(
            base_url=GITHUB_API_URL,
            headers={
                "Authorization": f"Bearer {self.token.reveal()}",
                "Accept": "application/vnd.github+json",
            },
            timeout=TIMEOUT_SECONDS,
        )


def _all(environ: Mapping[str, str], *names: str) -> list[str] | None:
    """Read variables that only work together.

    Args:
        environ: The environment.
        *names: The variables.

    Returns:
        Their values, or None if any is unset or empty.
    """
    values = [environ.get(name, "") for name in names]
    return values if all(values) else None


def standupless_tenant(environ: Mapping[str, str] = os.environ) -> StanduplessTenant | None:
    """Read the Standupless e2e workspace's settings.

    Args:
        environ: The environment.

    Returns:
        The tenant, or None if it is not configured.
    """
    values = _all(
        environ,
        STANDUPLESS_API_URL,
        STANDUPLESS_WORKSPACE_ID,
        STANDUPLESS_TEAM_ID,
        STANDUPLESS_API_KEY,
    )
    if values is None:
        return None
    api_url, workspace_id, team_id, key = values
    return StanduplessTenant(api_url, workspace_id, team_id, Secret(key))


def linear_tenant(environ: Mapping[str, str] = os.environ) -> LinearTenant | None:
    """Read the Linear e2e workspace's settings.

    Args:
        environ: The environment.

    Returns:
        The tenant, or None if its app credentials are not configured.
    """
    values = _all(environ, LINEAR_CLIENT_ID, LINEAR_CLIENT_SECRET)
    if values is None:
        return None
    client_id, secret = values
    return LinearTenant(client_id, Secret(secret), environ.get(LINEAR_TEAM_ID, ""))


def github_tenant(environ: Mapping[str, str] = os.environ) -> GitHubTenant | None:
    """Read the sandbox repository's settings.

    Args:
        environ: The environment.

    Returns:
        The tenant, or None if it is not configured.
    """
    values = _all(environ, GITHUB_REPO, GITHUB_TOKEN)
    if values is None:
        return None
    repo, token = values
    return GitHubTenant(repo, Secret(token))


async def open_cleaners(
    stack: AsyncExitStack, environ: Mapping[str, str] = os.environ
) -> list[Cleaner]:
    """Open a cleaner for every configured tenant.

    Args:
        stack: Closes the clients the cleaners use.
        environ: The environment.

    Returns:
        One cleaner per configured tenant.
    """
    cleaners: list[Cleaner] = []
    standupless = standupless_tenant(environ)
    if standupless is not None:
        http = await stack.enter_async_context(standupless.client())
        cleaners.append(StanduplessCleaner(http, standupless.workspace_id, standupless.team_id))
    linear = linear_tenant(environ)
    if linear is not None and linear.team_id:
        client = await linear.client()
        stack.push_async_callback(client.aclose)
        cleaners.append(LinearCleaner(client, linear.team_id))
    github = github_tenant(environ)
    if github is not None:
        http = await stack.enter_async_context(github.client())
        cleaners.append(GitHubCleaner(http, github.repo))
    return cleaners
