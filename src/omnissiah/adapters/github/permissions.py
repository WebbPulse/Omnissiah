"""The GitHub App's permissions and webhook events, in one place.

`APP_PERMISSIONS` is everything Omnissiah asks of an App installation, each at the highest
level any call needs. Every narrowed installation token is built with `narrowed`, which
refuses a permission the constant lacks or a level above it, and the committed App
manifest `app_manifest.json` requests exactly the constant and `APP_EVENTS`. A permission no
token is narrowed to, such as `issues: read`, is there because a webhook event in
`EVENT_PERMISSIONS` needs it.

`missing_permissions` compares what an installation grants, as GitHub's
`GET /app/installations/{id}` reports it, with what Omnissiah needs, and says how to grant
each permission that is missing or held at too low a level.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib import resources
from typing import TYPE_CHECKING, Final

from omnissiah.adapters.github._payload import as_object

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.adapters.github.auth import PermissionLevel

LEVELS: Final[tuple[PermissionLevel, ...]] = ("read", "write", "admin")
MANIFEST_RESOURCE: Final = "app_manifest.json"
_RANKS: Final[Mapping[str, int]] = {level: rank for rank, level in enumerate(LEVELS)}

APP_PERMISSIONS: Final[Mapping[str, PermissionLevel]] = {
    "actions": "read",
    "administration": "read",
    "checks": "read",
    "contents": "write",
    "issues": "read",
    "metadata": "read",
    "pull_requests": "write",
}

APP_EVENTS: Final = frozenset(
    {
        "check_run",
        "issue_comment",
        "pull_request",
        "pull_request_review",
        "pull_request_review_comment",
    }
)

EVENT_PERMISSIONS: Final[Mapping[str, str]] = {
    "check_run": "checks",
    "issue_comment": "issues",
    "pull_request": "pull_requests",
    "pull_request_review": "pull_requests",
    "pull_request_review_comment": "pull_requests",
}

GRANT_STEPS: Final = (
    "grant it in the GitHub App's settings under Permissions & events, then accept the "
    "new permissions on the installation"
)


def _rank(level: str | None) -> int:
    """Order a permission level, with anything unknown below `read`.

    Args:
        level: The level, or None when the permission is not granted.

    Returns:
        The level's index in `LEVELS`, or -1.
    """
    return -1 if level is None else _RANKS.get(level, -1)


def narrowed(**levels: PermissionLevel) -> Mapping[str, PermissionLevel]:
    """Build the permissions to narrow an installation token to.

    Args:
        **levels: Each permission the token needs, at the level it needs.

    Returns:
        The permissions.

    Raises:
        ValueError: If a level is not in `LEVELS`, a permission is not in `APP_PERMISSIONS`,
            or a level is above what `APP_PERMISSIONS` grants.
    """
    for name, level in levels.items():
        if level not in _RANKS:
            msg = f"{name}: {level} is not a permission level; use one of {', '.join(LEVELS)}"
            raise ValueError(msg)
        allowed = APP_PERMISSIONS.get(name)
        if _rank(level) > _rank(allowed):
            msg = f"{name}: {level} is above what APP_PERMISSIONS grants ({allowed or 'none'})"
            raise ValueError(msg)
    return dict(levels)


METADATA_ONLY: Final[Mapping[str, PermissionLevel]] = narrowed(metadata="read")


@dataclass(frozen=True, slots=True)
class MissingPermission:
    """A permission an installation lacks, or holds at too low a level.

    Attributes:
        name: The permission.
        required: The level Omnissiah needs.
        granted: The level the installation grants, or None if it grants none.
    """

    name: str
    required: PermissionLevel
    granted: str | None

    @property
    def message(self) -> str:
        """Say what is missing and how to grant it."""
        held = "not granted" if self.granted is None else f"granted only `{self.granted}`"
        return (
            f"the GitHub App installation lacks `{self.name}: {self.required}` ({held}); "
            f"{GRANT_STEPS}"
        )


def missing_permissions(
    granted: Mapping[str, str],
    required: Mapping[str, PermissionLevel] = APP_PERMISSIONS,
) -> tuple[MissingPermission, ...]:
    """List each required permission an installation lacks or holds below the needed level.

    Args:
        granted: The installation's permissions, name to level.
        required: The permissions Omnissiah needs.

    Returns:
        One entry per permission missing or too low, sorted by name.
    """
    return tuple(
        MissingPermission(name, level, granted.get(name))
        for name, level in sorted(required.items())
        if _rank(granted.get(name)) < _rank(level)
    )


def app_manifest() -> Mapping[str, object]:
    """Read the committed GitHub App manifest.

    Returns:
        The manifest, as GitHub's App manifest flow takes it.
    """
    text = resources.files(__package__).joinpath(MANIFEST_RESOURCE).read_text(encoding="utf-8")
    return as_object(json.loads(text), "GitHub App manifest")
