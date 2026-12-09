"""A `SecretReader` for AWS Secrets Manager."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from omnissiah.core.charter import SecretRef, SecretStore
from omnissiah.core.models import Secret
from omnissiah.core.qa_accounts import ProvisioningError

if TYPE_CHECKING:
    from collections.abc import Mapping


class SecretsManagerClient(Protocol):
    """The slice of a boto3 Secrets Manager client the reader uses."""

    def get_secret_value(self, *, SecretId: str) -> Mapping[str, object]:  # noqa: N803
        """Read a secret's current version.

        Args:
            SecretId: The secret's name or ARN.

        Returns:
            The response, holding the value under `SecretString`.
        """
        ...


@dataclass(frozen=True, slots=True)
class SecretsManagerReader:
    """Reads `aws-secrets-manager` references, off the event loop.

    Attributes:
        client: A Secrets Manager client.
    """

    client: SecretsManagerClient

    async def read(self, ref: SecretRef) -> Secret:
        """Read a secret's current string value.

        Args:
            ref: An `aws-secrets-manager` reference.

        Returns:
            The secret's value.

        Raises:
            ProvisioningError: If the reference is for another store, the call fails, or
                the secret holds no string. The message names the secret, never its value
                or the client's error text.
        """
        if ref.store is not SecretStore.AWS_SECRETS_MANAGER:
            msg = f"the Secrets Manager reader cannot read a {ref.store} secret"
            raise ProvisioningError(msg)
        try:
            response = await asyncio.to_thread(self.client.get_secret_value, SecretId=ref.id)
        except Exception as error:  # noqa: BLE001
            msg = f"reading secret {ref.id} failed with {type(error).__name__}"
            raise ProvisioningError(msg) from None
        value = response.get("SecretString")
        if not isinstance(value, str) or not value:
            msg = f"secret {ref.id} holds no string value"
            raise ProvisioningError(msg)
        return Secret(value)
