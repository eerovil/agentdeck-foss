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
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

OPEN_LOCK_WAIT_S = 30.0


def use_wal(conn: sqlite3.Connection) -> None:
    """Switch the file to WAL and stop syncing the disk on every commit.

    Set here so that a new store cannot miss it: ``WorkStore`` did, and its small saves held
    the services process for 5 to 8 s each while the disk was busy (#6614). A write that must
    survive a power cut asks for a sync of its own, as ``WorkStore._tx(durable=True)`` does.
    """
    deadline = time.monotonic() + OPEN_LOCK_WAIT_S
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)  # SQLite's own busy wait does not cover this switch
    sync_by_journal_mode(conn)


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


def is_lock_error(exc: BaseException) -> bool:
    """Whether ``exc`` is SQLite giving up on another connection's lock."""
    text = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in text or "busy" in text)


class WaitAllowance:
    """One short process's whole time to wait on a shared file's write lock (#5198).

    A `gh` shim call writes the GitHub cache file several times, and each write
    waited up to 2 or 30 s for the lock. While another process held it for 13 minutes,
    one read took over a minute before it asked GitHub, longer than any caller waits.
    Every one of those writes already gives up and carries on without the cache, so
    the process spends one small allowance across all of them, and once one write met
    the lock (``busy``) the rest do not wait at all.
    """

    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._deadline = clock() + seconds
        self._guard = threading.Lock()
        self.busy = False

    def wait(self, wanted: float) -> float:
        """How long the next write may wait, at most ``wanted``."""
        with self._guard:
            if self.busy:
                return 0.0
            return max(0.0, min(wanted, self._deadline - self._clock()))

    @contextmanager
    def paused(self) -> Iterator[None]:
        """Time spent in here is not waiting on the file: move the deadline past it.

        The allowance is for lock waits, not for the GitHub call the process exists to
        make, which can take longer than the whole allowance (#5198 helper checks).
        """
        started = self._clock()
        try:
            yield
        finally:
            with self._guard:
                self._deadline += self._clock() - started

    def saw(self, exc: BaseException) -> None:
        """Note a failed write; a lock error marks the file busy for this process."""
        if is_lock_error(exc):
            with self._guard:
                self.busy = True


_allowance: WaitAllowance | None = None


def write_wait(wanted: float) -> float:
    """``wanted``, or less while a ``wait_allowance`` is in force in this process."""
    allowance = _allowance
    return wanted if allowance is None else allowance.wait(wanted)


def note_write_error(exc: BaseException) -> None:
    """Tell this process's ``wait_allowance``, if any, that a write failed with ``exc``."""
    allowance = _allowance
    if allowance is not None:
        allowance.saw(exc)


@contextmanager
def paused() -> Iterator[None]:
    """Leave the time spent inside out of this process's ``wait_allowance``, if any."""
    allowance = _allowance
    if allowance is None:
        yield
        return
    with allowance.paused():
        yield


@contextmanager
def wait_allowance(seconds: float) -> Iterator[WaitAllowance]:
    """Bound every write wait in this process by one shared ``seconds`` while inside."""
    global _allowance
    previous = _allowance
    _allowance = WaitAllowance(seconds)
    try:
        yield _allowance
    finally:
        _allowance = previous
