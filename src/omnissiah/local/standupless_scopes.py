"""Read-only probes of the Standupless API scopes the tracker adapter and poller need.

A Standupless key carries a set of scopes, and the API answers 403 `INSUFFICIENT_SCOPE`
to a request outside them. `omnissiah config check` sends one cheap `GET` per read scope
the adapter calls, so a key that would fail at runtime fails the check instead, with each
missing scope named. Nothing here writes: `issues:write`, `projects:write` and `comments:write` (Standupless
has no `comments:read`) cannot be probed without a write, so they are listed for the
operator but not checked.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, TypeGuard
from urllib.parse import quote

import httpx

if TYPE_CHECKING:
    from collections.abc import Sequence

    from omnissiah.local.config import Secret

INSUFFICIENT_SCOPE: Final = "INSUFFICIENT_SCOPE"
UNPROBED_WRITE_SCOPES: Final = ("issues:write", "comments:write", "projects:write")


class ScopeVerdict(StrEnum):
    """What a probe found out about one scope.

    Attributes:
        GRANTED: The key read the probed resource.
        MISSING: The API refused the read with `INSUFFICIENT_SCOPE`.
        UNCHECKED: The probe could not tell, because the request failed some other way.
    """

    GRANTED = "granted"
    MISSING = "missing"
    UNCHECKED = "unchecked"


@dataclass(frozen=True, slots=True)
class ScopeProbe:
    """One read-only request that needs exactly one scope.

    Attributes:
        scope: The Standupless scope the request needs.
        path: The path under the workspace's API.
        needed_for: What the adapter uses the scope for, for the operator.
        limited: Whether the listing takes a `limit`, so the probe asks for one row.
    """

    scope: str
    path: str
    needed_for: str
    limited: bool


@dataclass(frozen=True, slots=True)
class ScopeResult:
    """The outcome of one probe.

    Attributes:
        probe: The probe that was sent.
        verdict: What it found out.
        detail: Why the scope is unchecked, or an empty string.
    """

    probe: ScopeProbe
    verdict: ScopeVerdict
    detail: str = ""


STANDUPLESS_SCOPE_PROBES: Final = (
    ScopeProbe("issues:read", "/issues", "reading issues and polling for changes", limited=True),
    ScopeProbe(
        "projects:read",
        "/projects",
        "project and initiative scopes and their documents",
        limited=True,
    ),
    ScopeProbe("teams:read", "/teams", "team statuses and labels", limited=False),
    ScopeProbe("members:read", "/members", "resolving members and mentions", limited=False),
    ScopeProbe("notifications:read", "/inbox", "mention summons from the inbox", limited=True),
)


def _is_object(value: object) -> TypeGuard[dict[str, object]]:
    """Report whether a decoded JSON value is an object.

    JSON object keys are always strings, so a dict decoded from JSON has string keys.

    Args:
        value: A value decoded from JSON.

    Returns:
        True if the value is a JSON object.
    """
    return isinstance(value, dict)


def _error_code(response: httpx.Response) -> str | None:
    """Extract the `error_code` from a Standupless error envelope.

    Args:
        response: The error response.

    Returns:
        The code from `{"detail": {"error_code": ...}}` or a bare `{"error_code": ...}`,
        or None when the body carries none.
    """
    try:
        body: object = response.json()
    except ValueError:
        return None
    if not _is_object(body):
        return None
    detail = body.get("detail")
    envelope = detail if _is_object(detail) else body
    code = envelope.get("error_code")
    return code if isinstance(code, str) else None


def classify(probe: ScopeProbe, response: httpx.Response) -> ScopeResult:
    """Turn one probe's response into a verdict on its scope.

    Args:
        probe: The probe that was sent.
        response: The API's answer.

    Returns:
        Granted on success, missing on 403 `INSUFFICIENT_SCOPE`, unchecked otherwise.
    """
    if response.is_success:
        return ScopeResult(probe, ScopeVerdict.GRANTED)
    code = _error_code(response)
    if response.status_code == HTTPStatus.FORBIDDEN and code == INSUFFICIENT_SCOPE:
        return ScopeResult(probe, ScopeVerdict.MISSING)
    detail = f"HTTP {response.status_code}" + (f" {code}" if code else "")
    return ScopeResult(probe, ScopeVerdict.UNCHECKED, detail)


async def probe_scopes(  # noqa: PLR0913
    api_url: str,
    workspace_id: str,
    token: Secret,
    *,
    timeout_seconds: float,
    probes: Sequence[ScopeProbe] = STANDUPLESS_SCOPE_PROBES,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[ScopeResult]:
    """Send each probe as a read-only `GET` and report what each scope turned out to be.

    Args:
        api_url: The API's base URL.
        workspace_id: The workspace the key belongs to.
        token: The Standupless key. It travels only in the `Authorization` header.
        timeout_seconds: The timeout applied to every request.
        probes: The probes to send, in order.
        transport: The transport to send requests through, or None for the network.

    Returns:
        One result per probe, in order.
    """
    workspace_path = f"/api/workspaces/{quote(workspace_id, safe='')}"
    headers = {"Authorization": f"Bearer {token.reveal()}"}
    results: list[ScopeResult] = []
    async with httpx.AsyncClient(
        base_url=api_url, timeout=timeout_seconds, transport=transport, headers=headers
    ) as client:
        for probe in probes:
            params = {"limit": 1} if probe.limited else None
            try:
                response = await client.get(f"{workspace_path}{probe.path}", params=params)
            except httpx.HTTPError as error:
                results.append(ScopeResult(probe, ScopeVerdict.UNCHECKED, type(error).__name__))
                continue
            results.append(classify(probe, response))
    return results


def missing_scope_problems(results: Sequence[ScopeResult]) -> list[str]:
    """Describe each scope the key lacks as a config problem.

    Args:
        results: The probes' results.

    Returns:
        One line per missing scope, naming it and what the adapter needs it for.
    """
    return [
        f"tracker: the Standupless key lacks the {result.probe.scope} scope, needed for "
        f"{result.probe.needed_for}"
        for result in results
        if result.verdict is ScopeVerdict.MISSING
    ]
