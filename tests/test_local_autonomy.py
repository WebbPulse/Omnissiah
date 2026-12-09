"""Tests for the file-backed runtime autonomy overrides."""

from pathlib import Path

import pytest

from omnissiah.core import AutonomyOverrides
from omnissiah.core.manifest import Autonomy
from omnissiah.local.autonomy import FileAutonomyOverrides, overrides_path
from tests.fakes import InMemoryAutonomyOverrides

pytestmark = [pytest.mark.anyio, pytest.mark.component]


def _stores(tmp_path: Path) -> tuple[AutonomyOverrides, ...]:
    """Build every overrides store, typed as the core Protocol.

    Args:
        tmp_path: A scratch directory for the file store.

    Returns:
        The file store and the in-memory fake.
    """
    return (FileAutonomyOverrides(overrides_path(tmp_path / "data")), InMemoryAutonomyOverrides())


async def test_set_read_and_clear_overrides(tmp_path: Path) -> None:
    """Each store sets, replaces and clears a scope's override."""
    for store in _stores(tmp_path):
        assert await store.levels() == {}
        await store.set_level("core", Autonomy.SHADOW)
        await store.set_level("web", Autonomy.ACT)
        await store.set_level("core", Autonomy.PROPOSE)
        assert await store.levels() == {"core": Autonomy.PROPOSE, "web": Autonomy.ACT}
        await store.set_level("web", None)
        await store.set_level("missing", None)
        assert await store.levels() == {"core": Autonomy.PROPOSE}


async def test_another_process_write_is_seen_on_the_next_read(tmp_path: Path) -> None:
    """The file is read afresh each time, so a separate writer takes effect at once."""
    path = overrides_path(tmp_path)
    reader = FileAutonomyOverrides(path)
    await FileAutonomyOverrides(path).set_level("core", Autonomy.SHADOW)
    assert await reader.levels() == {"core": Autonomy.SHADOW}
    path.write_text('{"core": "act"}', encoding="utf-8")
    assert await reader.levels() == {"core": Autonomy.ACT}


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ("{", "not valid JSON"),
        ('["core"]', "expected an object"),
        ('{"core": "yolo"}', "unknown autonomy level 'yolo'"),
    ],
)
async def test_invalid_file_is_refused(tmp_path: Path, content: str, problem: str) -> None:
    """A file that is not an object of scope ids to known levels raises, naming the problem."""
    path = overrides_path(tmp_path)
    path.write_text(content, encoding="utf-8")
    store = FileAutonomyOverrides(path)
    with pytest.raises(ValueError, match=problem):
        await store.levels()
    with pytest.raises(ValueError, match=problem):
        await store.set_level("core", Autonomy.ACT)
