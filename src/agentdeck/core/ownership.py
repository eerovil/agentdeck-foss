"""Only one runner owns the agents: the one that holds the lock.

It takes the lock before it joins, starts, wakes or sweeps anything, and keeps it for its whole
life; the kernel lets it go when the program ends, however it ends.
"""

from __future__ import annotations

import fcntl
import logging
import os
import sqlite3
import time
from pathlib import Path

from ..saving import Saver
from . import records

log = logging.getLogger(__name__)


class AgentsLock:
    """Held from ``take`` until ``release`` or the end of the program. The programs it starts
    do not inherit it."""

    def __init__(self, database: Path) -> None:
        self.path = database.with_name(database.name + ".agents.lock")
        self._file: int | None = None

    def take(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log.warning("another program owns the agents; waiting for it to end")
                started = time.monotonic()
                fcntl.flock(handle, fcntl.LOCK_EX)
                log.info("got the agents after %.1f s", time.monotonic() - started)
        except BaseException:
            os.close(handle)
            raise
        self._file = handle

    def release(self) -> None:
        if self._file is not None:
            os.close(self._file)
            self._file = None


# The last version that moves a deck off the old core, in the public copy (#6849).
MOVER = "commit 2eb8d1bf5d4e of agentdeck-foss (30 December 2026)"


class NotMoved(SystemExit):
    """The deck was never moved off the old core, which this version does not have. Ends the
    program that meets it, with these words."""

    def __init__(self) -> None:
        super().__init__(
            "This deck still has its chats in the old core, and this version cannot move them. "
            f"Nothing was changed. Install {MOVER} and run `uv run agentdeck-init` there, with the "
            "same --login and --repo as before: it moves the chats. After that, install this "
            "version again."
        )


def moved(database: Path) -> bool:
    """Whether the deck is on the core. Read without making anything; a failure raises, and
    then nobody may start."""
    if not database.exists():
        return False
    conn = sqlite3.connect(f"{database.absolute().as_uri()}?mode=ro", uri=True, timeout=30.0)
    try:
        if _has(conn, "core_mode"):
            row = conn.execute("SELECT mode FROM core_mode").fetchone()
            if row is not None and row[0] == "new":
                return True
        if _has(conn, "chat_legs") and conn.execute("SELECT 1 FROM chat_legs").fetchone():
            raise NotMoved
    finally:
        conn.close()
    return False


def _has(conn: sqlite3.Connection, table: str) -> bool:
    found = conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone()
    return found is not None


def ready(database: Path) -> None:
    """Every program's first step. A deck without chats gets the choice written that an earlier
    version, and a later return to one, asks for; one that was not moved raises ``NotMoved``."""
    if moved(database):
        return
    database.parent.mkdir(parents=True, exist_ok=True)
    saver = Saver(database, records.FORMS)
    try:
        saver.save(records.CHOOSE)
    finally:
        saver.close()
