"""The local credential source: environment references and credential helpers."""

import sys

import pytest

from omnissiah.core.tool_profiles import CredentialRef, CredentialRefKind, ToolProfileError
from omnissiah.local.credential_refs import LocalCredentialSource

pytestmark = [pytest.mark.anyio, pytest.mark.component]

FAKE_TOKEN = "fake-helper-token-0123456789"  # noqa: S105


def _helper(code: str) -> CredentialRef:
    """Build a reference to a Python one-liner credential helper.

    Args:
        code: The program.

    Returns:
        The reference.
    """
    return CredentialRef(CredentialRefKind.COMMAND, (sys.executable, "-c", code))


async def test_an_env_reference_reads_omnissiahs_own_environment() -> None:
    """An env reference reads the named variable, trimmed."""
    source = LocalCredentialSource({"OPERATOR_TF_TOKEN": f" {FAKE_TOKEN}\n"})
    ref = CredentialRef(CredentialRefKind.ENV, ("OPERATOR_TF_TOKEN",))
    assert (await source.resolve(ref)).reveal() == FAKE_TOKEN


async def test_an_unset_env_reference_fails() -> None:
    """An unset variable does not resolve, and the error names only the reference."""
    source = LocalCredentialSource({})
    ref = CredentialRef(CredentialRefKind.ENV, ("OPERATOR_TF_TOKEN",))
    with pytest.raises(ToolProfileError, match="env:OPERATOR_TF_TOKEN resolved to nothing"):
        await source.resolve(ref)


async def test_a_helper_reference_reads_its_standard_output() -> None:
    """A credential helper's standard output is the value; its standard error is dropped."""
    code = f"import sys; print('noise', file=sys.stderr); print('{FAKE_TOKEN}')"
    assert (await LocalCredentialSource({}).resolve(_helper(code))).reveal() == FAKE_TOKEN


async def test_a_failing_helper_fails_without_echoing_its_output() -> None:
    """A helper that exits non-zero does not resolve, and its output is not in the error."""
    code = f"import sys; print('{FAKE_TOKEN}'); sys.exit(3)"
    with pytest.raises(ToolProfileError, match="exited 3") as error:
        await LocalCredentialSource({}).resolve(_helper(code))
    assert FAKE_TOKEN not in str(error.value)


async def test_a_missing_helper_fails() -> None:
    """A helper that cannot start does not resolve."""
    ref = CredentialRef(CredentialRefKind.COMMAND, ("/nonexistent/credential-helper",))
    with pytest.raises(ToolProfileError, match="could not start"):
        await LocalCredentialSource({}).resolve(ref)


async def test_a_slow_helper_times_out() -> None:
    """A helper that outlives its timeout is killed and does not resolve."""
    source = LocalCredentialSource({}, timeout=0.2)
    with pytest.raises(ToolProfileError, match="timed out"):
        await source.resolve(_helper("import time; time.sleep(30)"))
