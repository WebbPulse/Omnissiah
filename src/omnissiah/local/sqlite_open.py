"""Opening the local-mode SQLite databases, safely against another process's first open.

SQLite answers `PRAGMA journal_mode=WAL` with `SQLITE_BUSY` at once, without waiting out
the busy timeout, while another connection holds a write lock on a database still in
rollback mode. `omnissiah up` and a CLI command opening a fresh data directory together
hit that, so `open_database` retries the switch until the busy timeout runs out.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

BUSY_TIMEOUT = timedelta(seconds=30)
WAL_RETRY_INTERVAL = timedelta(milliseconds=10)


def _try_wal(connection: sqlite3.Connection) -> bool:
    """Try once to put a database in WAL journal mode.

    Args:
        connection: The open connection.

    Returns:
        True if the database is now in WAL mode, False if another connection held it busy.

    Raises:
        sqlite3.OperationalError: If the switch failed for any reason but a busy database.
    """
    try:
        connection.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
            raise
        return False
    return True


def open_database(path: Path, busy_timeout: timedelta = BUSY_TIMEOUT) -> sqlite3.Connection:
    """Open a SQLite database in WAL mode, waiting out another connection's first open.

    Args:
        path: The database file. It is created if it does not exist.
        busy_timeout: How long to wait for another connection's lock, on open and on every
            later statement.

    Returns:
        The connection, in autocommit mode with `synchronous=FULL`, usable from any thread.

    Raises:
        sqlite3.OperationalError: If the database stays busy for `busy_timeout`, or cannot
            be opened.
    """
    connection = sqlite3.connect(
        path,
        timeout=busy_timeout.total_seconds(),
        isolation_level=None,
        check_same_thread=False,
    )
    deadline = time.monotonic() + busy_timeout.total_seconds()
    while not _try_wal(connection):
        if time.monotonic() >= deadline:
            connection.close()
            msg = f"{path} stayed locked for {busy_timeout.total_seconds():g}s while opening"
            raise sqlite3.OperationalError(msg)
        time.sleep(WAL_RETRY_INTERVAL.total_seconds())
    connection.execute("PRAGMA synchronous=FULL")
    return connection


def open_reader(
    path: Path, schema: str, busy_timeout: timedelta = BUSY_TIMEOUT
) -> sqlite3.Connection:
    """Open a SQLite database read-only, so reading it never writes, creates or migrates it.

    The connection uses `mode=ro` and skips the schema, the WAL switch and every other
    write `open_database` makes. A database that does not exist yet is not created: the
    reader gets an empty in-memory stand-in holding `schema` instead, so every read finds
    nothing.

    Args:
        path: The database file.
        schema: The store's schema, applied only to the in-memory stand-in.
        busy_timeout: How long a read waits for another connection's lock.

    Returns:
        A connection that refuses every write, in autocommit mode, usable from any thread.
    """
    if not path.exists():
        connection = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        connection.executescript(schema)
        connection.execute("PRAGMA query_only=ON")
        return connection
    return sqlite3.connect(
        f"{path.absolute().as_uri()}?mode=ro",
        uri=True,
        timeout=busy_timeout.total_seconds(),
        isolation_level=None,
        check_same_thread=False,
    )
