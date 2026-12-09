"""Tests that every test lands in exactly one suite, so the offline selection misses nothing."""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
OFFLINE = "unit or component or functional"
SUITES = ("unit", "component", "functional", "e2e")


def _collect(expression: str) -> list[str]:
    """Collect the test IDs a marker expression selects, in a fresh pytest process.

    Args:
        expression: The `-m` marker expression.

    Returns:
        The selected test IDs.
    """
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "-m",
            expression,
            "tests",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
    )
    assert result.returncode in {0, 5}, result.stdout + result.stderr
    return [line for line in result.stdout.splitlines() if "::" in line]


def test_only_e2e_tests_fall_outside_the_offline_suites() -> None:
    """Everything outside unit, component and functional lives under tests/e2e."""
    outside = _collect(f"not ({OFFLINE})")
    assert outside
    assert all(test_id.startswith("tests/e2e/") for test_id in outside)


def test_no_test_belongs_to_two_suites() -> None:
    """No test carries two suite markers."""
    pairs = [
        f"{first} and {second}"
        for index, first in enumerate(SUITES)
        for second in SUITES[index + 1 :]
    ]
    assert _collect(" or ".join(f"({pair})" for pair in pairs)) == []


def test_undeclared_modules_default_to_unit(request: pytest.FixtureRequest) -> None:
    """A module that declares no suite runs as unit."""
    assert request.node.get_closest_marker("unit") is not None


@pytest.mark.component
def test_declared_suite_replaces_the_default(request: pytest.FixtureRequest) -> None:
    """A declared suite stops the unit default from applying."""
    assert request.node.get_closest_marker("unit") is None
