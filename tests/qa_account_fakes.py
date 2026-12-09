"""In-memory test-account provisioning, secret stores and a boto3-shaped KMS client.

Kept apart from `tests.fakes` so the provisioning fakes travel with the tests that use
them. Each is type-checked against its Protocol below.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed

from omnissiah.core.charter import QaAccount, SecretRef, SecretStore
from omnissiah.core.models import Secret
from omnissiah.core.qa_accounts import LoginCredentials, ProvisioningError, SecretRegistrar

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.adapters.aws import KmsClient, SecretsManagerClient
    from omnissiah.core.qa_accounts import SecretReader, TestAccountProvisioner


@dataclass(slots=True)
class InMemorySecretReader:
    """A `SecretReader` over a fixed mapping of references to values.

    Attributes:
        values: The value of each reference it can read.
        reads: Every reference read, in order.
    """

    values: dict[SecretRef, str] = field(default_factory=dict[SecretRef, str])
    reads: list[SecretRef] = field(default_factory=list[SecretRef])

    async def read(self, ref: SecretRef) -> Secret:
        """Read a secret from the mapping.

        Args:
            ref: The reference.

        Returns:
            Its value.

        Raises:
            ProvisioningError: If the mapping has no such reference.
        """
        self.reads.append(ref)
        value = self.values.get(ref)
        if value is None:
            msg = f"no secret {ref.id} in {ref.store}"
            raise ProvisioningError(msg)
        return Secret(value)


@dataclass(slots=True)
class InMemoryProvisioner:
    """A `TestAccountProvisioner` that makes up ephemeral users and remembers them.

    Attributes:
        register: Registers each password for redaction.
        fail_on: Account names whose provisioning fails.
        fail_release_on: Account names whose release fails.
        live: The credentials provisioned and not yet released, by account name.
        released: Account names released, in order.
    """

    register: SecretRegistrar = lambda _value: None
    fail_on: frozenset[str] = frozenset()
    fail_release_on: frozenset[str] = frozenset()
    live: dict[str, LoginCredentials] = field(default_factory=dict[str, LoginCredentials])
    released: list[str] = field(default_factory=list[str])

    async def provision(self, account: QaAccount) -> LoginCredentials:
        """Make up a user for an account.

        Args:
            account: The charter's account.

        Returns:
            A fresh address and random password.

        Raises:
            ProvisioningError: If the account is in `fail_on`.
        """
        if account.name in self.fail_on:
            msg = f"account {account.name} cannot be provisioned"
            raise ProvisioningError(msg)
        password = secrets.token_urlsafe(24)
        self.register(password)
        credentials = LoginCredentials(
            account=account.name,
            login=f"{account.name}@example.invalid",
            password=Secret(password),
            user_id=f"user-{account.name}",
            ephemeral=True,
        )
        self.live[account.name] = credentials
        return credentials

    async def release(self, credentials: LoginCredentials) -> None:
        """Forget a user.

        Args:
            credentials: What `provision` returned.

        Raises:
            ProvisioningError: If the account is in `fail_release_on`.
        """
        self.released.append(credentials.account)
        if credentials.account in self.fail_release_on:
            msg = f"account {credentials.account} could not be released"
            raise ProvisioningError(msg)
        del self.live[credentials.account]


@dataclass(slots=True)
class FakeSecretsManager:
    """A boto3-shaped Secrets Manager client over a mapping.

    Attributes:
        values: The `SecretString` of each secret id.
    """

    values: dict[str, str] = field(default_factory=dict[str, str])

    def get_secret_value(self, *, SecretId: str) -> Mapping[str, object]:  # noqa: N803
        """Read a secret.

        Args:
            SecretId: The secret's id.

        Returns:
            A response carrying `SecretString`.

        Raises:
            LookupError: If the secret does not exist, as boto3 raises a client error.
        """
        if SecretId not in self.values:
            raise LookupError(SecretId)
        return {"Name": SecretId, "SecretString": self.values[SecretId]}


@dataclass(slots=True)
class FakeKms:
    """A boto3-shaped KMS client holding one RSA key per key id.

    Attributes:
        keys: The private key of each key id it may use.
        signed: The key ids signed with, in order.
    """

    keys: dict[str, rsa.RSAPrivateKey] = field(default_factory=dict[str, rsa.RSAPrivateKey])
    signed: list[str] = field(default_factory=list[str])

    def sign(
        self,
        *,
        KeyId: str,  # noqa: N803
        Message: bytes,  # noqa: N803
        MessageType: str,  # noqa: N803
        SigningAlgorithm: str,  # noqa: N803
    ) -> Mapping[str, object]:
        """Sign a SHA-256 digest with RSASSA-PKCS1-v1_5.

        Args:
            KeyId: The key id.
            Message: The digest.
            MessageType: Must be `DIGEST`.
            SigningAlgorithm: Must be `RSASSA_PKCS1_V1_5_SHA_256`.

        Returns:
            A response carrying `Signature`.

        Raises:
            PermissionError: If the key id is unknown, as a missing grant would.
            ValueError: If the call is not a SHA-256 digest signature.
        """
        if KeyId not in self.keys:
            raise PermissionError(KeyId)
        if (
            MessageType != "DIGEST"
            or SigningAlgorithm != "RSASSA_PKCS1_V1_5_SHA_256"
            or len(Message) != hashlib.sha256().digest_size
        ):
            msg = "only SHA-256 digests are signed"
            raise ValueError(msg)
        self.signed.append(KeyId)
        signature = self.keys[KeyId].sign(Message, padding.PKCS1v15(), Prehashed(hashes.SHA256()))
        return {"KeyId": KeyId, "Signature": signature}

    def get_public_key(self, *, KeyId: str) -> Mapping[str, object]:  # noqa: N803
        """Read a key's public half.

        Args:
            KeyId: The key id.

        Returns:
            A response carrying the DER `PublicKey`.

        Raises:
            PermissionError: If the key id is unknown.
        """
        if KeyId not in self.keys:
            raise PermissionError(KeyId)
        der = (
            self.keys[KeyId]
            .public_key()
            .public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        return {"KeyId": KeyId, "PublicKey": der}


def ephemeral_account(name: str, key_id: str = "alias/qa-identity") -> QaAccount:
    """Build an `ephemeral-identity` charter account.

    Args:
        name: The account's name.
        key_id: The KMS key it signs with.

    Returns:
        The account.
    """
    return QaAccount(name=name, secret=SecretRef(SecretStore.EPHEMERAL_IDENTITY, key_id))


if TYPE_CHECKING:
    _reader: SecretReader = InMemorySecretReader()
    _provisioner: TestAccountProvisioner = InMemoryProvisioner()
    _secrets_manager: SecretsManagerClient = FakeSecretsManager()
    _kms: KmsClient = FakeKms()
