"""Test suite markers: every test belongs to exactly one of unit, component, functional or e2e.

A module declares `component` or `functional` in its `pytestmark`. Tests under `tests/e2e`
are `e2e`, and every other test is `unit`. `pytest -m "unit or component or functional"`
therefore runs everything that needs no network.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    import pytest

SUITES: Final = {
    "unit": "one module at a time, no I/O beyond temporary files",
    "component": "one subsystem against the in-memory fakes or a local stand-in server",
    "functional": "the whole local process against the fakes, driven by event scripts",
    "e2e": "live services; needs network and credentials",
}
E2E_DIR: Final = Path(__file__).parent / "e2e"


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
