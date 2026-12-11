"""Tests for the budgets section's routes: today's budgets and per-scope budget edits."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest
from fastapi.testclient import TestClient

from omnissiah.core.budget import usd_to_micro
from omnissiah.core.manifest import load_manifest
from omnissiah.core.models import AgentId, Reservation
from omnissiah.local.budget_store import SqliteBudget
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.http import create_app, new_token
from tests.fakes import ManualClock

pytestmark = pytest.mark.component

PORT: Final = 8767
TOKEN: Final = new_token()
NOW: Final = datetime(2026, 12, 10, 9, tzinfo=UTC)
CORE: Final = AgentId("project-OMNI")
CONFIG: Final = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "standupless"
workspace_id = "ws-1"
"""
MANIFEST: Final = """\
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
    checks: [pytest]
    autonomy: propose
    model: claude-opus-5-5
  - id: site
    tracker: {kind: project, id: WEB}
    repos:
      - repo: WebbPulse/WebbPulse-Site
        paths: ["**"]
    checks: [pytest]
    autonomy: observe
    model: claude-opus-5-5
"""


def _client(tmp_path: Path, config: str = CONFIG) -> TestClient:
    """Install a config and manifest, and open a signed-in client on the server over them.

    Args:
        tmp_path: The directory to write into.
        config: The config file's text.

    Returns:
        The client.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(config)
    service = LocalConfigService(path, {}, clock=lambda: NOW)
    app = create_app(service, token=TOKEN, port=PORT, bundle=tmp_path / "no-bundle")
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
    response = client.get("/session", params={"token": TOKEN}, follow_redirects=False)
    assert response.status_code == 303
    return client


async def _spend(tmp_path: Path, usd: float, held_usd: float) -> None:
    """Settle spend against the omnissiah scope and hold more against the ceiling today.

    Args:
        tmp_path: The install directory.
        usd: What the omnissiah scope's turn settles, in US dollars.
        held_usd: What a further turn still holds, in US dollars.
    """
    ledger = SqliteBudget(
        tmp_path / "data",
        usd_to_micro(4),
        clock=ManualClock(NOW),
        scope_caps={"omnissiah": usd_to_micro(3), "site": usd_to_micro(2)},
    )
    try:
        settled = await ledger.reserve(CORE, usd_to_micro(usd), ("omnissiah",))
        assert isinstance(settled, Reservation)
        await ledger.settle(settled, usd_to_micro(usd))
        held = await ledger.reserve(CORE, usd_to_micro(held_usd))
        assert isinstance(held, Reservation)
    finally:
        ledger.close()


def test_budgets_before_any_spend_read_as_unspent_and_uncapped(tmp_path: Path) -> None:
    """With no caps and no ledger, the screen's read shows nothing spent and no limits."""
    body = _client(tmp_path).get("/api/budgets").json()
    assert body["day"] == "2026-12-10"
    assert body["resets_at"] == "2026-12-11T00:00:00Z"
    assert body["ceiling"] == {"daily_budget_usd": None, "source": "unset"}
    assert (body["spent_usd"], body["remaining_usd"], body["at_cap"]) == (0, None, False)
    assert body["warnings"] == []
    assert [(scope["scope_id"], scope["daily_budget_usd"]) for scope in body["scopes"]] == [
        ("omnissiah", None),
        ("site", None),
    ]


def test_budgets_report_todays_spend_at_cap_and_warnings(tmp_path: Path) -> None:
    """Spend from the ledger, the at-cap state and the over-ceiling warning all show."""
    client = _client(tmp_path)
    assert client.put("/api/global-cap", json={"daily_budget_usd": 4}).status_code == 200
    assert client.put("/api/budgets/scopes/omnissiah", json={"daily_budget_usd": 3}).is_success
    assert client.put("/api/budgets/scopes/site", json={"daily_budget_usd": 2}).is_success
    asyncio.run(_spend(tmp_path, 3, 0.5))
    body = client.get("/api/budgets").json()
    assert (body["spent_usd"], body["committed_usd"], body["remaining_usd"]) == (3, 3.5, 0.5)
    assert body["at_cap"] is False
    core, site = body["scopes"]
    assert core == {
        "scope_id": "omnissiah",
        "enabled": True,
        "daily_budget_usd": 3,
        "spent_usd": 3,
        "committed_usd": 3,
        "remaining_usd": 0,
        "at_cap": True,
    }
    assert (site["remaining_usd"], site["at_cap"]) == (2, False)
    warning = (
        "scope daily budgets add up to $5.00, more than the global daily ceiling "
        "daily_budget_usd $4.00"
    )
    assert body["warnings"] == [warning]


