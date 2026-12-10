"""Tests for reading SecureString parameters from SSM Parameter Store."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.adapters.aws import ParameterStoreError, ParameterStoreReader
from tests.ingress.support import FakeSsm

if TYPE_CHECKING:
    from collections.abc import Mapping

NAME: Final = "/omnissiah/trackers/standupless"
VALUE: Final = "stup_token_value"

pytestmark = pytest.mark.anyio


class EmptyParameterSsm:
    """An SSM client whose parameter carries no string value."""

    def get_parameter(self, *, Name: str, WithDecryption: bool) -> Mapping[str, object]:  # noqa: N803
        """Answer with a parameter that has no value.

        Args:
            Name: The parameter.
            WithDecryption: Ignored.

        Returns:
            A response whose parameter holds no `Value`.
        """
        del WithDecryption
        return {"Parameter": {"Name": Name}}


async def test_the_reader_returns_the_decrypted_value() -> None:
    """The reader returns the parameter's value as a secret."""
    reader = ParameterStoreReader(FakeSsm({NAME: VALUE}))

    secret = await reader.read(NAME)

    assert secret.reveal() == VALUE


async def test_a_missing_parameter_is_an_error_that_names_it() -> None:
    """A failed read raises an error naming the parameter and the error type only."""
    reader = ParameterStoreReader(FakeSsm())

    with pytest.raises(ParameterStoreError, match=NAME) as raised:
        await reader.read(NAME)

    assert "AwsError" in str(raised.value)


async def test_a_parameter_without_a_value_is_an_error() -> None:
    """A response with no string value raises instead of returning an empty secret."""
    reader = ParameterStoreReader(EmptyParameterSsm())

    with pytest.raises(ParameterStoreError, match="holds no string value"):
        await reader.read(NAME)


async def test_the_error_never_carries_the_client_error_text() -> None:
    """The client's own error text, which could echo a value, stays out of the message."""
    reader = ParameterStoreReader(FakeSsm(fail=RuntimeError(VALUE)))

    with pytest.raises(ParameterStoreError) as raised:
        await reader.read(NAME)

    assert VALUE not in str(raised.value)
