"""Tests for the Bedrock-only credentials the turn task serves to the Agent SDK CLI."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.cloud.turn_task.model_credentials import (
    SESSION_NAME,
    SESSION_SECONDS,
    TASK_CREDENTIAL_VARIABLES,
    CredentialEndpoint,
    ModelCredentialsError,
    ModelRoleCredentials,
    ModelSession,
    cli_environment,
    parse_session,
)
from omnissiah.core.models import AuthMode, RuntimeConfig, Secret
from omnissiah.runtime.agent_sdk import sdk_environment
from tests.fakes import ManualClock
from tests.turn_task.support import NOW

if TYPE_CHECKING:
    from collections.abc import Mapping

pytestmark = [pytest.mark.anyio, pytest.mark.unit]

ROLE: str = "arn:aws:iam::123456789012:role/omnissiah-turn-model"
TASK_ENVIRON: dict[str, str] = {
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/credentials/task-role-guid",
    "AWS_REGION": "us-west-2",
    "AWS_DEFAULT_REGION": "us-west-2",
    "ORG_ID": "acme",
    "PATH": "/usr/bin",
}


def assumed(key_id: str, expiration: datetime) -> dict[str, object]:
    """Build an `AssumeRole` response.

    Args:
        key_id: The access key ID.
        expiration: When the session ends.

    Returns:
        The response.
    """
    return {
        "Credentials": {
            "AccessKeyId": key_id,
            "SecretAccessKey": f"secret-{key_id}",
            "SessionToken": f"token-{key_id}",
            "Expiration": expiration,
        }
    }


@dataclass
class FakeSts:
    """An STS client that hands out numbered sessions an hour long.

    Attributes:
        clock: The current time.
        calls: The arguments of each `assume_role` call.
        fail: Whether to refuse.
    """

    clock: ManualClock
    calls: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    fail: bool = False

    def assume_role(
        self,
        *,
        RoleArn: str,  # noqa: N803
        RoleSessionName: str,  # noqa: N803
        DurationSeconds: int,  # noqa: N803
    ) -> Mapping[str, object]:
        """Record the call and answer with a new session.

        Args:
            RoleArn: The role.
            RoleSessionName: The session's name.
            DurationSeconds: How long the session lasts.

        Returns:
            The response.

        Raises:
            RuntimeError: If set to fail; its message carries a fake secret.
        """
        self.calls.append(
            {
                "RoleArn": RoleArn,
                "RoleSessionName": RoleSessionName,
                "DurationSeconds": DurationSeconds,
            }
        )
        if self.fail:
            msg = "denied for secret-leak"
            raise RuntimeError(msg)
        return assumed(f"KEY{len(self.calls)}", self.clock() + timedelta(seconds=DurationSeconds))


@dataclass
class FixedSessions:
    """A session source that answers with one session, or fails.

    Attributes:
        session: The session, or None to fail.
    """

    session: ModelSession | None

    async def current(self) -> ModelSession:
        """Return the session.

        Returns:
            The session.

        Raises:
            ModelCredentialsError: If there is none.
        """
        if self.session is None:
            msg = "no session"
            raise ModelCredentialsError(msg)
        return self.session


SESSION = ModelSession("KEY1", Secret("secret-1"), Secret("token-1"), NOW + timedelta(hours=1))


async def fetch(uri: str, headers: Mapping[str, str], path: str | None = None) -> tuple[int, bytes]:
    """Send one GET to the endpoint.

    Args:
        uri: The endpoint's URI.
        headers: The request headers.
        path: The path to request instead of the URI's.

    Returns:
        The status code and body.
    """
    authority, _, uri_path = uri.removeprefix("http://").partition("/")
    host, _, port = authority.partition(":")
    reader, writer = await asyncio.open_connection(host, int(port))
    lines = [f"GET {path or '/' + uri_path} HTTP/1.1", f"Host: {authority}"]
    lines += [f"{name}: {value}" for name, value in headers.items()]
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
    await writer.drain()
    response = await reader.read()
    writer.close()
    await writer.wait_closed()
    head, _, body = response.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), body


def test_a_session_renders_as_a_container_credentials_document() -> None:
    """The document carries the fields the AWS SDKs read, with a UTC expiration."""
    document = json.loads(SESSION.document())

    assert document == {
        "AccessKeyId": "KEY1",
        "SecretAccessKey": "secret-1",
        "Token": "token-1",
        "Expiration": "2026-01-01T01:10:00Z",
    }


def test_a_session_never_prints_its_secrets() -> None:
    """The session's repr hides the secret key and the token."""
    assert "secret-1" not in repr(SESSION)
    assert "token-1" not in repr(SESSION)


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"Credentials": "nope"},
        {"Credentials": {"AccessKeyId": "KEY", "SecretAccessKey": "s", "SessionToken": "t"}},
        {
            "Credentials": {
                "AccessKeyId": "",
                "SecretAccessKey": "s",
                "SessionToken": "t",
                "Expiration": NOW,
            }
        },
    ],
)
def test_an_incomplete_assume_role_response_is_refused(response: dict[str, object]) -> None:
    """A response without every credential field raises instead of serving a partial session."""
    with pytest.raises(ModelCredentialsError):
        parse_session(response)


