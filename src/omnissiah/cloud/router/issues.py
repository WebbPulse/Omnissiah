"""Tracker issues the router reads to route issue changes and tracker comments by scope.

An issue change, or a comment on a tracker issue, reaches the agents whose tracker scope
holds the issue, which needs the issue's team, project and labels. The router reads them
through the `Tracker` port, as Standupless and Linear alike:

- Standupless with the API key in the `trackers/standupless` secret, against the
  workspace the org's routing table names.
- Linear with the `trackers/linear` secret, a JSON object holding either an `api_key` or
  an OAuth app's `client_id` and `client_secret`, from which an app-actor token is
  minted. The token is kept across invocations until it is a day short of expiring, or
  until a read with it fails.

An `IssuesSource` opens one `IssueReader` per invocation, since an HTTP client cannot
outlive the event loop it was made on, and `LookedUpIssues` caches each issue for that
invocation, so a batch of changes to one issue reads it once.
"""

from __future__ import annotations

import json
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Protocol, Self, cast

import httpx

from omnissiah.adapters.aws.secrets_manager import SecretsManagerReader
from omnissiah.adapters.linear.app_token import mint_app_token
from omnissiah.adapters.linear.client import LinearClient, LinearError, LinearTokenKind
from omnissiah.adapters.linear.tracker import LinearTracker
from omnissiah.adapters.standupless import (
    MissingCredentialError,
    StanduplessConfig,
    StanduplessError,
    StanduplessTracker,
)
from omnissiah.adapters.standupless.tracker import DEFAULT_API_URL
from omnissiah.cloud.ingress.signatures import Provider
from omnissiah.core.charter import SecretRef, SecretStore
from omnissiah.core.models import AuthMode, IssueKey, Secret
from omnissiah.core.qa_accounts import ProvisioningError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable
    from contextlib import AbstractAsyncContextManager

    from omnissiah.adapters.aws.secrets_manager import SecretsManagerClient
    from omnissiah.core.models import Issue
    from omnissiah.observability.redaction import Redactor

HTTP_TIMEOUT_SECONDS: Final = 5.0
LINEAR_TOKEN_MAX_AGE_SECONDS: Final = 29 * 24 * 60 * 60


class TrackerUnavailableError(Exception):
    """The router cannot read the change's tracker: it has no credential or workspace."""


class IssueLookupError(Exception):
    """An issue could not be read this time, and may be on a retry."""


class IssueReader(Protocol):
    """Reads one issue from its tracker."""

    async def get_issue(
        self, provider: Provider, key: str, workspace_id: str | None
    ) -> Issue | None:
        """Read an issue.

        Args:
            provider: The tracker the issue is on.
            key: The issue's key, or for Linear its ID.
            workspace_id: The Standupless workspace the org's issues are in, if any.

        Returns:
            The issue, or None when the tracker has no such issue.

        Raises:
            TrackerUnavailableError: If the router has no credential for the tracker, or
                no workspace for a Standupless issue.
            IssueLookupError: If the tracker fails or refuses the read.
        """
        ...


class IssuesSource(Protocol):
    """Opens an `IssueReader` for the life of one invocation."""

    def session(self) -> AbstractAsyncContextManager[IssueReader]:
        """Open a session.

        Returns:
            A context that yields the session and closes it on exit.
        """
        ...


type _CacheKey = tuple[Provider, str | None, str]


@dataclass(slots=True)
class LookedUpIssues:
    """Caches each issue read, for one invocation.

    An issue the tracker does not have is cached too; a failed read is not, and raises.

    Attributes:
        reader: Where issues are read from.
    """

    reader: IssueReader
    _cache: dict[_CacheKey, Issue | None] = field(default_factory=dict[_CacheKey, "Issue | None"])

    async def of(self, provider: Provider, key: str, workspace_id: str | None) -> Issue | None:
        """Read an issue, once per invocation.

        Args:
            provider: The tracker the issue is on.
            key: The issue's key, or for Linear its ID.
            workspace_id: The Standupless workspace the org's issues are in, if any.

        Returns:
            The issue, or None when the tracker has no such issue.
        """
        cache_key: _CacheKey = (provider, workspace_id, key)
        if cache_key not in self._cache:
            self._cache[cache_key] = await self.reader.get_issue(provider, key, workspace_id)
        return self._cache[cache_key]


@dataclass(frozen=True, slots=True)
class SecretsManagerCredential:
    """Reads a tracker's API key from Secrets Manager before every request.

    Attributes:
        client: A Secrets Manager client.
        secret_id: The secret's name or ARN.
        redactor: Where the key is registered for masking.
    """

    client: SecretsManagerClient
    secret_id: str
    redactor: Redactor

    @property
    def auth_mode(self) -> AuthMode:
        """How the credential authenticates: as an API key."""
        return AuthMode.API_KEY

    async def resolve(self) -> Secret | None:
        """Read the key.

        Returns:
            The key, or None when the secret cannot be read or holds no value yet.
        """
        try:
            secret = await _read_secret(self.client, self.secret_id)
        except ProvisioningError:
            return None
        self.redactor.add(secret.reveal())
        return secret


