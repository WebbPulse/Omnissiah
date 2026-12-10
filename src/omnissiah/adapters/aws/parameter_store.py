"""A reader for SecureString parameters in AWS Systems Manager Parameter Store."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, cast

from omnissiah.core.models import Secret

if TYPE_CHECKING:
    from collections.abc import Mapping


class ParameterStoreError(Exception):
    """A parameter could not be read. The message never carries its value."""


class ParameterStoreClient(Protocol):
    """The slice of a boto3 SSM client the reader uses."""

    def get_parameter(self, *, Name: str, WithDecryption: bool) -> Mapping[str, object]:  # noqa: N803
        """Read a parameter.

        Args:
            Name: The parameter's name or ARN.
            WithDecryption: Whether to decrypt a SecureString.

        Returns:
            The response, holding the value under `Parameter.Value`.
        """
        ...


@dataclass(frozen=True, slots=True)
class ParameterStoreReader:
    """Reads a SecureString parameter's decrypted value, off the event loop.

    Attributes:
        client: An SSM client.
    """

    client: ParameterStoreClient

    async def read(self, name: str) -> Secret:
        """Read a parameter's current value.

        Args:
            name: The parameter's name or ARN.

        Returns:
            The decrypted value.

        Raises:
            ParameterStoreError: If the call fails or the parameter holds no string. The
                message names the parameter, never its value or the client's error text.
        """
        try:
            response = await asyncio.to_thread(
                self.client.get_parameter, Name=name, WithDecryption=True
            )
        except Exception as error:  # noqa: BLE001
            msg = f"reading parameter {name} failed with {type(error).__name__}"
            raise ParameterStoreError(msg) from None
        parameter = response.get("Parameter")
        value = (
            cast("dict[str, object]", parameter).get("Value")
            if isinstance(parameter, dict)
            else None
        )
        if not isinstance(value, str) or not value:
            msg = f"parameter {name} holds no string value"
            raise ParameterStoreError(msg)
        return Secret(value)
