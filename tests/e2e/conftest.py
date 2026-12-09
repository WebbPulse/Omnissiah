"""Fixtures that authenticate the e2e suite against live services and isolate each run."""

from __future__ import annotations

import os
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING, NoReturn

import pytest

from omnissiah.adapters.linear.app_token import mint_app_token
from tests.e2e.isolation import Cleaner, RunNamespace, Teardown, only, sweep
from tests.e2e.live import (
    LINEAR_CLIENT_ID,
    LINEAR_CLIENT_SECRET,
    REQUIRED_FLAG,
    StanduplessTenant,
    linear_tenant,
    open_cleaners,
    standupless_tenant,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from omnissiah.core.models import Secret


def _missing(reason: str) -> NoReturn:
    """Skip a test whose live tenant is not configured, or fail it where e2e is required.

    Args:
        reason: What is missing.
    """
    if os.environ.get(REQUIRED_FLAG):
        pytest.fail(reason)
    pytest.skip(reason)


@pytest.fixture
async def linear_app_token() -> Secret:
    """Mint a fresh Linear app-actor access token for the test.

    The suite is skipped where the e2e credentials are absent, such as on a pull
    request, and fails instead when the e2e workflow requires it to run.

    Returns:
        A newly minted access token for the e2e Linear app.
    """
    tenant = linear_tenant()
    if tenant is None:
        _missing(f"{LINEAR_CLIENT_ID} and {LINEAR_CLIENT_SECRET} are not set")
    return await mint_app_token(tenant.client_id, tenant.client_secret)


@pytest.fixture
def standupless() -> StanduplessTenant:
    """The Standupless e2e workspace, skipping or failing the test where it is absent.

    Returns:
        The tenant.
    """
    tenant = standupless_tenant()
    if tenant is None:
        _missing("the Standupless e2e workspace is not configured")
    return tenant


@pytest.fixture(scope="session")
def run_namespace() -> RunNamespace:
    """The namespace every live object this e2e run creates is tagged with.

    Returns:
        A namespace no concurrent run shares.
    """
    return RunNamespace.new()


@dataclass(frozen=True, slots=True)
class E2eRun:
    """One test's handle on its run's isolation.

    Attributes:
        namespace: The run's namespace; tag everything created with it.
        teardown: Cleanups for what the test made outside any listed tenant.
        cleaners: The configured tenants' cleaners, which remove the run's tagged
            objects once the test ends.
    """

    namespace: RunNamespace
    teardown: Teardown
    cleaners: tuple[Cleaner, ...]


@pytest.fixture
async def e2e_run(run_namespace: RunNamespace) -> AsyncIterator[E2eRun]:
    """Give a test its run's namespace, then remove everything the run tagged.

    The teardown runs in `finally`, so a failing test still cleans up. It removes only
    this run's objects, so a concurrent run's are untouched.

    Args:
        run_namespace: The run's namespace.

    Yields:
        The test's handle.

    Raises:
        AssertionError: If any of the run's objects could not be removed.
    """
    async with AsyncExitStack() as stack:
        cleaners = tuple(await open_cleaners(stack))
        run = E2eRun(run_namespace, Teardown(), cleaners)
        try:
            yield run
        finally:
            try:
                await run.teardown.run()
            finally:
                report = await sweep(cleaners, only(run_namespace))
                if not report.ok:
                    raise AssertionError(report.summary())
