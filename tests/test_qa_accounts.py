"""Tests for test-account provisioning: stored and routed credentials, lifecycle, redaction."""

from __future__ import annotations

import json

import pytest

from omnissiah.adapters.aws import SecretsManagerReader
from omnissiah.core.charter import QaAccount, SecretRef, SecretStore
from omnissiah.core.models import Secret
from omnissiah.core.qa_accounts import (
    EnvironmentSecretReader,
    LoginCredentials,
    ProvisioningError,
    RoutingProvisioner,
    RoutingSecretReader,
    StaticCredentialProvisioner,
    provisioned_accounts,
)
from omnissiah.observability.redaction import Redactor, redact, redact_text, redact_tokens
from tests.qa_account_fakes import (
    FakeSecretsManager,
    InMemoryProvisioner,
    InMemorySecretReader,
    ephemeral_account,
)

pytestmark = pytest.mark.anyio

PASSWORD = "correct-horse-battery-staple-42"  # noqa: S105
ALICE_REF = SecretRef(SecretStore.AWS_SECRETS_MANAGER, "example/staging/qa-alice")
ALICE = QaAccount(name="alice", secret=ALICE_REF)
BOB_REF = SecretRef(SecretStore.ENVIRONMENT, "QA_BOB")
BOB = QaAccount(name="bob", secret=BOB_REF)


def _stored(value: object) -> str:
    """Serialise a stored credential the way a secret store would hold it.

    Args:
        value: The JSON value.

    Returns:
        The JSON text.
    """
    return json.dumps(value)


async def test_static_provisioner_reads_login_and_password() -> None:
    """A stored JSON credential becomes a login and a wrapped password."""
    reader = InMemorySecretReader({ALICE_REF: _stored({"email": "a@x.test", "password": PASSWORD})})
    redactor = Redactor()
    provisioner = StaticCredentialProvisioner(reader, redactor.add)

    credentials = await provisioner.provision(ALICE)

    assert credentials.account == "alice"
    assert credentials.login == "a@x.test"
    assert credentials.password.reveal() == PASSWORD
    assert not credentials.ephemeral
    assert PASSWORD not in repr(credentials)
    assert credentials.describe() == "logged in as account alice"


@pytest.mark.parametrize("login_field", ["username", "email", "login"])
async def test_static_provisioner_accepts_each_login_field(login_field: str) -> None:
    """Any one of the login field names is read as the login."""
    reader = InMemorySecretReader({ALICE_REF: _stored({login_field: "a", "password": PASSWORD})})
    credentials = await StaticCredentialProvisioner(reader, Redactor().add).provision(ALICE)
    assert credentials.login == "a"


@pytest.mark.parametrize(
    "stored",
    [
        f"not json {PASSWORD}",
        _stored([PASSWORD]),
        _stored({"email": "a@x.test"}),
        _stored({"password": PASSWORD}),
        _stored({"email": "", "password": PASSWORD}),
    ],
)
async def test_malformed_stored_secret_fails_without_quoting_it(stored: str) -> None:
    """A malformed credential is refused with a message that never contains it."""
    reader = InMemorySecretReader({ALICE_REF: stored})
    with pytest.raises(ProvisioningError) as caught:
        await StaticCredentialProvisioner(reader, Redactor().add).provision(ALICE)
    assert "alice" in str(caught.value)
    assert PASSWORD not in str(caught.value)
    assert caught.value.__cause__ is None


async def test_environment_reader_reads_a_variable() -> None:
    """The environment store reads the named variable."""
    reader = EnvironmentSecretReader({"QA_BOB": f"  {PASSWORD}  "})
    assert (await reader.read(BOB_REF)).reveal() == PASSWORD


@pytest.mark.parametrize("environ", [{}, {"QA_BOB": "   "}])
async def test_environment_reader_refuses_unset_variable(environ: dict[str, str]) -> None:
    """An unset or blank variable is an error naming the variable."""
    with pytest.raises(ProvisioningError, match="QA_BOB"):
        await EnvironmentSecretReader(environ).read(BOB_REF)


async def test_environment_reader_refuses_other_stores() -> None:
    """The environment reader does not read Secrets Manager references."""
    with pytest.raises(ProvisioningError):
        await EnvironmentSecretReader({}).read(ALICE_REF)


async def test_secrets_manager_reader_reads_secret_string() -> None:
    """The Secrets Manager reader returns the secret's string value."""
    reader = SecretsManagerReader(FakeSecretsManager({ALICE_REF.id: PASSWORD}))
    assert (await reader.read(ALICE_REF)).reveal() == PASSWORD


async def test_secrets_manager_reader_hides_client_errors() -> None:
    """A failed read names the secret and the error type, without chaining the error."""
    reader = SecretsManagerReader(FakeSecretsManager())
    with pytest.raises(ProvisioningError, match="LookupError") as caught:
        await reader.read(ALICE_REF)
    assert caught.value.__cause__ is None


