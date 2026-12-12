"""Bedrock-only AWS credentials for the Agent SDK CLI the turn task starts.

The task role reaches the org's sessions, registry, leases and queues. The CLI needs only
Bedrock, so the task assumes the Bedrock-only model role and serves that session to the
CLI from a loopback endpoint guarded by a random token, in the container-credentials
format the AWS SDKs read and refresh. The CLI's environment names that endpoint and blanks
the task's own credential variables, so the CLI, and anything it runs, never holds the
task role and cannot read a parameter, session or queue with it.

The verification check user cannot reach the endpoint: its seccomp filter refuses every
Internet socket, loopback included.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import secrets
import socket
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol, cast

from omnissiah.core.models import Secret

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Mapping

logger = logging.getLogger(__name__)

SESSION_NAME: Final = "omnissiah-turn-model"
SESSION_SECONDS: Final = 3600
REFRESH_MARGIN: Final = timedelta(minutes=10)
LOOPBACK: Final = "127.0.0.1"
CREDENTIALS_PATH: Final = "/credentials"
REQUEST_LIMIT: Final = 8192
REQUEST_TIMEOUT_SECONDS: Final = 5.0
TASK_CREDENTIAL_VARIABLES: Final = frozenset(
    {
        "AWS_ACCESS_KEY_ID",
        "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_PROFILE",
        "AWS_ROLE_ARN",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
    }
)


class ModelCredentialsError(Exception):
    """The model role's session could not be obtained."""


class StsClient(Protocol):
    """The slice of a boto3 STS client the model role uses."""

    def assume_role(
        self,
        *,
        RoleArn: str,  # noqa: N803
        RoleSessionName: str,  # noqa: N803
        DurationSeconds: int,  # noqa: N803
    ) -> Mapping[str, object]:
        """Assume a role.

        Args:
            RoleArn: The role.
            RoleSessionName: The session's name.
            DurationSeconds: How long the session lasts.

        Returns:
            The response, holding `Credentials`.
        """
        ...


def now() -> datetime:
    """Read the clock.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class ModelSession:
    """One session of the model role.

    Attributes:
        access_key_id: The access key ID.
        secret_access_key: The secret access key.
        session_token: The session token.
        expiration: When the session ends.
    """

    access_key_id: str
    secret_access_key: Secret
    session_token: Secret
    expiration: datetime

    def document(self) -> bytes:
        """Render the session as a container-credentials response.

        Never log the result.

        Returns:
            The JSON body the AWS SDKs read from a container credentials endpoint.
        """
        return json.dumps(
            {
                "AccessKeyId": self.access_key_id,
                "SecretAccessKey": self.secret_access_key.reveal(),
                "Token": self.session_token.reveal(),
                "Expiration": self.expiration.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ).encode()


def parse_session(response: Mapping[str, object]) -> ModelSession:
    """Read the session out of an `AssumeRole` response.

    Args:
        response: The response.

    Returns:
        The session.

    Raises:
        ModelCredentialsError: If the response holds no complete credentials.
    """
    raw = response.get("Credentials")
    if not isinstance(raw, dict):
        msg = "AssumeRole returned no credentials"
        raise ModelCredentialsError(msg)
    credentials = cast("Mapping[str, object]", raw)
    key_id = credentials.get("AccessKeyId")
    secret = credentials.get("SecretAccessKey")
    token = credentials.get("SessionToken")
    expiration = credentials.get("Expiration")
    if not (
        isinstance(key_id, str)
        and key_id
        and isinstance(secret, str)
        and secret
        and isinstance(token, str)
        and token
        and isinstance(expiration, datetime)
    ):
        msg = "AssumeRole returned incomplete credentials"
        raise ModelCredentialsError(msg)
    return ModelSession(key_id, Secret(secret), Secret(token), expiration)


@dataclass(slots=True)
class ModelRoleCredentials:
    """Sessions of the Bedrock-only model role, reused until close to expiry.

    Attributes:
        client: An STS client signing with the task role.
        role_arn: The model role.
        clock: The current time.
    """

    client: StsClient
    role_arn: str
    clock: Callable[[], datetime] = now
    _session: ModelSession | None = field(default=None, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def current(self) -> ModelSession:
        """Return a session that stays valid for at least the refresh margin.

        Returns:
            The session.

        Raises:
            ModelCredentialsError: If STS refuses or answers without credentials.
        """
        async with self._lock:
            session = self._session
            if session is None or session.expiration - self.clock() <= REFRESH_MARGIN:
                session = await self._assume()
                self._session = session
            return session

    async def _assume(self) -> ModelSession:
        """Assume the model role.

        Returns:
            The new session.

        Raises:
            ModelCredentialsError: If STS refuses or answers without credentials.
        """
        try:
            response = await asyncio.to_thread(
                self.client.assume_role,
                RoleArn=self.role_arn,
                RoleSessionName=SESSION_NAME,
                DurationSeconds=SESSION_SECONDS,
            )
        except Exception as error:  # noqa: BLE001
            msg = f"assuming the model role failed with {type(error).__name__}"
            raise ModelCredentialsError(msg) from None
        return parse_session(response)


class SessionSource(Protocol):
    """Where the endpoint's sessions come from."""

    async def current(self) -> ModelSession:
        """Return a valid session.

        Returns:
            The session.
        """
        ...