async def test_the_model_role_is_assumed_for_an_hour_under_a_fixed_session_name() -> None:
    """The task asks STS for the model role by ARN, for the role-chaining maximum."""
    sts = FakeSts(ManualClock(NOW))

    session = await ModelRoleCredentials(sts, ROLE, clock=sts.clock).current()

    assert sts.calls == [
        {"RoleArn": ROLE, "RoleSessionName": SESSION_NAME, "DurationSeconds": SESSION_SECONDS}
    ]
    assert session.access_key_id == "KEY1"


async def test_a_session_is_reused_until_close_to_expiry_then_refreshed() -> None:
    """The role is assumed again only within the refresh margin of the session's end."""
    clock = ManualClock(NOW)
    sts = FakeSts(clock)
    credentials = ModelRoleCredentials(sts, ROLE, clock=clock)

    first = await credentials.current()
    clock.advance(timedelta(minutes=45))
    second = await credentials.current()
    clock.advance(timedelta(minutes=6))
    third = await credentials.current()

    assert (first.access_key_id, second.access_key_id, third.access_key_id) == (
        "KEY1",
        "KEY1",
        "KEY2",
    )


async def test_a_refused_assume_role_names_only_the_error_type() -> None:
    """STS failures surface as a credentials error that carries no message text."""
    sts = FakeSts(ManualClock(NOW), fail=True)

    with pytest.raises(ModelCredentialsError) as raised:
        await ModelRoleCredentials(sts, ROLE, clock=sts.clock).current()

    assert "secret-leak" not in str(raised.value)
    assert "RuntimeError" in str(raised.value)


async def test_the_endpoint_serves_the_session_to_a_request_with_its_token() -> None:
    """A GET carrying the token gets the session as a container-credentials document."""
    endpoint = CredentialEndpoint.bind()

    async with endpoint.serve(FixedSessions(SESSION)):
        status, body = await fetch(endpoint.uri, {"Authorization": endpoint.token.reveal()})

    assert status == 200
    assert json.loads(body)["AccessKeyId"] == "KEY1"


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "wrong"}, {"Authorization": ""}],
)
async def test_the_endpoint_refuses_a_request_without_its_token(headers: dict[str, str]) -> None:
    """Without the exact token the endpoint answers 403 and no credentials."""
    endpoint = CredentialEndpoint.bind()

    async with endpoint.serve(FixedSessions(SESSION)):
        status, body = await fetch(endpoint.uri, headers)

    assert status == 403
    assert b"secret-1" not in body


async def test_the_endpoint_serves_only_its_credentials_path() -> None:
    """Another path is refused even with the token."""
    endpoint = CredentialEndpoint.bind()

    async with endpoint.serve(FixedSessions(SESSION)):
        status, _ = await fetch(
            endpoint.uri, {"Authorization": endpoint.token.reveal()}, path="/other"
        )

    assert status == 403


async def test_the_endpoint_answers_503_when_no_session_can_be_had() -> None:
    """A failed assume answers 503, so the SDK retries instead of signing with nothing."""
    endpoint = CredentialEndpoint.bind()

    async with endpoint.serve(FixedSessions(None)):
        status, _ = await fetch(endpoint.uri, {"Authorization": endpoint.token.reveal()})

    assert status == 503


def test_the_endpoint_listens_on_loopback_only() -> None:
    """The endpoint binds 127.0.0.1, which the AWS SDKs accept for a full URI over HTTP."""
    endpoint = CredentialEndpoint.bind()
    try:
        assert endpoint.uri.startswith("http://127.0.0.1:")
        assert endpoint.uri.endswith("/credentials")
    finally:
        endpoint.sock.close()


def test_the_cli_environment_points_at_the_endpoint_and_drops_the_task_role() -> None:
    """The CLI's environment names the endpoint and blanks every task credential variable."""
    endpoint = CredentialEndpoint.bind()
    try:
        environ = cli_environment(TASK_ENVIRON, endpoint)
    finally:
        endpoint.sock.close()

    assert environ["AWS_CONTAINER_CREDENTIALS_FULL_URI"] == endpoint.uri
    assert environ["AWS_CONTAINER_AUTHORIZATION_TOKEN"] == endpoint.token.reveal()
    assert all(environ[name] == "" for name in TASK_CREDENTIAL_VARIABLES)
    assert environ["ORG_ID"] == "acme"


def test_the_sdk_child_gets_the_model_endpoint_and_not_the_task_role_uri() -> None:
    """Through the runtime's allowlist the CLI sees the endpoint, and the task role's URI blank."""
    endpoint = CredentialEndpoint.bind()
    try:
        inherited = cli_environment(TASK_ENVIRON, endpoint)
    finally:
        endpoint.sock.close()
    config = RuntimeConfig(model="m", auth_mode=AuthMode.BEDROCK, aws_region="us-west-2")

    env = sdk_environment(config.sdk_env(None), inherited)

    assert env["AWS_CONTAINER_CREDENTIALS_RELATIVE_URI"] == ""
    assert env["AWS_CONTAINER_CREDENTIALS_FULL_URI"] == endpoint.uri
    assert env["AWS_CONTAINER_AUTHORIZATION_TOKEN"] == endpoint.token.reveal()
    assert "task-role-guid" not in json.dumps(env)


def test_session_expiration_is_rendered_in_utc() -> None:
    """An expiration in another zone is converted before rendering."""
    zoned = ModelSession(
        "K", Secret("s"), Secret("t"), datetime(2026, 1, 1, 1, 0, tzinfo=UTC).astimezone()
    )

    assert json.loads(zoned.document())["Expiration"] == "2026-01-01T01:00:00Z"
