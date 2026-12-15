"""Tests that the App's permissions have one source: the README, the manifest and every token."""

from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

import pytest

from omnissiah.adapters.github.forge import (
    FORGE_PERMISSIONS,
    LOG_PERMISSIONS,
    RULE_SUITE_PERMISSIONS,
)
from omnissiah.adapters.github.git import GIT_PERMISSIONS
from omnissiah.adapters.github.permissions import (
    APP_EVENTS,
    APP_PERMISSIONS,
    EVENT_PERMISSIONS,
    GRANT_STEPS,
    LEVELS,
    METADATA_ONLY,
    MissingPermission,
    app_manifest,
    missing_permissions,
    narrowed,
)
from omnissiah.adapters.github.poller import READ_PERMISSIONS
from omnissiah.cloud.router.files import CHECK_PERMISSIONS, ROUTER_PERMISSIONS

if TYPE_CHECKING:
    from omnissiah.adapters.github.auth import PermissionLevel

README: Final = Path(__file__).parent.parent / "README.md"
NARROWED: Final = (
    FORGE_PERMISSIONS,
    LOG_PERMISSIONS,
    RULE_SUITE_PERMISSIONS,
    GIT_PERMISSIONS,
    READ_PERMISSIONS,
    METADATA_ONLY,
    ROUTER_PERMISSIONS,
    CHECK_PERMISSIONS,
)


def test_the_readme_lists_every_permission_the_app_needs() -> None:
    """Each App permission appears in the README at the level the App requests."""
    assert {"administration": "read", "actions": "read"}.items() <= APP_PERMISSIONS.items()
    text = README.read_text(encoding="utf-8")
    listed = {f"`{name}: {level}`" for name, level in APP_PERMISSIONS.items()}
    assert {entry for entry in listed if entry not in text} == set()


def test_every_narrowed_token_stays_within_the_app_permissions() -> None:
    """No token asks a permission the App lacks, and tokens and webhooks need the constant."""
    needed: dict[str, str] = {}
    for permissions in NARROWED:
        for name, level in permissions.items():
            assert LEVELS.index(level) <= LEVELS.index(APP_PERMISSIONS[name])
            held = needed.get(name, "read")
            needed[name] = max(held, level, key=LEVELS.index)
    for permission in EVENT_PERMISSIONS.values():
        needed.setdefault(permission, "read")
    assert needed == dict(APP_PERMISSIONS)


def test_every_webhook_event_has_a_permission_the_app_requests() -> None:
    """Each subscribed event maps to the permission it falls under, and the App requests it."""
    assert set(EVENT_PERMISSIONS) == APP_EVENTS
    assert EVENT_PERMISSIONS["issue_comment"] == "issues"
    assert {
        event: permission
        for event, permission in EVENT_PERMISSIONS.items()
        if permission not in APP_PERMISSIONS
    } == {}


def test_narrowed_refuses_a_permission_above_the_app() -> None:
    """Narrowing to a level or permission the App does not request fails at import time."""
    assert narrowed(contents="read") == {"contents": "read"}
    with pytest.raises(ValueError, match="administration: write"):
        narrowed(administration="write")
    with pytest.raises(ValueError, match="secrets: read"):
        narrowed(secrets="read")


def test_narrowed_refuses_an_unknown_level() -> None:
    """A level outside `LEVELS` fails even for a permission the App requests."""
    with pytest.raises(ValueError, match="contents: sudo is not a permission level"):
        narrowed(contents=cast("PermissionLevel", "sudo"))
    with pytest.raises(ValueError, match="secrets: sudo is not a permission level"):
        narrowed(secrets=cast("PermissionLevel", "sudo"))


def test_the_manifest_requests_the_app_permissions_and_events() -> None:
    """The committed App manifest asks exactly the constant's permissions and the used events."""
    manifest = app_manifest()
    assert manifest["default_permissions"] == dict(APP_PERMISSIONS)
    assert manifest["default_events"] == sorted(APP_EVENTS)
    assert manifest["public"] is False


def test_an_installation_with_every_permission_misses_none() -> None:
    """An installation granting each permission, some above the need, has nothing missing."""
    granted = {**APP_PERMISSIONS, "checks": "write", "issues": "read"}
    assert missing_permissions(granted) == ()


def test_a_permission_the_installation_lacks_is_named_with_where_to_grant_it() -> None:
    """A permission absent from the installation is reported with the steps to grant it."""
    granted = {name: level for name, level in APP_PERMISSIONS.items() if name != "actions"}
    assert missing_permissions(granted) == (MissingPermission("actions", "read", None),)
    message = missing_permissions(granted)[0].message
    assert "`actions: read` (not granted)" in message
    assert message.endswith(GRANT_STEPS)
    assert "Permissions & events" in message


def test_a_permission_held_too_low_is_reported() -> None:
    """A permission granted below the level Omnissiah needs is reported with what is held."""
    granted = {**APP_PERMISSIONS, "contents": "read"}
    (gap,) = missing_permissions(granted)
    assert gap == MissingPermission("contents", "write", "read")
    assert "`contents: write` (granted only `read`)" in gap.message
