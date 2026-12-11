"""Tests for the local rule reader: files, HTTPS URLs and tracker documents."""

from pathlib import Path

import httpx
import pytest

from omnissiah.core.models import Actor, ActorKind, Document
from omnissiah.core.rules import (
    RuleSource,
    RuleSourceError,
    RuleSourceKind,
    RuleSourceTooLargeError,
)
from omnissiah.local.rule_sources import LocalRuleReader
from tests.fakes import InMemoryTracker

pytestmark = [pytest.mark.anyio, pytest.mark.component]


def _handle(request: httpx.Request) -> httpx.Response:
    """Serve the test rule URLs."""
    if request.url.path == "/rules.txt":
        return httpx.Response(200, text="Never print secrets.")
    if request.url.path == "/big.txt":
        return httpx.Response(200, content=b"x" * 4096)
    if request.url.path == "/moved":
        return httpx.Response(302, headers={"location": "https://elsewhere.example.com/"})
    return httpx.Response(404)


def _reader() -> LocalRuleReader:
    """Build a reader over a fake tracker and a mocked HTTP client."""
    tracker = InMemoryTracker(Actor("app-1", "omnissiah", ActorKind.APP))
    tracker.documents["proj-ops"] = [Document("doc-1", "Gotchas", "The API host 403s.")]
    return LocalRuleReader(tracker, httpx.AsyncClient(transport=httpx.MockTransport(_handle)))


async def test_reads_a_file(tmp_path: Path) -> None:
    """A file source is read whole."""
    path = tmp_path / "rules.txt"
    path.write_text("Branch from staging.", encoding="utf-8")
    text = await _reader().read(RuleSource(RuleSourceKind.FILE, str(path)), 1024)
    assert text == "Branch from staging."


async def test_refuses_an_oversized_file_before_reading_it(tmp_path: Path) -> None:
    """A file over the cap is refused by its size."""
    path = tmp_path / "rules.txt"
    path.write_bytes(b"x" * 100)
    with pytest.raises(RuleSourceTooLargeError, match="cap of 10 bytes"):
        await _reader().read(RuleSource(RuleSourceKind.FILE, str(path)), 10)


async def test_a_missing_file_is_a_source_error(tmp_path: Path) -> None:
    """A missing file names the source."""
    with pytest.raises(RuleSourceError, match="could not be read"):
        await _reader().read(RuleSource(RuleSourceKind.FILE, str(tmp_path / "none")), 10)


async def test_reads_an_https_url() -> None:
    """A URL source is fetched."""
    source = RuleSource(RuleSourceKind.URL, "https://rules.example.com/rules.txt")
    assert await _reader().read(source, 1024) == "Never print secrets."


async def test_stops_fetching_a_url_over_the_cap() -> None:
    """A URL body over the cap is refused, not truncated."""
    source = RuleSource(RuleSourceKind.URL, "https://rules.example.com/big.txt")
    with pytest.raises(RuleSourceTooLargeError):
        await _reader().read(source, 1024)


@pytest.mark.parametrize(
    "url",
    [
        "https://rules.example.com/moved",
        "https://rules.example.com/missing",
        "http://rules.example.com/rules.txt",
    ],
)
async def test_refuses_redirects_errors_and_plain_http(url: str) -> None:
    """Redirects are not followed, errors fail, and only HTTPS is read."""
    with pytest.raises(RuleSourceError):
        await _reader().read(RuleSource(RuleSourceKind.URL, url), 1024)


async def test_reads_a_tracker_document() -> None:
    """A document source is read from its project's documents."""
    source = RuleSource(RuleSourceKind.DOCUMENT, "doc-1", "proj-ops")
    assert await _reader().read(source, 1024) == "The API host 403s."


async def test_a_missing_document_is_a_source_error() -> None:
    """A document id the project lacks names the source."""
    source = RuleSource(RuleSourceKind.DOCUMENT, "doc-9", "proj-ops")
    with pytest.raises(RuleSourceError, match="no such document"):
        await _reader().read(source, 1024)
