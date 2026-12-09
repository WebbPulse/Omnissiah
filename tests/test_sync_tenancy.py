"""The vendored tenancy re-sync script and the VERSION marker it maintains."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx
import pytest
from scripts import sync_tenancy
from scripts.sync_tenancy import Release, SyncError, read_marker, resolve_release, sync

if TYPE_CHECKING:
    from pathlib import Path

TAG_OBJECT = "a" * 40
COMMIT = "b" * 40
FILES = {"core.py": b"core body\n", "sealed.py": b"sealed body\n"}


class FakeGitHub:
    """Answers the tag lookups and raw downloads the script makes."""

    def __init__(self, *, annotated: bool = True, missing: str | None = None) -> None:
        """Serve one release tag.

        Args:
            annotated: Whether the tag ref points at an annotated tag object.
            missing: A raw file name to answer 404 for.
        """
        self.annotated = annotated
        self.missing = missing
        self.paths: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Route one request.

        Args:
            request: The request.

        Returns:
            The canned response.
        """
        path = request.url.path
        self.paths.append(path)
        repo = f"/repos/{sync_tenancy.REPOSITORY}"
        if path == f"{repo}/git/ref/tags/v0.123.0":
            target = (
                {"sha": TAG_OBJECT, "type": "tag"}
                if self.annotated
                else {"sha": COMMIT, "type": "commit"}
            )
            return httpx.Response(200, content=json.dumps({"ref": "x", "object": target}))
        if path == f"{repo}/git/tags/{TAG_OBJECT}":
            return httpx.Response(200, json={"object": {"sha": COMMIT, "type": "commit"}})
        prefix = f"/{sync_tenancy.REPOSITORY}/{COMMIT}/{sync_tenancy.SOURCE_DIR}/"
        name = path.removeprefix(prefix)
        if path.startswith(prefix) and name in FILES and name != self.missing:
            return httpx.Response(200, content=FILES[name])
        return httpx.Response(404)


def client_for(server: FakeGitHub) -> httpx.Client:
    """An HTTP client answered by the fake."""
    return httpx.Client(transport=httpx.MockTransport(server.handle))


def test_the_committed_marker_names_a_release_tag_and_commit() -> None:
    """VERSION records the tag and the full commit the copies came from."""
    text = (sync_tenancy.VENDOR_DIR / "VERSION").read_text(encoding="utf-8")
    release = read_marker(text)
    assert release.tag.startswith("v")
    assert len(release.commit) == 40
    assert release.marker() == text


def test_every_vendored_file_is_committed() -> None:
    """The copies the script maintains are the ones in the package."""
    for name in sync_tenancy.VENDORED_FILES:
        assert (sync_tenancy.VENDOR_DIR / name).is_file()


@pytest.mark.parametrize("text", ["", "webbpulse-python main abc\n", f"v0.1.0 {COMMIT}\n"])
def test_a_malformed_marker_is_refused(text: str) -> None:
    """Anything other than a release tag and a 40-hex commit is refused."""
    with pytest.raises(SyncError, match="VERSION"):
        read_marker(text)


@pytest.mark.parametrize("annotated", [True, False])
def test_a_tag_resolves_to_its_commit(*, annotated: bool) -> None:
    """Annotated and lightweight tags both resolve to the commit."""
    with client_for(FakeGitHub(annotated=annotated)) as client:
        assert resolve_release(client, "v0.123.0") == Release(tag="v0.123.0", commit=COMMIT)


@pytest.mark.parametrize("ref", ["main", "staging", "v1.2", "0.123.0"])
def test_only_release_tags_are_accepted(ref: str) -> None:
    """A branch or a malformed tag is refused before any request."""
    server = FakeGitHub()
    with client_for(server) as client, pytest.raises(SyncError, match="release tag"):
        resolve_release(client, ref)
    assert server.paths == []


def test_an_unknown_tag_is_refused() -> None:
    """A tag the repository does not have fails the sync."""
    with client_for(FakeGitHub()) as client, pytest.raises(SyncError, match="404"):
        resolve_release(client, "v9.9.9")


def test_sync_writes_the_files_verbatim_and_the_marker(tmp_path: Path) -> None:
    """Each file is written byte for byte and VERSION names the release."""
    with client_for(FakeGitHub()) as client:
        release = sync(client, "v0.123.0", tmp_path)
    for name, body in FILES.items():
        assert (tmp_path / name).read_bytes() == body
    assert read_marker((tmp_path / "VERSION").read_text(encoding="utf-8")) == release


def test_a_failed_download_leaves_the_copy_untouched(tmp_path: Path) -> None:
    """Nothing is written unless every file downloaded."""
    (tmp_path / "core.py").write_bytes(b"old\n")
    with client_for(FakeGitHub(missing="sealed.py")) as client, pytest.raises(SyncError):
        sync(client, "v0.123.0", tmp_path)
    assert (tmp_path / "core.py").read_bytes() == b"old\n"
    assert not (tmp_path / "VERSION").exists()


def test_main_reports_a_refused_tag(capsys: pytest.CaptureFixture[str]) -> None:
    """The command line exits 1 with the reason for a non-release ref."""
    assert sync_tenancy.main(["main"]) == 1
    assert "release tag" in capsys.readouterr().err
