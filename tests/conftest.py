"""Test suite markers: every test belongs to exactly one of unit, component, functional or e2e.

A module declares `component` or `functional` in its `pytestmark`. Tests under `tests/e2e`
are `e2e`, and every other test is `unit`. `pytest -m "unit or component or functional"`
therefore runs everything that needs no network.

Hypothesis loads one of two profiles here, before any test module is imported, so every `@given`
test and every `@settings` decorator inherits it. Neither profile has a wall-clock deadline:
host load can make one example slow, and a property test must not fail on time. Locally the
`dev` profile draws fresh random examples on each run, so repeated runs keep exploring. Under
CI (the `CI` environment variable is set, as GitHub Actions does) the `ci` profile also
derandomizes, so a run is reproducible and a pull request cannot go red on an example that an
unrelated change happened to draw. Set `HYPOTHESIS_PROFILE` to pick a profile explicitly.

Every test runs under `tests.model_guard.block_real_models`, so a test that reaches a real
model client fails instead of spending model tokens.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

import pytest
from hypothesis import settings

from tests.model_guard import block_real_models

SUITES: Final = {
    "unit": "one module at a time, no I/O beyond temporary files",
    "component": "one subsystem against the in-memory fakes or a local stand-in server",
    "functional": "the whole local process against the fakes, driven by event scripts",
    "e2e": "live services; needs network and credentials",
}
E2E_DIR: Final = Path(__file__).parent / "e2e"

settings.register_profile("dev", deadline=None)
settings.register_profile("ci", deadline=None, derandomize=True)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci" if os.environ.get("CI") else "dev"))


def pytest_configure(config: pytest.Config) -> None:
    """Register the suite markers so `--strict-markers` accepts them.

    Args:
        config: The pytest config.
    """
    for name, description in SUITES.items():
        config.addinivalue_line("markers", f"{name}: {description}")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Give every test without a declared suite its default one.

    Args:
        items: The collected tests.
    """
    for item in items:
        if any(item.get_closest_marker(name) for name in SUITES):
            continue
        suite = "e2e" if item.path.is_relative_to(E2E_DIR) else "unit"
        item.add_marker(suite)


@pytest.fixture(autouse=True)
def no_model_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any test that reaches a real model client.

    Args:
        monkeypatch: The test's monkeypatch.
    """
    block_real_models(monkeypatch)
