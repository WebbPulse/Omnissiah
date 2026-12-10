"""The Hypothesis profile loaded by `tests/conftest.py` holds for every property test."""

from __future__ import annotations

import os

from hypothesis import given, settings
from hypothesis import strategies as st


def test_the_loaded_profile_has_no_deadline() -> None:
    """No property test inherits a wall-clock deadline."""
    assert settings().deadline is None


def test_ci_derandomizes_and_local_runs_explore() -> None:
    """CI replays fixed examples; a local run draws fresh ones."""
    expected = os.environ.get("HYPOTHESIS_PROFILE", "ci" if os.environ.get("CI") else "dev") == "ci"
    assert settings().derandomize is expected


@settings(max_examples=5)
@given(st.integers())
def test_a_per_test_override_keeps_the_profile_deadline(value: int) -> None:
    """A decorator that sets other options still has no deadline."""
    assert isinstance(value, int)
    assert settings().deadline is None