async def test_routing_reader_picks_reader_by_store() -> None:
    """Each reference goes to the reader for its store, and unknown stores are refused."""
    reader = RoutingSecretReader(
        {
            SecretStore.AWS_SECRETS_MANAGER: SecretsManagerReader(
                FakeSecretsManager({ALICE_REF.id: "from-aws"})
            ),
            SecretStore.ENVIRONMENT: EnvironmentSecretReader({"QA_BOB": "from-env"}),
        }
    )
    assert (await reader.read(ALICE_REF)).reveal() == "from-aws"
    assert (await reader.read(BOB_REF)).reveal() == "from-env"
    with pytest.raises(ProvisioningError, match="ephemeral-identity"):
        await reader.read(SecretRef(SecretStore.EPHEMERAL_IDENTITY, "alias/key"))


async def test_routing_provisioner_sends_ephemeral_accounts_to_ephemeral() -> None:
    """Ephemeral-identity accounts go to the ephemeral provisioner, the rest to the stored."""
    reader = InMemorySecretReader({ALICE_REF: _stored({"email": "a", "password": PASSWORD})})
    ephemeral = InMemoryProvisioner()
    provisioner = RoutingProvisioner(StaticCredentialProvisioner(reader, Redactor().add), ephemeral)

    stored = await provisioner.provision(ALICE)
    made = await provisioner.provision(ephemeral_account("carol"))
    await provisioner.release(stored)
    await provisioner.release(made)

    assert not stored.ephemeral
    assert made.ephemeral
    assert ephemeral.released == ["carol"]
    assert reader.reads == [ALICE_REF]


async def test_routing_provisioner_refuses_ephemeral_without_provisioner() -> None:
    """Without an ephemeral provisioner an ephemeral account is refused by name."""
    provisioner = RoutingProvisioner(InMemoryProvisioner())
    with pytest.raises(ProvisioningError, match="carol"):
        await provisioner.provision(ephemeral_account("carol"))


async def test_provisioned_accounts_releases_every_account_in_reverse() -> None:
    """A session gets every account by name, and all are released when it ends."""
    provisioner = InMemoryProvisioner()
    accounts = [ephemeral_account("alice"), ephemeral_account("bob")]

    async with provisioned_accounts(provisioner, accounts) as credentials:
        assert set(credentials) == {"alice", "bob"}
        assert credentials["alice"].login != credentials["bob"].login

    assert provisioner.released == ["bob", "alice"]
    assert provisioner.live == {}


async def test_provisioned_accounts_releases_made_accounts_when_one_fails() -> None:
    """When a later account fails, the ones already made are still released."""
    provisioner = InMemoryProvisioner(fail_on=frozenset({"bob"}))
    accounts = [ephemeral_account("alice"), ephemeral_account("bob")]

    with pytest.raises(ProvisioningError, match="bob"):
        async with provisioned_accounts(provisioner, accounts):
            pytest.fail("the session must not start")

    assert provisioner.released == ["alice"]


async def test_provisioned_accounts_releases_when_session_raises() -> None:
    """A failing session still releases its accounts and its own error propagates."""
    provisioner = InMemoryProvisioner()
    with pytest.raises(RuntimeError, match="boom"):
        async with provisioned_accounts(provisioner, [ephemeral_account("alice")]):
            raise RuntimeError("boom")  # noqa: EM101
    assert provisioner.released == ["alice"]


async def test_provisioned_accounts_attempts_every_release() -> None:
    """One failed release does not stop the others, and is reported afterwards."""
    provisioner = InMemoryProvisioner(fail_release_on=frozenset({"bob"}))
    accounts = [ephemeral_account("alice"), ephemeral_account("bob")]

    with pytest.raises(ProvisioningError, match="bob"):
        async with provisioned_accounts(provisioner, accounts):
            pass

    assert provisioner.released == ["bob", "alice"]


async def test_provisioned_passwords_are_redacted_from_text_and_snapshots() -> None:
    """Every provisioned password is masked in logs, DOM snapshots and filed findings."""
    redactor = Redactor()
    reader = InMemorySecretReader({ALICE_REF: _stored({"email": "a@x.test", "password": PASSWORD})})
    provisioner = RoutingProvisioner(
        StaticCredentialProvisioner(reader, redactor.add), InMemoryProvisioner(redactor.add)
    )

    async with provisioned_accounts(provisioner, [ALICE, ephemeral_account("bob")]) as made:
        passwords = [credentials.password.reveal() for credentials in made.values()]
        snapshot = (
            '- textbox "Password" [ref=e7]: ' + passwords[0] + "\n"
            "- generic: Signed in as a@x.test with " + passwords[1]
        )
        finding = f"Repro: log in, type {passwords[0]} then submit; bob saw {passwords[1]}."
        cleaned = [
            redact_text(snapshot, redactor),
            redact_tokens(finding, redactor),
            str(redact({"detail": [snapshot, finding]}, known=redactor)),
        ]

    for text in cleaned:
        for password in passwords:
            assert password not in text
    assert "a@x.test" in cleaned[0]


def test_login_credentials_repr_hides_password() -> None:
    """Credentials print without their password."""
    credentials = LoginCredentials(account="alice", login="a", password=Secret(PASSWORD))
    assert PASSWORD not in repr(credentials)
    assert PASSWORD not in str(credentials)
