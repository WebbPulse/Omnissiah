"""The e2e Linear app authenticates as its app actor with a freshly minted token."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from omnissiah.adapters.linear import LinearClient
from omnissiah.adapters.linear.parse import as_object
from omnissiah.adapters.linear.queries import VIEWER
from tests.e2e.live import foreign_app_problem

if TYPE_CHECKING:
    from omnissiah.core.models import Secret

pytestmark = pytest.mark.anyio


async def test_a_minted_token_acts_as_the_app_actor(linear_app_token: Secret) -> None:
    """A client-credentials token reaches Linear's API as the dedicated e2e app user."""
    client = LinearClient(linear_app_token)
    try:
        data = await client.execute("Viewer", VIEWER)
    finally:
        await client.aclose()

    viewer = as_object(data.get("viewer"), "viewer")
    assert foreign_app_problem(viewer) is None
