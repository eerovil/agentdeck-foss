"""Only one core owns the agents: the one that holds the lock.

Both cores take the same lock before they join, start, wake or sweep anything, and keep it for
their whole life; the kernel lets it go when the program ends, however it ends. Which of them
may run is saved in the database, changed only by a command that holds the lock, and read again
once the lock is held.
"""

from __future__ import annotations

import fcntl
import logging
import os
import sqlite3
import time
from pathlib import Path

from ..config import AppConfig
from .records import NEW, OLD

log = logging.getLogger(__name__)


class Taken(Exception):
    """Another program owns the agents."""


class AgentsLock:
    """Held from ``take`` until ``release`` or the end of the program. The programs it starts
    do not inherit it."""

    def __init__(self, database: Path) -> None:
        self.path = database.with_name(database.name + ".agents.lock")
        self._file: int | None = None

    def take(self, *, wait: bool) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not wait:
                    raise Taken(f"another program holds {self.path}") from None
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


def saved_mode(database: Path) -> str:
    """The saved choice, read without making anything: no database or no table is the old core.
    Any other failure raises, and then nobody may start."""
    if not database.exists():
        return OLD
    conn = sqlite3.connect(f"{database.absolute().as_uri()}?mode=ro", uri=True, timeout=30.0)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'core_mode'").fetchone():
            return OLD
        row = conn.execute("SELECT mode FROM core_mode").fetchone()
    finally:
        conn.close()
    if row is None or row[0] == OLD:
        return OLD
    if row[0] == NEW:
        return NEW
    raise ValueError(f"unknown choice of core: {row[0]!r}")


def own_agents(database: Path, wanted: str) -> AgentsLock | None:
    """The lock, when ``wanted`` is the core that may run; None when it is the other one."""
    lock = AgentsLock(database)
    # Asked first without the lock, so that the core that may not run waits for nobody.
    while saved_mode(database) == wanted:
        lock.take(wait=True)
        try:
            if saved_mode(database) == wanted:
                return lock
        except BaseException:
            lock.release()
            raise
        lock.release()
    return None


def without_agents(config: AppConfig) -> AppConfig:
    """Today's core for as long as the new one owns the agents: it keeps its other work (jobs,
    slots, claims) and knows no account, so it can start, join, wake or sweep nobody."""
    config = config.model_copy(deep=True)
    config.accounts = []
    config.claude_workers.enabled = False
    config.containers.enabled = False
    # The chats that asked to be woken after a restart are the runner's to wake.
    path = config.restart_nudge.path
    config.restart_nudge.file = str(path.with_name(f"{path.name}.none"))
    return config
