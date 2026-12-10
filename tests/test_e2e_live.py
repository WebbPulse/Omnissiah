"""Tests for recognizing the dedicated e2e Linear app actor."""

from __future__ import annotations

from typing import Final

from tests.e2e.live import LINEAR_E2E_APP_NAME, LINEAR_E2E_APP_USER_ID, foreign_app_problem

PRODUCT_APP_USER_ID: Final = "00000000-0000-4000-8000-000000000000"


def test_the_dedicated_e2e_app_actor_has_no_problem() -> None:
    """The e2e app's own app user is accepted."""
    viewer = {"id": LINEAR_E2E_APP_USER_ID, "displayName": "omnissiahci", "app": True}

    assert foreign_app_problem(viewer) is None


def test_another_apps_actor_is_named_as_a_shared_app() -> None:
    """Credentials for any other app are reported, naming the expected e2e app."""
    viewer = {"id": PRODUCT_APP_USER_ID, "displayName": "omnissiah", "app": True}

    problem = foreign_app_problem(viewer)

    assert problem is not None
    assert PRODUCT_APP_USER_ID in problem
    assert LINEAR_E2E_APP_NAME in problem
    assert "different scope set" in problem


def test_a_user_token_is_reported_as_not_an_app() -> None:
    """A token that acts as a person rather than an app is reported."""
    viewer = {"id": LINEAR_E2E_APP_USER_ID, "displayName": "tyler", "app": False}

    assert foreign_app_problem(viewer) == "the e2e Linear token does not act as an app"
