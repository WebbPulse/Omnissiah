"""RSA signing with an AWS KMS asymmetric key, holding no key material.

The message is hashed here and sent as a SHA-256 digest, the way an RS256 JWS is signed,
so the private half of the key never leaves KMS.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal, Protocol

from omnissiah.core.qa_accounts import ProvisioningError

if TYPE_CHECKING:
    from collections.abc import Mapping

type SigningAlgorithm = Literal["RSASSA_PKCS1_V1_5_SHA_256"]
type MessageType = Literal["DIGEST"]

KMS_SIGNING_ALGORITHM: Final[SigningAlgorithm] = "RSASSA_PKCS1_V1_5_SHA_256"
DIGEST_MESSAGE_TYPE: Final[MessageType] = "DIGEST"


class KmsClient(Protocol):
    """The slice of a boto3 KMS client the signer uses."""

    def sign(
        self,
        *,
        KeyId: str,  # noqa: N803
        Message: bytes,  # noqa: N803
        MessageType: MessageType,  # noqa: N803
        SigningAlgorithm: SigningAlgorithm,  # noqa: N803
    ) -> Mapping[str, object]:
        """Sign a message or digest.

        Args:
            KeyId: The key's id, ARN or alias.
            Message: The digest to sign.
            MessageType: `DIGEST`.
            SigningAlgorithm: The signing algorithm.

        Returns:
            The response, holding the raw signature under `Signature`.
        """
        ...

    def get_public_key(self, *, KeyId: str) -> Mapping[str, object]:  # noqa: N803
        """Read a key's public half.

        Args:
            KeyId: The key's id, ARN or alias.

        Returns:
            The response, holding the DER SubjectPublicKeyInfo under `PublicKey`.
        """
        ...


@dataclass(frozen=True, slots=True)
class KmsDigestSigner:
    """Signs with any RSA KMS key the client may use, off the event loop.

    Attributes:
        client: A KMS client.
    """

    client: KmsClient

    async def sign(self, key_id: str, message: bytes) -> bytes:
        """Sign a message with RSASSA-PKCS1-v1_5 over its SHA-256 digest.

        Args:
            key_id: The key's id, ARN or alias.
            message: The bytes to sign, such as a JWS signing input.

        Returns:
            The raw signature.

        Raises:
            ProvisioningError: If KMS refuses or answers without a signature.
        """
        digest = hashlib.sha256(message).digest()
        try:
            response = await asyncio.to_thread(
                self.client.sign,
                KeyId=key_id,
                Message=digest,
                MessageType=DIGEST_MESSAGE_TYPE,
                SigningAlgorithm=KMS_SIGNING_ALGORITHM,
            )
        except Exception as error:  # noqa: BLE001
            msg = f"kms:Sign with {key_id} failed with {type(error).__name__}"
            raise ProvisioningError(msg) from None
        signature = response.get("Signature")
        if not isinstance(signature, bytes):
            msg = f"kms:Sign with {key_id} answered without a signature"
            raise ProvisioningError(msg)
        return signature

    async def public_key(self, key_id: str) -> bytes:
        """Read the key's public half.

        Args:
            key_id: The key's id, ARN or alias.

        Returns:
            The DER SubjectPublicKeyInfo.

        Raises:
            ProvisioningError: If KMS refuses or answers without a public key.
        """
        try:
            response = await asyncio.to_thread(self.client.get_public_key, KeyId=key_id)
        except Exception as error:  # noqa: BLE001
            msg = f"kms:GetPublicKey for {key_id} failed with {type(error).__name__}"
            raise ProvisioningError(msg) from None
        der = response.get("PublicKey")
        if not isinstance(der, bytes):
            msg = f"kms:GetPublicKey for {key_id} answered without a public key"
            raise ProvisioningError(msg)
        return der