def test_a_scope_without_a_budget_shows_its_spend(tmp_path: Path) -> None:
    """A scope with no budget reports today's spend and holds but no remaining or cap."""
    client = _client(tmp_path)
    ledger = SqliteBudget(tmp_path / "data", None, clock=ManualClock(NOW))

    async def spend() -> None:
        """Settle $1.25 and hold $0.50 against the unbudgeted site scope."""
        settled = await ledger.reserve(CORE, usd_to_micro(2), ("site",))
        assert isinstance(settled, Reservation)
        await ledger.settle(settled, usd_to_micro(1.25))
        assert isinstance(await ledger.reserve(CORE, usd_to_micro(0.5), ("site",)), Reservation)

    try:
        asyncio.run(spend())
    finally:
        ledger.close()
    site = client.get("/api/budgets").json()["scopes"][1]
    assert site == {
        "scope_id": "site",
        "enabled": True,
        "daily_budget_usd": None,
        "spent_usd": 1.25,
        "committed_usd": 1.75,
        "remaining_usd": None,
        "at_cap": False,
    }


def test_a_scope_budget_is_set_and_cleared_through_the_manifest(tmp_path: Path) -> None:
    """Setting writes the manifest, repeating changes nothing, and null turns it off."""
    client = _client(tmp_path)
    set_budget = client.put("/api/budgets/scopes/site", json={"daily_budget_usd": 2.5})
    assert set_budget.json() == {"scope_id": "site", "daily_budget_usd": 2.5, "changed": True}
    assert load_manifest(tmp_path / "manifest.yaml").scope("site").daily_budget_usd == 2.5
    again = client.put("/api/budgets/scopes/site", json={"daily_budget_usd": 2.5}).json()
    assert again["changed"] is False
    cleared = client.put("/api/budgets/scopes/site", json={"daily_budget_usd": None}).json()
    assert cleared == {"scope_id": "site", "daily_budget_usd": None, "changed": True}
    assert (tmp_path / "manifest.yaml").read_text() == MANIFEST


def test_an_unknown_scope_budget_is_a_404(tmp_path: Path) -> None:
    """A scope the manifest does not have answers 404 and leaves the manifest alone."""
    response = _client(tmp_path).put("/api/budgets/scopes/nope", json={"daily_budget_usd": 1})
    assert response.status_code == 404
    assert (tmp_path / "manifest.yaml").read_text() == MANIFEST


@pytest.mark.parametrize("value", [0, -2, "lots"])
def test_an_invalid_scope_budget_is_refused(tmp_path: Path, value: object) -> None:
    """A budget that is not a positive number is a 422 and leaves the manifest alone."""
    response = _client(tmp_path).put("/api/budgets/scopes/site", json={"daily_budget_usd": value})
    assert response.status_code == 422
    assert (tmp_path / "manifest.yaml").read_text() == MANIFEST


def test_strict_scope_budgets_refuse_a_budget_over_the_ceiling(tmp_path: Path) -> None:
    """With strict scope budgets, a budget past the ceiling is refused with its problem."""
    strict = CONFIG.replace(
        "[tracker]", "strict_scope_budgets = true\ndaily_budget_usd = 2\n\n[tracker]"
    )
    client = _client(tmp_path, strict)
    response = client.put("/api/budgets/scopes/site", json={"daily_budget_usd": 3})
    assert response.status_code == 422
    assert response.json()["detail"] == "the write was refused"
    assert "more than the global daily ceiling" in response.json()["problems"][0]
    assert client.get("/api/budgets").json()["strict_scope_budgets"] is True
    assert (tmp_path / "manifest.yaml").read_text() == MANIFEST
