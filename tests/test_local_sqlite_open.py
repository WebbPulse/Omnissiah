"""Tests for opening the local-mode SQLite databases."""

import sqlite3
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from omnissiah.local.sqlite_open import open_database


def _locked(path: Path) -> sqlite3.Connection:
    """Open a fresh database and hold its write lock, as a concurrent first open does.

    Args:
        path: The database file.

    Returns:
        The connection holding the lock.
    """
    other = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    return other


def test_open_waits_out_a_concurrent_first_open(tmp_path: Path) -> None:
    """The WAL switch waits for another connection's write lock instead of failing at once."""
    path = tmp_path / "db.sqlite3"
    other = _locked(path)
    release = threading.Timer(0.2, lambda: other.execute("COMMIT"))
    release.start()
    try:
        connection = open_database(path)
    finally:
        release.join()
        other.close()
    assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    connection.close()


def test_open_names_a_database_that_stays_locked(tmp_path: Path) -> None:
    """Once the busy timeout runs out, the error names the locked database."""
    path = tmp_path / "db.sqlite3"
    other = _locked(path)
    try:
        with pytest.raises(sqlite3.OperationalError, match="stayed locked"):
            open_database(path, busy_timeout=timedelta(milliseconds=100))
    finally:
        other.close()
