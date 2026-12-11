"""Clients and cleaners for the live e2e tenants, built from the e2e environment.

Each tenant is configured only when all of its variables are set. The sandbox
repository is reached with a token or, failing that, as the e2e GitHub App. The e2e workflow
sets them from the `e2e` GitHub Environment; anywhere else they are absent and the
tenant is simply missing.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import httpx

from omnissiah.adapters.github.auth import GITHUB_API_URL, GitHubAppAuth, RepoRef
from omnissiah.adapters.linear import LinearClient
from omnissiah.adapters.linear.app_token import APP_ACTOR_SCOPES, mint_app_token
from omnissiah.core.models import Secret
from tests.e2e.cleaners import GitHubCleaner, LinearCleaner, ProjectRemoval, StanduplessCleaner

if TYPE_CHECKING:
    from collections.abc import Mapping
    from contextlib import AsyncExitStack

    from omnissiah.adapters.github.auth import PermissionLevel
    from tests.e2e.isolation import Cleaner, RunNamespace

REQUIRED_FLAG: Final = "OMNISSIAH_E2E_REQUIRED"
LINEAR_CLIENT_ID: Final = "LINEAR_E2E_CLIENT_ID"
LINEAR_CLIENT_SECRET: Final = "LINEAR_E2E_CLIENT_SECRET"  # noqa: S105
LINEAR_TEAM_ID: Final = "LINEAR_E2E_TEAM_ID"
LINEAR_DELEGATOR_CLIENT_ID: Final = "LINEAR_E2E_DELEGATOR_CLIENT_ID"
LINEAR_DELEGATOR_CLIENT_SECRET: Final = "LINEAR_E2E_DELEGATOR_CLIENT_SECRET"  # noqa: S105
STANDUPLESS_API_KEY: Final = "STANDUPLESS_E2E_API_KEY"
STANDUPLESS_DELEGATOR_API_KEY: Final = "STANDUPLESS_E2E_DELEGATOR_API_KEY"
STANDUPLESS_SWEEP_API_KEY: Final = "STANDUPLESS_E2E_SWEEP_API_KEY"
STANDUPLESS_SWEEP_KEY_MISSING: Final = (
    f"archiving standupless projects instead of deleting them: {STANDUPLESS_SWEEP_API_KEY} "
    "is not set"
)
STANDUPLESS_API_URL: Final = "STANDUPLESS_E2E_API_URL"
STANDUPLESS_WORKSPACE_ID: Final = "STANDUPLESS_E2E_WORKSPACE_ID"
STANDUPLESS_TEAM_ID: Final = "STANDUPLESS_E2E_TEAM_ID"
GITHUB_TOKEN: Final = "OMNISSIAH_E2E_GITHUB_TOKEN"  # noqa: S105
GITHUB_REPO: Final = "OMNISSIAH_E2E_SANDBOX_REPO"
GITHUB_APP_ID: Final = "OMNISSIAH_E2E_GITHUB_APP_ID"
GITHUB_APP_PRIVATE_KEY: Final = "OMNISSIAH_E2E_GITHUB_APP_PRIVATE_KEY"
SANDBOX_PERMISSIONS: Final[Mapping[str, PermissionLevel]] = {
    "contents": "write",
    "pull_requests": "write",
}
TIMEOUT_SECONDS: Final = 30.0
LINEAR_E2E_SCOPES: Final = (*APP_ACTOR_SCOPES, "initiative:write")
LINEAR_E2E_APP_NAME: Final = "Omnissiah CI"
LINEAR_E2E_APP_USER_ID: Final = "43bd05d1-5ae1-4bf4-b8b9-05a7ed866c0d"
LINEAR_E2E_DELEGATOR_SCOPES: Final = ("read", "write")
LINEAR_E2E_DELEGATOR_APP_NAME: Final = "Omnissiah CI Delegator"
LINEAR_DELEGATOR_MISSING: Final = (
    f"{LINEAR_DELEGATOR_CLIENT_ID} and {LINEAR_DELEGATOR_CLIENT_SECRET} are not set; the "
    f"Linear e2e delegates its ticket from the {LINEAR_E2E_DELEGATOR_APP_NAME} app, never "
    f"from the {LINEAR_E2E_APP_NAME} app to itself"
)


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

    def client(self, key: Secret | None = None) -> httpx.AsyncClient:
        """Open a client that sends the workspace key, or another member's key.

        Args:
            key: The key to send instead of the workspace key, such as the delegator's.

        Returns:
            The client, which the caller closes.
        """
        sent = self.api_key if key is None else key
        return httpx.AsyncClient(
            base_url=self.api_url,
            headers={"Authorization": f"Bearer {sent.reveal()}"},
            timeout=TIMEOUT_SECONDS,
        )


@dataclass(frozen=True, slots=True)
class LinearTenant:
    """The Linear e2e workspace, reached as the dedicated `LINEAR_E2E_APP_NAME` app.

    The e2e suite mints with `LINEAR_E2E_SCOPES`, a different scope set from the
    product's `APP_ACTOR_SCOPES`. Linear replaces an app's client-credentials tokens
    whenever a mint asks for a different scope set, so sharing the product's app would
    make the suite and every running Omnissiah revoke each other's tokens.

    Attributes:
        client_id: The e2e app's OAuth client id.
        client_secret: The e2e app's OAuth client secret.
        team_id: The team e2e issues live in, or empty if not configured.
    """

    client_id: str
    client_secret: Secret
    team_id: str

    async def token(self) -> Secret:
        """Mint an app-actor token with the e2e scopes.

        The e2e app also creates the initiatives the contract lists, so it asks for
        `initiative:write` on top of the product's scopes. Every e2e mint asks for the
        same set, because Linear replaces an app's tokens when the scope set changes.

        Returns:
            The access token.
        """
        return await mint_app_token(self.client_id, self.client_secret, scopes=LINEAR_E2E_SCOPES)

    async def client(self) -> LinearClient:
        """Mint an app-actor token and open a client with it.

        Returns:
            The client, which the caller closes.
        """
        return LinearClient(await self.token())


@dataclass(frozen=True, slots=True)
class LinearDelegator:
    """The `LINEAR_E2E_DELEGATOR_APP_NAME` app, which delegates e2e tickets to the agent.

    Linear wakes the agent on a delegation only when someone other than the agent's own
    app makes it, so the e2e delegates from this second app. It mints with its own fixed
    `LINEAR_E2E_DELEGATOR_SCOPES`, which no other consumer of the app asks for, because
    Linear replaces an app's tokens whenever a mint asks for a different scope set.

    Attributes:
        client_id: The delegator app's OAuth client id.
        client_secret: The delegator app's OAuth client secret.
    """

    client_id: str
    client_secret: Secret

    async def token(self, http: httpx.AsyncClient | None = None) -> Secret:
        """Mint an app-actor token with the delegator's scopes.

        Args:
            http: The HTTP client to send the request with, or None for a new one.

        Returns:
            The access token.
        """
        return await mint_app_token(
            self.client_id, self.client_secret, scopes=LINEAR_E2E_DELEGATOR_SCOPES, http=http
        )

    async def client(self) -> LinearClient:
        """Mint a delegator token and open a client with it.

        Returns:
            The client, which the caller closes.
        """
        return LinearClient(await self.token())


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


@dataclass(frozen=True, slots=True)
class GitHubAppTenant:
    """The sandbox GitHub repository, reached as the e2e GitHub App.

    Attributes:
        repo: The repository.
        app_id: The App's ID or client ID.
        private_key: The App's PEM private key.
    """

    repo: RepoRef
    app_id: str
    private_key: Secret

    async def resolve(self) -> Secret | None:
        """Give the App's private key, so the tenant is its own `PrivateKeySource`.

        Returns:
            The PEM private key.
        """
        return self.private_key

    async def open(self, stack: AsyncExitStack) -> tuple[GitHubAppAuth, httpx.AsyncClient]:
        """Authenticate as the App and open a REST client on its installation.

        Args:
            stack: Closes the clients.

        Returns:
            The App, and a client whose requests carry an installation token scoped to the
            sandbox repository's contents and pull requests.
        """
        minting = await stack.enter_async_context(httpx.AsyncClient(timeout=TIMEOUT_SECONDS))
        app = GitHubAppAuth(self.app_id, self, client=minting)
        rest = await stack.enter_async_context(
            httpx.AsyncClient(
                base_url=GITHUB_API_URL,
                auth=app.httpx_auth(self.repo, permissions=SANDBOX_PERMISSIONS),
                headers={"Accept": "application/vnd.github+json"},
                timeout=TIMEOUT_SECONDS,
            )
        )
        return app, rest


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


def standupless_delegator_key(environ: Mapping[str, str] = os.environ) -> Secret | None:
    """Read the key of the person who delegates the Standupless scenario's ticket.

    The agent drops the changes it made itself, so the delegation must come from a
    member other than the one `STANDUPLESS_E2E_API_KEY` acts as.

    Args:
        environ: The environment.

    Returns:
        The delegator's key, or None if it is not set.
    """
    key = environ.get(STANDUPLESS_DELEGATOR_API_KEY, "")
    return Secret(key) if key else None


def standupless_sweep_key(environ: Mapping[str, str] = os.environ) -> Secret | None:
    """Read the key the orphan sweep deletes Standupless projects with.

    The workspace key acts as a member that may not delete projects, so only the
    sweep, never a run's own teardown, deletes them, and only with this key.

    Args:
        environ: The environment.

    Returns:
        The sweep key, or None if it is not set.
    """
    key = environ.get(STANDUPLESS_SWEEP_API_KEY, "")
    return Secret(key) if key else None


def foreign_app_problem(viewer: Mapping[str, object]) -> str | None:
    """Explain why a Linear viewer is not the dedicated e2e app actor, if it is not.

    Args:
        viewer: Linear's `viewer` object for an e2e token, with `id` and `app`.

    Returns:
        None for the e2e app actor, otherwise what is wrong.
    """
    if viewer.get("app") is not True:
        return "the e2e Linear token does not act as an app"
    user_id = viewer.get("id")
    if user_id != LINEAR_E2E_APP_USER_ID:
        return (
            f"the e2e Linear credentials act as app user {user_id!r}, not the "
            f"{LINEAR_E2E_APP_NAME} app ({LINEAR_E2E_APP_USER_ID}); an app shared with "
            "another consumer has its tokens replaced whenever that consumer mints with a "
            "different scope set"
        )
    return None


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


def linear_delegator(environ: Mapping[str, str] = os.environ) -> LinearDelegator:
    """Read the delegator app's credentials, which the Linear scenario cannot run without.

    Args:
        environ: The environment.

    Returns:
        The delegator.

    Raises:
        AssertionError: If either credential is unset, naming both; the scenario never
            falls back to the agent's app delegating to itself.
    """
    values = _all(environ, LINEAR_DELEGATOR_CLIENT_ID, LINEAR_DELEGATOR_CLIENT_SECRET)
    if values is None:
        raise AssertionError(LINEAR_DELEGATOR_MISSING)
    client_id, secret = values
    return LinearDelegator(client_id, Secret(secret))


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


def github_app_tenant(environ: Mapping[str, str] = os.environ) -> GitHubAppTenant | None:
    """Read the sandbox repository's GitHub App settings.

    Args:
        environ: The environment.

    Returns:
        The tenant, or None if it is not configured.
    """
    values = _all(environ, GITHUB_REPO, GITHUB_APP_ID, GITHUB_APP_PRIVATE_KEY)
    if values is None:
        return None
    repo, app_id, private_key = values
    return GitHubAppTenant(RepoRef.parse(repo), app_id, Secret(private_key))


async def _standupless_cleaner(
    stack: AsyncExitStack,
    tenant: StanduplessTenant,
    environ: Mapping[str, str],
    *,
    sweep: bool,
    run: RunNamespace | None,
) -> StanduplessCleaner:
    """Open the Standupless cleaner.

    Projects are deleted only with `STANDUPLESS_E2E_SWEEP_API_KEY`, because deleting
    one needs an administrator of its team and the workspace key is not one. Without
    that key the cleaner archives them with the workspace key instead, and the
    orphan sweep says so once.

    Args:
        stack: Closes the clients the cleaner uses.
        tenant: The Standupless e2e workspace.
        environ: The environment.
        sweep: Whether the cleaner is for the orphan sweep.
        run: The one run to list, or None for every run.

    Returns:
        The cleaner.
    """
    http = await stack.enter_async_context(tenant.client())
    key = standupless_sweep_key(environ)
    if key is None:
        if sweep:
            sys.stdout.write(STANDUPLESS_SWEEP_KEY_MISSING + "\n")
        return StanduplessCleaner(
            http, tenant.workspace_id, tenant.team_id, projects=ProjectRemoval.ARCHIVE, run=run
        )
    project_http = await stack.enter_async_context(tenant.client(key))
    return StanduplessCleaner(http, tenant.workspace_id, tenant.team_id, project_http, run=run)


async def open_cleaners(
    stack: AsyncExitStack,
    environ: Mapping[str, str] = os.environ,
    *,
    sweep: bool = False,
    run: RunNamespace | None = None,
) -> list[Cleaner]:
    """Open a cleaner for every configured tenant.

    Args:
        stack: Closes the clients the cleaners use.
        environ: The environment.
        sweep: Whether the cleaners are for the orphan sweep rather than a run's
            own teardown.
        run: The one run whose objects the cleaners list, or None for every run.

    Returns:
        One cleaner per configured tenant.
    """
    cleaners: list[Cleaner] = []
    standupless = standupless_tenant(environ)
    if standupless is not None:
        cleaners.append(
            await _standupless_cleaner(stack, standupless, environ, sweep=sweep, run=run)
        )
    linear = linear_tenant(environ)
    if linear is not None and linear.team_id:
        client = await linear.client()
        stack.push_async_callback(client.aclose)
        cleaners.append(LinearCleaner(client, linear.team_id, run=run))
    github = github_tenant(environ)
    github_app = github_app_tenant(environ)
    if github is not None:
        http = await stack.enter_async_context(github.client())
        cleaners.append(GitHubCleaner(http, github.repo, run=run))
    elif github_app is not None:
        _, http = await github_app.open(stack)
        cleaners.append(GitHubCleaner(http, github_app.repo.full_name, run=run))
    return cleaners
