"""Every opener of the shared SQLite file survives another opener at the same moment (#3145)."""

from __future__ import annotations

import sqlite3
import threading

from agentdeck.sqlite_open import (
    WaitAllowance,
    create_schema,
    note_write_error,
    use_wal,
    wait_allowance,
    write_wait,
)


def test_switching_a_new_file_to_wal_waits_out_a_writer(tmp_path):
    path = tmp_path / "a.db"
    writer = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    writer.execute("CREATE TABLE t (x)")
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO t VALUES (1)")
    threading.Timer(0.1, writer.execute, ("COMMIT",)).start()

    conn = sqlite3.connect(path)
    use_wal(conn)

    assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    # #6614: every store gets it here; 1 is NORMAL, where 2 (FULL) synced each commit.
    assert conn.execute("PRAGMA synchronous").fetchone() == (1,)


def test_creating_the_schema_survives_a_commit_between_its_read_and_its_write(tmp_path):
    path = tmp_path / "a.db"
    other = sqlite3.connect(path, timeout=0, isolation_level=None)
    other.execute("PRAGMA journal_mode=WAL")
    other.execute("CREATE TABLE t (x)")
    conn = sqlite3.connect(path, timeout=0)

    def commit_from_the_other_connection() -> int:
        try:
            other.execute("INSERT INTO t VALUES (1)")
        except sqlite3.OperationalError:
            pass  # it waits for the write lock this connection already holds
        return 0

    conn.set_progress_handler(commit_from_the_other_connection, 1)
    create_schema(conn, "CREATE TABLE IF NOT EXISTS t (x); CREATE TABLE u (y);")
    conn.set_progress_handler(None, 1)

    assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'u'").fetchone()


def test_one_allowance_caps_every_wait_and_a_lock_error_ends_waiting():
    """#5198: one shim call waits on the shared file at most once, never per write."""
    now = [0.0]
    allowance = WaitAllowance(3.0, clock=lambda: now[0])
    assert allowance.wait(2.0) == 2.0
    now[0] = 2.5
    assert allowance.wait(2.0) == 0.5
    allowance.saw(sqlite3.OperationalError("disk I/O error"))
    assert not allowance.busy
    allowance.saw(sqlite3.OperationalError("database is locked"))
    assert allowance.busy and allowance.wait(2.0) == 0.0

    paused_clock = [0.0]
    patient = WaitAllowance(1.0, clock=lambda: paused_clock[0])
    with patient.paused():
        paused_clock[0] = 60.0  # the GitHub call itself, not a wait on the file
    assert patient.wait(2.0) == 1.0

    assert write_wait(2.0) == 2.0  # outside a shim call nothing is capped
    with wait_allowance(0.5) as scoped:
        assert write_wait(2.0) <= 0.5
        note_write_error(sqlite3.OperationalError("database is busy"))
        assert scoped.busy and write_wait(2.0) == 0.0
    assert write_wait(2.0) == 2.0
