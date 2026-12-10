"""Tests for the read-only Standupless scope probes behind `omnissiah config check`."""

from __future__ import annotations

import httpx
import pytest

from omnissiah.local.config import Secret
from omnissiah.local.standupless_scopes import (
    STANDUPLESS_SCOPE_PROBES,
    ScopeVerdict,
    missing_scope_problems,
    probe_scopes,
)

pytestmark = pytest.mark.anyio

API_URL = "https://api.example.test"
WORKSPACE = "01WORKSPACE"
TOKEN = "probe-token-value"  # noqa: S105
PROBED_SCOPES = [probe.scope for probe in STANDUPLESS_SCOPE_PROBES]
SCOPE_OF_PATH = {
    f"/api/workspaces/{WORKSPACE}{probe.path}": probe.scope for probe in STANDUPLESS_SCOPE_PROBES
}


def _api(missing: frozenset[str], seen: list[httpx.Request]) -> httpx.MockTransport:
    """Build a fake Standupless API that refuses the given scopes.

    Args:
        missing: The scopes the key lacks.
        seen: Filled in with every request the API receives.

    Returns:
        The transport.
    """

    def handle(request: httpx.Request) -> httpx.Response:
        """Answer one request as the API would for the fixed set of scopes.

        Args:
            request: The request.

        Returns:
            An empty listing, or 403 `INSUFFICIENT_SCOPE`.
        """
        seen.append(request)
        if SCOPE_OF_PATH[request.url.path] in missing:
            body = {"detail": {"error_code": "INSUFFICIENT_SCOPE", "message": "no"}}
            return httpx.Response(403, json=body)
        return httpx.Response(200, json={"items": []})

    return httpx.MockTransport(handle)


async def _probe(transport: httpx.AsyncBaseTransport) -> list[ScopeVerdict]:
    """Probe every scope through a transport.

    Args:
        transport: The fake API.

    Returns:
        The verdict for each probe, in order.
    """
    results = await probe_scopes(
        API_URL, WORKSPACE, Secret(TOKEN), timeout_seconds=1.0, transport=transport
    )
    assert [result.probe.scope for result in results] == PROBED_SCOPES
    return [result.verdict for result in results]


async def test_a_key_with_every_read_scope_passes_with_only_gets() -> None:
    """Every probe is a GET carrying the key, and a full key has no missing scope."""
    seen: list[httpx.Request] = []
    verdicts = await _probe(_api(frozenset(), seen))
    assert verdicts == [ScopeVerdict.GRANTED] * len(PROBED_SCOPES)
    assert {request.method for request in seen} == {"GET"}
    assert {request.headers["Authorization"] for request in seen} == {f"Bearer {TOKEN}"}
    assert len(seen) == len(PROBED_SCOPES)


@pytest.mark.parametrize(
    "scope", ["issues:read", "projects:read", "teams:read", "members:read", "notifications:read"]
)
async def test_each_missing_scope_is_named(scope: str) -> None:
    """A key without one scope fails that probe alone, and the problem names the scope."""
    results = await probe_scopes(
        API_URL,
        WORKSPACE,
        Secret(TOKEN),
        timeout_seconds=1.0,
        transport=_api(frozenset({scope}), []),
    )
    missing = [result.probe.scope for result in results if result.verdict is ScopeVerdict.MISSING]
    assert missing == [scope]
    (problem,) = missing_scope_problems(results)
    assert f"lacks the {scope} scope" in problem
    assert TOKEN not in problem


async def test_other_failures_are_unchecked_not_missing() -> None:
    """A 403 without `INSUFFICIENT_SCOPE`, a 500 or a network error leaves the scope unchecked."""

    def handle(request: httpx.Request) -> httpx.Response:
        """Fail each probe a different way.

        Args:
            request: The request.

        Returns:
            A failure response.

        Raises:
            httpx.ConnectError: For the members probe.
        """
        scope = SCOPE_OF_PATH[request.url.path]
        if scope == "issues:read":
            return httpx.Response(403, json={"detail": {"error_code": "FORBIDDEN"}})
        if scope == "members:read":
            msg = "refused"
            raise httpx.ConnectError(msg, request=request)
        return httpx.Response(500, text="not json")

    results = await probe_scopes(
        API_URL,
        WORKSPACE,
        Secret(TOKEN),
        timeout_seconds=1.0,
        transport=httpx.MockTransport(handle),
    )
    assert {result.verdict for result in results} == {ScopeVerdict.UNCHECKED}
    details = {result.probe.scope: result.detail for result in results}
    assert details["issues:read"] == "HTTP 403 FORBIDDEN"
    assert details["members:read"] == "ConnectError"
    assert details["teams:read"] == "HTTP 500"
    assert missing_scope_problems(results) == []


async def test_listings_ask_for_one_row() -> None:
    """Paged listings are probed with `limit=1`, and the unpaged ones with no query."""
    seen: list[httpx.Request] = []
    await _probe(_api(frozenset(), seen))
    queries = {SCOPE_OF_PATH[request.url.path]: dict(request.url.params) for request in seen}
    assert queries["issues:read"] == {"limit": "1"}
    assert queries["notifications:read"] == {"limit": "1"}
    assert queries["teams:read"] == {}
    assert queries["members:read"] == {}
