"""Tests that the README lists every GitHub App permission Omnissiah mints tokens with."""

from pathlib import Path
from typing import Final

from omnissiah.adapters.github.forge import (
    FORGE_PERMISSIONS,
    LOG_PERMISSIONS,
    RULE_SUITE_PERMISSIONS,
)
from omnissiah.adapters.github.git import GIT_PERMISSIONS
from omnissiah.adapters.github.poller import READ_PERMISSIONS
from omnissiah.local.plan import METADATA_ONLY

README: Final = Path(__file__).parent.parent / "README.md"
LEVELS: Final = ("read", "write", "admin")


def test_the_readme_lists_every_permission_a_token_asks_for() -> None:
    """Each narrowed token's permissions appear in the README at the highest level asked."""
    needed: dict[str, str] = {}
    for permissions in (
        FORGE_PERMISSIONS,
        LOG_PERMISSIONS,
        RULE_SUITE_PERMISSIONS,
        GIT_PERMISSIONS,
        READ_PERMISSIONS,
        METADATA_ONLY,
    ):
        for name, level in permissions.items():
            held = needed.get(name, "read")
            needed[name] = max(held, level, key=LEVELS.index)
    assert {"administration": "read", "actions": "read"}.items() <= needed.items()
    text = README.read_text(encoding="utf-8")
    listed = {f"`{name}: {level}`" for name, level in needed.items()}
    assert {entry for entry in listed if entry not in text} == set()