def _response(status: str, body: bytes = b"") -> bytes:
    """Build a minimal HTTP/1.1 response that closes the connection.

    Args:
        status: The status line's code and reason, such as `200 OK`.
        body: The body.

    Returns:
        The response bytes.
    """
    head = (
        f"HTTP/1.1 {status}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n\r\n"
    )
    return head.encode() + body


def _authorized(head: bytes, token: Secret) -> bool:
    """Decide whether a request is a GET of the credentials path carrying the token.

    Args:
        head: The request line and headers.
        token: The endpoint's token.

    Returns:
        Whether to answer with credentials.
    """
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or parts[0] != "GET" or parts[1] != CREDENTIALS_PATH:  # noqa: PLR2004
        return False
    presented = [
        value.strip()
        for name, _, value in (line.partition(":") for line in lines[1:])
        if name.strip().lower() == "authorization"
    ]
    return len(presented) == 1 and hmac.compare_digest(
        presented[0].encode(), token.reveal().encode()
    )


@dataclass(frozen=True, slots=True)
class CredentialEndpoint:
    """A loopback container-credentials endpoint that serves the model role's sessions.

    Attributes:
        sock: The bound loopback socket.
        token: The value a request's `Authorization` header must carry.
        uri: The URI the AWS SDKs fetch credentials from.
    """

    sock: socket.socket
    token: Secret
    uri: str

    @classmethod
    def bind(cls) -> CredentialEndpoint:
        """Bind a loopback socket on a free port and choose a random token.

        Returns:
            The endpoint, not yet serving.
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind((LOOPBACK, 0))
        host, port = sock.getsockname()
        return cls(
            sock, Secret(secrets.token_urlsafe(32)), f"http://{host}:{port}{CREDENTIALS_PATH}"
        )

    @contextlib.asynccontextmanager
    async def serve(self, sessions: SessionSource) -> AsyncGenerator[None]:
        """Serve sessions until the context exits.

        Args:
            sessions: Where the sessions come from.

        Yields:
            Nothing; the endpoint serves while the context is open.
        """

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            """Answer one request and close the connection.

            Args:
                reader: The request stream.
                writer: The response stream.
            """
            try:
                writer.write(await self._answer(reader, sessions))
                await writer.drain()
            finally:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

        server = await asyncio.start_server(handle, sock=self.sock, limit=REQUEST_LIMIT)
        try:
            yield
        finally:
            server.close()
            await server.wait_closed()

    async def _answer(self, reader: asyncio.StreamReader, sessions: SessionSource) -> bytes:
        """Read one request and build its response.

        Args:
            reader: The request stream.
            sessions: Where the sessions come from.

        Returns:
            The response bytes.
        """
        try:
            head = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), timeout=REQUEST_TIMEOUT_SECONDS
            )
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return _response("400 Bad Request")
        if not _authorized(head, self.token):
            return _response("403 Forbidden")
        try:
            session = await sessions.current()
        except ModelCredentialsError as error:
            logger.warning("model role session unavailable", extra={"reason": str(error)})
            return _response("503 Service Unavailable")
        return _response("200 OK", session.document())


def cli_environment(inherited: Mapping[str, str], endpoint: CredentialEndpoint) -> dict[str, str]:
    """Build the environment the Agent SDK CLI inherits, holding only the model role.

    Args:
        inherited: The task's environment.
        endpoint: The endpoint serving the model role's sessions.

    Returns:
        The task's environment with its own credential variables blanked and the
        container-credentials variables pointing at the endpoint. Never log it.
    """
    return {
        **inherited,
        **dict.fromkeys(TASK_CREDENTIAL_VARIABLES, ""),
        "AWS_CONTAINER_CREDENTIALS_FULL_URI": endpoint.uri,
        "AWS_CONTAINER_AUTHORIZATION_TOKEN": endpoint.token.reveal(),
    }
