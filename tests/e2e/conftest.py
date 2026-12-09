"""Fixtures that authenticate the e2e suite against live services."""

from __future__ import annotations

import os

import pytest

from omnissiah.adapters.linear.app_token import mint_app_token
from omnissiah.core.models import Secret

REQUIRED_FLAG = "OMNISSIAH_E2E_REQUIRED"
CLIENT_ID_VAR = "LINEAR_E2E_CLIENT_ID"
CLIENT_SECRET_VAR = "LINEAR_E2E_CLIENT_SECRET"  # noqa: S105


@pytest.fixture
async def linear_app_token() -> Secret:
    """Mint a fresh Linear app-actor access token for the test.

    The suite is skipped where the e2e credentials are absent, such as on a pull
    request, and fails instead when the e2e workflow requires it to run.

    Returns:
        A newly minted access token for the e2e Linear app.
    """
    client_id = os.environ.get(CLIENT_ID_VAR, "")
    client_secret = os.environ.get(CLIENT_SECRET_VAR, "")
    if not client_id or not client_secret:
        reason = f"{CLIENT_ID_VAR} and {CLIENT_SECRET_VAR} are not set"
        if os.environ.get(REQUIRED_FLAG):
            pytest.fail(reason)
        pytest.skip(reason)
    return await mint_app_token(client_id, Secret(client_secret))
