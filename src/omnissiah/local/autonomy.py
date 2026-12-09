"""Runtime autonomy overrides kept in one JSON file under the local data directory.

The file maps manifest scope ids to levels, such as `{"omnissiah": "shadow"}`. It is read
afresh on every `levels` call, so an override written by any process takes effect on the
SME's next turn without a restart. Writes replace the file atomically, so a reader never
sees half of one.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING, cast

from omnissiah.core.manifest import Autonomy

if TYPE_CHECKING:
    from collections.abc import Mapping

OVERRIDES_FILE = "autonomy.json"


def overrides_path(data_dir: Path) -> Path:
    """Name the overrides file for a local data directory.

    Args:
        data_dir: The local data directory.

    Returns:
        `<data_dir>/autonomy.json`.
    """
    return data_dir / OVERRIDES_FILE


def _parse(text: str, source: Path) -> dict[str, Autonomy]:
    """Validate the overrides file's content.

    Args:
        text: The file's text.
        source: The file, for error messages.

    Returns:
        The overriding level by scope id.

    Raises:
        ValueError: If the text is not a JSON object of scope ids to known levels.
    """
    try:
        document: object = json.loads(text)
    except json.JSONDecodeError as error:
        message = f"{source}: not valid JSON: {error}"
        raise ValueError(message) from error
    entries = cast("dict[object, object]", document) if isinstance(document, dict) else None
    if entries is None:
        message = f"{source}: expected an object of scope ids to autonomy levels"
        raise ValueError(message)
    levels: dict[str, Autonomy] = {}
    for scope_id, level in entries.items():
        if not isinstance(scope_id, str) or level not in set(Autonomy):
            message = f"{source}: {scope_id!r} has unknown autonomy level {level!r}"
            raise ValueError(message)
        levels[scope_id] = Autonomy(cast("str", level))
    return levels


class FileAutonomyOverrides:
    """An `AutonomyOverrides` store backed by one JSON file."""

    def __init__(self, path: Path) -> None:
        """Create the store.

        Args:
            path: The overrides file. It need not exist yet.
        """
        self._path = path
        self._lock = threading.Lock()

    async def levels(self) -> Mapping[str, Autonomy]:
        """Read every override in force.

        Returns:
            The overriding level by scope id, empty if the file does not exist.

        Raises:
            ValueError: If the file is not a JSON object of scope ids to known levels.
        """
        return await asyncio.to_thread(self._read)

    async def set_level(self, scope_id: str, level: Autonomy | None) -> None:
        """Override one scope's level, or clear its override.

        Args:
            scope_id: The manifest scope id.
            level: The level to enforce, or None to return to the manifest's level.

        Raises:
            ValueError: If the existing file is not a JSON object of scope ids to known
                levels.
        """
        await asyncio.to_thread(self._update, scope_id, level)

    def _read(self) -> dict[str, Autonomy]:
        """Read the file.

        Returns:
            The overriding level by scope id, empty if the file does not exist.
        """
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        return _parse(text, self._path)

    def _update(self, scope_id: str, level: Autonomy | None) -> None:
        """Change one entry and replace the file atomically.

        Args:
            scope_id: The manifest scope id.
            level: The level to enforce, or None to clear.
        """
        with self._lock:
            levels = self._read()
            if level is None:
                levels.pop(scope_id, None)
            else:
                levels[scope_id] = level
            self._path.parent.mkdir(parents=True, exist_ok=True)
            content = json.dumps({key: value.value for key, value in sorted(levels.items())})
            descriptor, temporary = tempfile.mkstemp(dir=self._path.parent, suffix=".tmp")
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            Path(temporary).replace(self._path)