@dataclass(frozen=True, slots=True)
class LinearCredential:
    """What the `trackers/linear` secret holds.

    Attributes:
        api_key: A personal API key, or None for an OAuth app.
        client_id: The OAuth app's client ID, or an empty string for an API key.
        client_secret: The OAuth app's client secret, or None for an API key.
    """

    api_key: Secret | None = None
    client_id: str = ""
    client_secret: Secret | None = None

    @classmethod
    def parse(cls, raw: str) -> Self:
        """Read the secret's JSON.

        Args:
            raw: The secret's value.

        Returns:
            The credential.

        Raises:
            TrackerUnavailableError: If the value is not a JSON object holding a
                non-empty `api_key`, or a non-empty `client_id` and `client_secret`. The
                message never quotes the value.
        """
        try:
            decoded: object = json.loads(raw)
        except ValueError:
            decoded = None
        body = cast("dict[str, object]", decoded) if isinstance(decoded, dict) else {}
        api_key, client_id, client_secret = (
            body.get(name) for name in ("api_key", "client_id", "client_secret")
        )
        if isinstance(api_key, str) and api_key:
            return cls(api_key=Secret(api_key))
        if (
            isinstance(client_id, str)
            and client_id
            and isinstance(client_secret, str)
            and client_secret
        ):
            return cls(client_id=client_id, client_secret=Secret(client_secret))
        msg = "the Linear secret holds neither an api_key nor a client_id and client_secret"
        raise TrackerUnavailableError(msg)


@dataclass(slots=True)
class _MintedToken:
    """A Linear app-actor token kept across invocations.

    Attributes:
        token: The token, or None before one is minted or after a failed read.
        minted_at: When it was minted, on the source's monotonic clock.
    """

    token: Secret | None = None
    minted_at: float = 0.0


@dataclass(slots=True)
class TrackerIssuesSource:
    """Opens Standupless and Linear readers per invocation, from Secrets Manager.

    Attributes:
        secrets: A Secrets Manager client.
        redactor: Where every credential and minted token is registered for masking.
        standupless_secret: The Standupless API key's secret, or an empty string for none.
        linear_secret: The Linear credential's secret, or an empty string for none.
        standupless_api_url: The Standupless API's base URL.
        transport: The HTTP transport, or None for the network.
        clock: A monotonic clock in seconds, which ages a minted Linear token.
    """

    secrets: SecretsManagerClient
    redactor: Redactor
    standupless_secret: str = ""
    linear_secret: str = ""
    standupless_api_url: str = DEFAULT_API_URL
    transport: httpx.AsyncBaseTransport | None = None
    clock: Callable[[], float] = time.monotonic
    _linear_token: _MintedToken = field(default_factory=_MintedToken)

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[IssueReader]:
        """Open a session whose trackers are built on first use and closed on exit.

        Yields:
            The session.
        """
        async with AsyncExitStack() as stack:
            yield _TrackerSession(self, stack)

    def standupless(self, workspace_id: str) -> StanduplessTracker:
        """Build a Standupless tracker for one workspace.

        Args:
            workspace_id: The workspace.

        Returns:
            The tracker, which the caller closes.

        Raises:
            TrackerUnavailableError: If no Standupless secret is configured.
        """
        if not self.standupless_secret:
            msg = "the router has no Standupless secret"
            raise TrackerUnavailableError(msg)
        credential = SecretsManagerCredential(self.secrets, self.standupless_secret, self.redactor)
        config = StanduplessConfig(
            workspace_id=workspace_id,
            api_url=self.standupless_api_url,
            timeout_seconds=HTTP_TIMEOUT_SECONDS,
        )
        return StanduplessTracker(
            config, credential, transport=self.transport, rate_limit_retries=0
        )

    async def linear_token(self, http: httpx.AsyncClient) -> tuple[Secret, LinearTokenKind]:
        """Read the Linear credential, minting an app-actor token when it is an OAuth app.

        Args:
            http: The client to mint with.

        Returns:
            The token and how to present it.

        Raises:
            TrackerUnavailableError: If no Linear secret is configured, or it cannot be
                read or parsed.
            IssueLookupError: If Linear refuses to mint a token.
        """
        if not self.linear_secret:
            msg = "the router has no Linear secret"
            raise TrackerUnavailableError(msg)
        held = self._linear_token
        if held.token is not None and self.clock() - held.minted_at < LINEAR_TOKEN_MAX_AGE_SECONDS:
            return held.token, LinearTokenKind.OAUTH
        try:
            raw = await _read_secret(self.secrets, self.linear_secret)
        except ProvisioningError as error:
            raise TrackerUnavailableError(str(error)) from None
        self.redactor.add(raw.reveal())
        credential = LinearCredential.parse(raw.reveal())
        if credential.api_key is not None:
            self.redactor.add(credential.api_key.reveal())
            return credential.api_key, LinearTokenKind.API_KEY
        if credential.client_secret is None:
            msg = "the Linear secret holds no client secret"
            raise TrackerUnavailableError(msg)
        self.redactor.add(credential.client_secret.reveal())
        try:
            token = await mint_app_token(credential.client_id, credential.client_secret, http=http)
        except (LinearError, httpx.HTTPError) as error:
            msg = f"Linear refused to mint a token: {type(error).__name__}"
            raise IssueLookupError(msg) from None
        self.redactor.add(token.reveal())
        held.token, held.minted_at = token, self.clock()
        return token, LinearTokenKind.OAUTH

    def forget_linear_token(self) -> None:
        """Drop the kept Linear token, so the next read mints a new one."""
        self._linear_token.token = None


