"""Tests for the SaaS package's distribution boundary."""

import re
from importlib import metadata

import omnissiah_saas


def _requirement_names(distribution: str) -> set[str]:
    """Read the normalized names of a distribution's declared requirements.

    Args:
        distribution: The installed distribution to inspect.

    Returns:
        Each requirement's name, lowercased with runs of `-`, `_` and `.` folded to `-`.
    """
    names: set[str] = set()
    for requirement in metadata.requires(distribution) or []:
        match = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement)
        if match is not None:
            names.add(re.sub(r"[-_.]+", "-", match.group(0)).lower())
    return names


def test_saas_layer_depends_on_the_core_distribution() -> None:
    """The SaaS distribution declares the self-installable package as a dependency."""
    assert omnissiah_saas.CORE_DISTRIBUTION in _requirement_names("omnissiah-saas")


def test_core_distribution_does_not_depend_on_the_saas_layer() -> None:
    """The self-installable package never declares the SaaS layer or a WebbPulse package."""
    names = _requirement_names(omnissiah_saas.CORE_DISTRIBUTION)
    assert "omnissiah-saas" not in names
    assert not {name for name in names if name == "webbpulse" or name.startswith("webbpulse-")}
