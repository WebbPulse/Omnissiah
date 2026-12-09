"""Tests for ephemeral Standupless e2e users: KMS-signed admin tokens, create and delete."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import rsa

from omnissiah.adapters.aws import KmsDigestSigner
from omnissiah.adapters.standupless import E2eUserConfig, E2eUserProvisioner
from omnissiah.adapters.standupless.e2e_users import (
    ephemeral_email,
    generate_password,
    key_id_for_public_key,
)
from omnissiah.core.charter import QaAccount, SecretRef, SecretStore
from omnissiah.core.qa_accounts import (
    LoginCredentials,
    ProvisioningError,
    RoutingProvisioner,
    provisioned_accounts,
)
from omnissiah.observability.redaction import Redactor, redact_text
from tests.qa_account_fakes import FakeKms, InMemoryProvisioner, ephemeral_account

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from omnissiah.core.qa_accounts import TestAccountProvisioner

pytestmark = [pytest.mark.anyio, pytest.mark.component]

API = "https://api.staging.example.test"
USERS = f"{API}/api/auth/e2e/users"
ISSUER = "https://auth.staging.example.test"
AUDIENCE = "example-staging"
KEY = "alias/qa-identity"
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
CONFIG = E2eUserConfig(api_url=API, issuer=ISSUER + "/", audience=AUDIENCE)


@pytest.fixture(scope="module")
def private_key() -> rsa.RSAPrivateKey:
    """Generate the identity signing key once for the module."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def kms(private_key: rsa.RSAPrivateKey) -> FakeKms:
    """A KMS client holding the identity signing key."""
    return FakeKms({KEY: private_key})


@pytest.fixture
def redactor() -> Redactor:
    """The redactor the provisioner registers secrets with."""
    return Redactor()


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client closed after the test.

    Yields:
        The client.
    """
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture
def provisioner(http: httpx.AsyncClient, kms: FakeKms, redactor: Redactor) -> E2eUserProvisioner:
    """The provisioner under test."""
    return E2eUserProvisioner(
        http=http,
        signer=KmsDigestSigner(kms),
        config=CONFIG,
        register=redactor.add,
        run_id="sess-01ABC",
        clock=lambda: NOW,
    )


def _bearer(request: httpx.Request) -> str:
    """Read the bearer token from a request.

    Args:
        request: The request.

    Returns:
        The token.
    """
    scheme, _, token = request.headers["Authorization"].partition(" ")
    assert scheme == "Bearer"
    return token


def _created(request: httpx.Request) -> httpx.Response:
    """Answer a create the way the route does.

    Args:
        request: The create request.

    Returns:
        A 201 carrying a user id derived from the address.
    """
    body = json.loads(request.content)
    return httpx.Response(201, json={"user_id": f"u-{body['email']}", "email": body["email"]})


@respx.mock
async def test_provision_creates_user_with_kms_signed_admin_token(
    provisioner: E2eUserProvisioner, private_key: rsa.RSAPrivateKey, kms: FakeKms
) -> None:
    """The create call carries an RS256 admin token the deployment's JWKS would verify."""
    route = respx.post(USERS).mock(side_effect=_created)

    credentials = await provisioner.provision(ephemeral_account("alice", KEY))

    request = route.calls.last.request
    token = _bearer(request)
    header = jwt.get_unverified_header(token)
    claims = jwt.decode(
        token,
        private_key.public_key(),
        algorithms=["RS256"],
        audience=AUDIENCE,
        issuer=ISSUER,
        options={"verify_exp": False, "verify_iat": False, "verify_nbf": False},
    )
    der = kms.get_public_key(KeyId=KEY)["PublicKey"]
    assert isinstance(der, bytes)
    assert header["kid"] == key_id_for_public_key(der)
    assert claims["roles"] == ["admin"]
    assert claims["typ"] == "access"
    assert claims["exp"] - claims["iat"] == 600
    assert claims["iat"] == int(NOW.timestamp())
    body = json.loads(request.content)
    assert body["email"] == "e2e-sess-01abc-alice@e2e.invalid"
    assert body["password"] == credentials.password.reveal()
    assert credentials == LoginCredentials(
        account="alice",
        login="e2e-sess-01abc-alice@e2e.invalid",
        password=credentials.password,
        user_id="u-e2e-sess-01abc-alice@e2e.invalid",
        ephemeral=True,
    )
    assert kms.signed == [KEY]


@respx.mock
async def test_each_account_gets_its_own_user_and_password(
    provisioner: E2eUserProvisioner,
) -> None:
    """Two accounts in one session get distinct addresses and passwords."""
    respx.post(USERS).mock(side_effect=_created)
    alice = await provisioner.provision(ephemeral_account("alice", KEY))
    bob = await provisioner.provision(ephemeral_account("bob", KEY))
    assert alice.login != bob.login
    assert alice.password.reveal() != bob.password.reveal()


@respx.mock
async def test_password_and_token_are_redacted_everywhere(
    provisioner: E2eUserProvisioner, redactor: Redactor
) -> None:
    """The password and the admin token are registered before they can surface anywhere."""
    route = respx.post(USERS).mock(side_effect=_created)

    credentials = await provisioner.provision(ephemeral_account("alice", KEY))

    password = credentials.password.reveal()
    token = _bearer(route.calls.last.request)
    log_line = f"POST {USERS} Authorization: Bearer {token} body={{'password': '{password}'}}"
    finding = f"Signed in as {credentials.login} using {password}; token {token[:40]}"
    for text in (redact_text(log_line, redactor), redact_text(finding, redactor)):
        assert password not in text
        assert token not in text
    assert credentials.login in redact_text(finding, redactor)
    assert password not in repr(credentials)