@dataclass(slots=True)
class _TrackerSession:
    """One invocation's trackers, each built on first use.

    Attributes:
        source: The source that builds the trackers.
        stack: Closes each tracker when the invocation ends.
    """

    source: TrackerIssuesSource
    stack: AsyncExitStack
    _standupless: dict[str, StanduplessTracker] = field(
        default_factory=dict[str, StanduplessTracker]
    )
    _linear: LinearTracker | None = None

    async def get_issue(
        self, provider: Provider, key: str, workspace_id: str | None
    ) -> Issue | None:
        """Read an issue.

        Args:
            provider: The tracker the issue is on.
            key: The issue's key, or for Linear its ID.
            workspace_id: The Standupless workspace the org's issues are in, if any.

        Returns:
            The issue, or None when the tracker has no such issue.

        Raises:
            TrackerUnavailableError: If the tracker is not one the router reads, or has
                no credential or workspace.
        """
        match provider:
            case Provider.STANDUPLESS:
                return await self._standupless_issue(key, workspace_id)
            case Provider.LINEAR:
                return await self._linear_issue(key)
            case Provider.GITHUB:
                msg = "GitHub is not a tracker the router reads issues from"
                raise TrackerUnavailableError(msg)

    async def _standupless_issue(self, key: str, workspace_id: str | None) -> Issue | None:
        """Read a Standupless issue.

        Args:
            key: The issue's key.
            workspace_id: The workspace the org's issues are in, if any.

        Returns:
            The issue, or None when the workspace has no such issue.

        Raises:
            TrackerUnavailableError: If there is no workspace, secret or key.
            IssueLookupError: If Standupless fails or refuses the read.
        """
        if workspace_id is None:
            msg = "the org's routing table names no Standupless workspace"
            raise TrackerUnavailableError(msg)
        tracker = self._standupless.get(workspace_id)
        if tracker is None:
            tracker = self.source.standupless(workspace_id)
            self.stack.push_async_callback(tracker.aclose)
            self._standupless[workspace_id] = tracker
        try:
            return await tracker.get_issue(IssueKey(key))
        except KeyError:
            return None
        except MissingCredentialError as error:
            raise TrackerUnavailableError(str(error)) from None
        except (StanduplessError, httpx.HTTPError) as error:
            msg = f"reading Standupless issue {key} failed: {type(error).__name__}"
            raise IssueLookupError(msg) from None

    async def _linear_issue(self, key: str) -> Issue | None:
        """Read a Linear issue.

        Args:
            key: The issue's identifier or ID.

        Returns:
            The issue, or None when Linear has no such issue.

        Raises:
            IssueLookupError: If Linear fails or refuses the read.
        """
        tracker = await self._linear_tracker()
        try:
            return await tracker.get_issue(IssueKey(key))
        except KeyError:
            return None
        except (LinearError, httpx.HTTPError) as error:
            self.source.forget_linear_token()
            msg = f"reading Linear issue {key} failed: {type(error).__name__}"
            raise IssueLookupError(msg) from None

    async def _linear_tracker(self) -> LinearTracker:
        """Build the Linear tracker on first use.

        Returns:
            The tracker.
        """
        if self._linear is None:
            http = httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS, transport=self.source.transport)
            self.stack.push_async_callback(http.aclose)
            token, kind = await self.source.linear_token(http)
            self._linear = LinearTracker(LinearClient(token, token_kind=kind, http=http))
        return self._linear


async def _read_secret(client: SecretsManagerClient, secret_id: str) -> Secret:
    """Read a secret's current string value.

    Args:
        client: A Secrets Manager client.
        secret_id: The secret's name or ARN.

    Returns:
        The value.

    Raises:
        ProvisioningError: If the secret cannot be read or holds no string. The message
            names the secret, never its value.
    """
    reader = SecretsManagerReader(client)
    return await reader.read(SecretRef(SecretStore.AWS_SECRETS_MANAGER, secret_id))
