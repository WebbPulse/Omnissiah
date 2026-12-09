"""Refresh the vendored tenancy modules from a released webbpulse-python tag.

Omnissiah may not depend on WebbPulse packages, so `src/omnissiah/tenancy/` holds verbatim
copies of the shared `core.py` and `sealed.py`. This script resolves a release tag to its
commit on the public repository, downloads both files at that commit, writes them unchanged
and records the tag and commit in `VERSION`:

    uv run python -m scripts.sync_tenancy v0.123.0

Only release tags are accepted, never a branch. Review the diff, re-port any upstream test
changes into `tests/test_tenancy_*.py`, and name the tag and commit in the commit message.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

import httpx
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from collections.abc import Sequence

REPOSITORY: Final = "WebbPulse/webbpulse-python"
"""The public repository the shared modules are released from."""

SOURCE_DIR: Final = "src/webbpulse/tenancy"
"""Where the vendored modules live in that repository."""

VENDORED_FILES: Final = ("core.py", "sealed.py")
"""The files Omnissiah copies, per PLAT-250."""

VENDOR_DIR: Final = Path(__file__).resolve().parent.parent / "src" / "omnissiah" / "tenancy"
"""Where the copies live in this repository."""

API_BASE: Final = "https://api.github.com"
RAW_BASE: Final = "https://raw.githubusercontent.com"

TAG_PATTERN: Final = re.compile(r"v\d+\.\d+\.\d+")
SHA_PATTERN: Final = re.compile(r"[0-9a-f]{40}")
VERSION_PATTERN: Final = re.compile(r"webbpulse-python (v\d+\.\d+\.\d+) ([0-9a-f]{40})\n")


class SyncError(Exception):
    """The tag could not be resolved or a file could not be downloaded."""


class _GitObject(BaseModel):
    """The object a Git ref or annotated tag points at."""

    model_config = ConfigDict(extra="ignore")

    sha: str
    type: Literal["commit", "tag"]


class _GitPointer(BaseModel):
    """A Git ref or annotated tag response, reduced to what it points at."""

    model_config = ConfigDict(extra="ignore")

    object: _GitObject


@dataclass(frozen=True, slots=True)
class Release:
    """A release tag and the commit it names."""

    tag: str
    commit: str

    def marker(self) -> str:
        """Render the `VERSION` file contents.

        Returns:
            `webbpulse-python <tag> <commit>` and a newline.
        """
        return f"webbpulse-python {self.tag} {self.commit}\n"


def read_marker(text: str) -> Release:
    """Parse a `VERSION` file.

    Args:
        text: The file contents.

    Returns:
        The release the vendored files were copied from.

    Raises:
        SyncError: When the contents are not a release marker.
    """
    match = VERSION_PATTERN.fullmatch(text)
    if match is None:
        msg = "VERSION must read 'webbpulse-python vX.Y.Z <40-hex commit>'."
        raise SyncError(msg)
    return Release(tag=match.group(1), commit=match.group(2))


def _get_pointer(client: httpx.Client, path: str) -> _GitObject:
    """Fetch a ref or annotated tag and return what it points at.

    Args:
        client: The HTTP client.
        path: The API path under the repository.

    Returns:
        The object pointed at.

    Raises:
        SyncError: When the request fails.
    """
    response = client.get(f"{API_BASE}/repos/{REPOSITORY}/{path}")
    if response.status_code != HTTPStatus.OK:
        msg = f"GET {path} answered {response.status_code}."
        raise SyncError(msg)
    return _GitPointer.model_validate_json(response.content).object


def resolve_release(client: httpx.Client, tag: str) -> Release:
    """Resolve a release tag to its commit, dereferencing an annotated tag.

    Args:
        client: The HTTP client.
        tag: A release tag such as `v0.123.0`.

    Returns:
        The tag and its commit.

    Raises:
        SyncError: When the tag is not a release tag or does not resolve to a commit.
    """
    if TAG_PATTERN.fullmatch(tag) is None:
        msg = f"{tag!r} is not a release tag; vendor only from vX.Y.Z tags."
        raise SyncError(msg)
    target = _get_pointer(client, f"git/ref/tags/{tag}")
    if target.type == "tag":
        target = _get_pointer(client, f"git/tags/{target.sha}")
    if target.type != "commit" or SHA_PATTERN.fullmatch(target.sha) is None:
        msg = f"{tag} does not resolve to a commit."
        raise SyncError(msg)
    return Release(tag=tag, commit=target.sha)


def download(client: httpx.Client, release: Release, name: str) -> bytes:
    """Download one vendored file at the release commit.

    Args:
        client: The HTTP client.
        release: The release to copy from.
        name: The file name under the tenancy package.

    Returns:
        The file's bytes, unchanged.

    Raises:
        SyncError: When the download fails.
    """
    url = f"{RAW_BASE}/{REPOSITORY}/{release.commit}/{SOURCE_DIR}/{name}"
    response = client.get(url)
    if response.status_code != HTTPStatus.OK:
        msg = f"GET {name} at {release.commit} answered {response.status_code}."
        raise SyncError(msg)
    return response.content


def sync(client: httpx.Client, tag: str, target: Path) -> Release:
    """Copy every vendored file at `tag` into `target` and record the release.

    Every file is downloaded before any is written, so a failed download leaves the
    vendored copy untouched.

    Args:
        client: The HTTP client.
        tag: The release tag.
        target: The vendored package directory.

    Returns:
        The release that was copied.
    """
    release = resolve_release(client, tag)
    contents = {name: download(client, release, name) for name in VENDORED_FILES}
    for name, body in contents.items():
        (target / name).write_bytes(body)
    (target / "VERSION").write_text(release.marker(), encoding="utf-8")
    return release


def main(argv: Sequence[str] | None = None) -> int:
    """Refresh the vendored tenancy modules from the command line.

    Args:
        argv: The arguments, without the program name; defaults to `sys.argv[1:]`.

    Returns:
        0 when the files were refreshed, 1 when the sync failed.
    """
    parser = argparse.ArgumentParser(
        prog="scripts.sync_tenancy", description="Vendor the shared tenancy modules."
    )
    parser.add_argument("tag", help="a webbpulse-python release tag, such as v0.123.0")
    parsed = parser.parse_args(sys.argv[1:] if argv is None else argv)
    try:
        with httpx.Client(timeout=30.0) as client:
            release = sync(client, str(parsed.tag), VENDOR_DIR)
    except SyncError as error:
        sys.stderr.write(f"sync_tenancy: {error}\n")
        return 1
    sys.stdout.write(f"vendored {release.tag} ({release.commit})\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