@respx.mock
async def test_refused_create_reports_status_without_body(provisioner: E2eUserProvisioner) -> None:
    """A refusal names its status, error code and request id, never the body or secrets."""
    captured: list[str] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content)["password"])
        return httpx.Response(
            403,
            json={
                "error_code": "ADMIN_REQUIRED",
                "request_id": "req-9",
                "message": "echoed " + request.content.decode(),
            },
        )

    respx.post(USERS).mock(side_effect=refuse)

    with pytest.raises(ProvisioningError) as caught:
        await provisioner.provision(ephemeral_account("alice", KEY))

    message = str(caught.value)
    assert "403" in message
    assert "error_code=ADMIN_REQUIRED" in message
    assert "request_id=req-9" in message
    assert captured[0] not in message
    assert "echoed" not in message


@respx.mock
async def test_create_without_user_id_is_an_error(provisioner: E2eUserProvisioner) -> None:
    """A 201 with no user id is refused, since the user could never be deleted."""
    respx.post(USERS).mock(return_value=httpx.Response(201, json={"email": "x"}))
    with pytest.raises(ProvisioningError, match="no user id"):
        await provisioner.provision(ephemeral_account("alice", KEY))


@respx.mock
async def test_release_deletes_the_user_once(provisioner: E2eUserProvisioner) -> None:
    """Release deletes the user with a fresh admin token, and a second release is refused."""
    respx.post(USERS).mock(side_effect=_created)
    delete = respx.delete(re.compile(rf"{re.escape(USERS)}/.+")).mock(
        return_value=httpx.Response(200, json={"deleted": True})
    )
    credentials = await provisioner.provision(ephemeral_account("alice", KEY))

    await provisioner.release(credentials)

    request = delete.calls.last.request
    assert request.url.path == f"/api/auth/e2e/users/{credentials.user_id}"
    assert jwt.decode(_bearer(request), options={"verify_signature": False})["roles"] == ["admin"]
    with pytest.raises(ProvisioningError):
        await provisioner.release(credentials)


@respx.mock
async def test_failed_delete_is_reported(provisioner: E2eUserProvisioner) -> None:
    """A delete that is not 200 raises with its status."""
    respx.post(USERS).mock(side_effect=_created)
    respx.delete(re.compile(rf"{re.escape(USERS)}/.+")).mock(
        return_value=httpx.Response(403, json={"error_code": "NOT_EPHEMERAL_USER"})
    )
    credentials = await provisioner.provision(ephemeral_account("alice", KEY))
    with pytest.raises(ProvisioningError, match="NOT_EPHEMERAL_USER"):
        await provisioner.release(credentials)


@respx.mock
async def test_session_with_mixed_accounts_cleans_up(
    provisioner: E2eUserProvisioner,
) -> None:
    """A session with a stored and an ephemeral account deletes only the ephemeral user."""
    respx.post(USERS).mock(side_effect=_created)
    delete = respx.delete(re.compile(rf"{re.escape(USERS)}/.+")).mock(
        return_value=httpx.Response(200, json={"deleted": True})
    )
    stored = InMemoryProvisioner()
    routing: TestAccountProvisioner = RoutingProvisioner(stored=stored, ephemeral=provisioner)
    alice = QaAccount(name="alice", secret=SecretRef(SecretStore.ENVIRONMENT, "QA_ALICE"))

    async with provisioned_accounts(routing, [alice, ephemeral_account("bob", KEY)]) as made:
        assert made["bob"].login == "e2e-sess-01abc-bob@e2e.invalid"

    assert delete.call_count == 1
    assert stored.released == ["alice"]


async def test_signing_without_a_grant_fails_cleanly(http: httpx.AsyncClient) -> None:
    """A key the runner may not use fails provisioning before any request is sent."""
    provisioner = E2eUserProvisioner(
        http=http,
        signer=KmsDigestSigner(FakeKms()),
        config=CONFIG,
        register=Redactor().add,
        run_id="sess",
    )
    with pytest.raises(ProvisioningError, match="PermissionError"):
        await provisioner.provision(ephemeral_account("alice", KEY))


async def test_stored_account_is_refused(provisioner: E2eUserProvisioner) -> None:
    """The e2e user provisioner only provisions ephemeral-identity accounts."""
    account = QaAccount(name="alice", secret=SecretRef(SecretStore.ENVIRONMENT, "QA_ALICE"))
    with pytest.raises(ProvisioningError, match="not an ephemeral-identity"):
        await provisioner.provision(account)


@pytest.mark.parametrize("environment", ["production", "Prod "])
async def test_production_is_refused(http: httpx.AsyncClient, environment: str) -> None:
    """The provisioner cannot be built for a production deployment."""
    config = E2eUserConfig(api_url=API, issuer=ISSUER, audience=AUDIENCE, environment=environment)
    with pytest.raises(ProvisioningError, match="refused"):
        E2eUserProvisioner(
            http=http,
            signer=KmsDigestSigner(FakeKms()),
            config=config,
            register=Redactor().add,
            run_id="sess",
        )


def test_ephemeral_email_uses_the_reserved_domain() -> None:
    """Addresses are cleaned and always on `e2e.invalid`."""
    assert ephemeral_email(" Run_42/Alice ") == "e2e-run42alice@e2e.invalid"
    with pytest.raises(ValueError, match="run id"):
        ephemeral_email("__")


def test_generated_password_has_every_character_class() -> None:
    """Generated passwords meet a strict policy and are never repeated."""
    password = generate_password()
    assert len(password) == 32
    assert any(char.isupper() for char in password)
    assert any(char.islower() for char in password)
    assert any(char.isdigit() for char in password)
    assert not password.isalnum()
    assert generate_password() != password
    with pytest.raises(ValueError, match="at least 8"):
        generate_password(7)
