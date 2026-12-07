"""Open the shared SQLite file safely when several processes open it at once (#3145).

The web process, the runtime and every parallel test worker open the same file, and
SQLite refuses two of the steps every opener takes with an immediate "database is
locked" rather than waiting out the connection's busy timeout:

- switching a brand-new file to WAL turns a read lock into an exclusive one, and
  while another connection is mid-write SQLite answers at once rather than wait
  (each would be waiting on the other), so it is retried here;
- a deferred ``BEGIN`` that reads the schema and then writes cannot be upgraded to a
  writer once another connection has committed, so the schema is created under
  ``BEGIN IMMEDIATE``, which takes the write lock first and does wait for it.

An opener that does wait must wait long enough. The other opener's upgrade is a few
disk syncs, and on a busy disk those took 14 s where SQLite's default gives up at 5
(#4144), so opening a file gets ``OPEN_LOCK_WAIT_S``.
"""

from __future__ import annotations

import sqlite3
import time

OPEN_LOCK_WAIT_S = 30.0


def use_wal(conn: sqlite3.Connection) -> None:
    deadline = time.monotonic() + OPEN_LOCK_WAIT_S
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def sync_by_journal_mode(conn: sqlite3.Connection) -> bool:
    """Commit without a disk sync each time on a WAL file, as before on any other (#4894).

    Under WAL, ``NORMAL`` syncs at checkpoints only: a process crash loses nothing, a power
    cut may lose the last commits. In the old rollback-journal mode ``NORMAL`` could leave
    the file damaged after a power cut, so a connection to a file not yet in WAL keeps
    SQLite's ``FULL``. Returns whether the file is in WAL.
    """
    wal = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
    conn.execute(f"PRAGMA synchronous = {'NORMAL' if wal else 'FULL'}")
    return wal


def try_wal_once(conn: sqlite3.Connection, restore_wait_ms: int) -> bool:
    """One try at switching a shared file to WAL, without waiting on another process (#4894).

    The switch needs the file to itself for a moment. ``use_wal`` waits up to 30 s for that,
    which is fine for a process opening its store and not on the event loop, so this makes a
    single try with no busy wait and says whether the file is now in WAL. The caller tries
    again later. ``restore_wait_ms`` is the connection's busy timeout to put back.
    """
    conn.execute("PRAGMA busy_timeout = 0")
    try:
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        return str(mode).lower() == "wal"
    finally:
        conn.execute(f"PRAGMA busy_timeout = {restore_wait_ms}")


def create_schema(conn: sqlite3.Connection, schema: str) -> None:
    # One transaction rather than a disk sync per statement (#3052, #3066).
    conn.executescript(f"BEGIN IMMEDIATE;\n{schema}\nCOMMIT;")
