"""The disposable file: how far each fact has come in each conversation file.

It only saves reading. Whatever goes wrong with it, reading goes on without, so nothing here
raises. It never says that a fact has been told to anyone: every start gives all facts again.

A row belongs to one version of one fact, so an older and a newer deck beside each other do
not disturb one another. Each row is right by itself, so it does not matter who saves last.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable, Collection, Iterable, Mapping
from pathlib import Path

from ..sqlite_open import use_wal
from .facts import Program
from .on import Row, Seen

log = logging.getLogger(__name__)

_FORM = 1
_TABLE = (
    "CREATE TABLE IF NOT EXISTS rows (path TEXT, fact TEXT, version INTEGER, size INTEGER,"
    " written_ns INTEGER, place INTEGER, line INTEGER, mark TEXT, skipped INTEGER, note TEXT,"
    " PRIMARY KEY (path, fact, version))"
)
_DAMAGED = (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
_LOCK_WAIT_S = 5.0


class Keep:
    def __init__(self, path: Path, program: Program) -> None:
        self._path, self._lock = path, threading.Lock()
        self._versions = {fact.name: fact.version for fact in program.facts}

    def load(self) -> dict[str, dict[str, Row]]:
        """The rows of this deck's versions, by file and fact."""
        found: dict[str, dict[str, Row]] = {}

        def read(conn: sqlite3.Connection) -> None:
            found.clear()
            for path, fact, version, size, written, *rest, note in conn.execute(
                "SELECT path, fact, version, size, written_ns, place, line, mark, skipped, note"
                " FROM rows"
            ):
                if self._versions.get(fact) == version:
                    row = Row(version, Seen(size, written), *rest, json.loads(note))
                    found.setdefault(path, {})[fact] = row

        return found if self._with(read) else {}

    def is_begun(self) -> bool:
        """Whether every fact of this deck's versions has been read in some file."""
        found: set[tuple[str, int]] = set()

        def read(conn: sqlite3.Connection) -> None:
            found.update(conn.execute("SELECT DISTINCT fact, version FROM rows"))

        return self._with(read) and self._versions.items() <= found

    def save(self, rows: Mapping[str, Mapping[str, Row]], *, drop: Iterable[str] = ()) -> bool:
        """Save the rows of these files and drop all rows of others. False if it failed."""

        def write(conn: sqlite3.Connection) -> None:
            conn.executemany("DELETE FROM rows WHERE path = ?", [(path,) for path in drop])
            conn.executemany(
                "INSERT OR REPLACE INTO rows VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    (path, fact, row.version, *row.seen, row.place, row.line, row.mark)
                    + (row.skipped, json.dumps(row.note))
                    for path, facts in rows.items()
                    for fact, row in facts.items()
                ),
            )

        return self._with(write)

    def tidy(self, only_opening: Collection[str]) -> None:
        """Drop what is no longer worth its room: all but the opening of these files, and
        versions older than the one before this deck's, which nobody runs any more."""

        def write(conn: sqlite3.Connection) -> None:
            conn.executemany(
                "DELETE FROM rows WHERE path = ? AND fact != 'opening'",
                [(path,) for path in only_opening],
            )
            conn.executemany(
                "DELETE FROM rows WHERE fact = ? AND version < ?",
                [(fact, version - 1) for fact, version in self._versions.items()],
            )

        self._with(write)

    def _with(self, work: Callable[[sqlite3.Connection], None]) -> bool:
        """``work`` in one step. A damaged file is thrown away and begun again."""
        with self._lock:
            for again in (True, False):
                try:
                    self._step(work)
                    return True
                except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
                    code = getattr(exc, "sqlite_errorcode", None)
                    damaged = code in _DAMAGED or isinstance(exc, (ValueError, TypeError))
                    log.warning("disposable file %s: %s", self._path, exc)
                    if not (again and damaged):
                        return False
                    self._throw_away()
        return False

    def _step(self, work: Callable[[sqlite3.Connection], None]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.touch(0o600)  # it holds words from conversations
        conn = sqlite3.connect(self._path, timeout=_LOCK_WAIT_S, isolation_level=None)
        try:
            use_wal(conn)
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("PRAGMA user_version").fetchone()[0] != _FORM:
                conn.execute("DROP TABLE IF EXISTS rows")
                conn.execute(_TABLE)
                conn.execute(f"PRAGMA user_version = {_FORM}")
            work(conn)
            conn.execute("COMMIT")
        finally:
            conn.close()  # rolls back what was not committed

    def _throw_away(self) -> None:
        for ending in ("", "-wal", "-shm"):
            try:
                self._path.with_name(self._path.name + ending).unlink(missing_ok=True)
            except OSError:
                log.warning("could not delete %s%s", self._path, ending, exc_info=True)
