"""The one place that saves records and announces what changed (#6691).

It knows nothing about what the records are. A caller hands over a ``Step``: plain data, so
no caller code runs while the database is locked, and so #6685 can later hand the same step
to a program of its own. All of a step is saved or none of it.

What moved is written by triggers in the same step (``announced``), one row per kind and key.
``Saver.moved_since`` reads it, and ``rings`` tells when to look. The bell has no content and
may be lost, so a listener always reads the saved state, and looks every ``LOOK_EVERY_S`` too.
A listener that saves how far it has read does that in the same step as its own work.

An existing database gets its form from ``FormChange``: named, applied once and never edited
afterwards, and only adding, because an older program may still be running beside a newer one.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from watchfiles._rust_notify import RustNotify

from .sqlite_open import OPEN_LOCK_WAIT_S, sync_by_journal_mode, use_wal

log = logging.getLogger(__name__)

LOOK_EVERY_S = 300.0
# For ``Statement.rows``, when clearing out rows, however many there are.
ANY_NUMBER = None
AT_LEAST_ONE = -1

type Value = str | int | float | bytes | None
type Read = Callable[..., list[tuple]]


class SaveError(Exception):
    """A step did not simply succeed. Which kind says what is in the database now."""


class NotSaved(SaveError):
    """Nothing of the step was saved."""


class NotMatched(NotSaved):
    """A statement changed another number of rows than expected, so nothing was saved.

    For a change of state this means that someone else moved the row first. ``index`` counts
    from 0."""

    def __init__(self, index: int, expected: int, found: int) -> None:
        super().__init__(index, expected, found)
        self.index, self.expected, self.found = index, expected, found

    def __str__(self) -> str:
        expected = "at least one" if self.expected == AT_LEAST_ONE else self.expected
        return f"statement {self.index} changed {self.found} rows, expected {expected}"


class NotRead(Exception):
    """The records could not be read. That says nothing about what is in them."""


class AlreadySaved(SaveError):
    """A step with this id was saved earlier; this one changed nothing."""


class NotKnown(SaveError):
    """The save itself failed at its last moment. Read the rows back; never just repeat it."""


@dataclass(frozen=True)
class Statement:
    """One change, and how many rows it must change (rows changed by triggers not counted)."""

    sql: str
    values: tuple[Value, ...]
    rows: int | None

    def __post_init__(self) -> None:
        # A COMMIT or PRAGMA in here would break "all or none", and SQLite counts rows for these.
        if self.sql.split(None, 1)[0].upper() not in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            raise ValueError(f"a step holds only changes to rows, not: {self.sql[:60]}")


@dataclass(frozen=True)
class Step:
    """Changes that are saved together. ``durable`` returns only when they are on disk; without
    it a power cut may lose them, a crash of the program does not. ``id`` lets a caller whose
    answer was lost ask ``Saver.was_saved``, and belongs to one step for good."""

    statements: tuple[Statement, ...]
    durable: bool = False
    id: str | None = None


@dataclass(frozen=True)
class FormChange:
    name: str
    statements: tuple[str, ...]


class Moved(NamedTuple):
    kind: str
    key: str
    number: int


_OWN_FORM = FormChange(
    "saving-1",
    (
        "CREATE TABLE saving_changes (name TEXT PRIMARY KEY)",
        "CREATE TABLE saving_steps (id TEXT PRIMARY KEY)",
        "CREATE TABLE moved_count (one INTEGER PRIMARY KEY CHECK (one = 0), number INTEGER)",
        "INSERT INTO moved_count VALUES (0, 0)",
        "CREATE TABLE moved (kind TEXT NOT NULL, key TEXT NOT NULL, number INTEGER NOT NULL,"
        " PRIMARY KEY (kind, key))",
        "CREATE INDEX moved_by_number ON moved (number)",
    ),
)


def announced(table: str, kind: str, key: str, fields: Sequence[str]) -> tuple[str, ...]:
    """The statements, for a ``FormChange``, that make changes to ``table`` move ``kind``.

    ``key`` is the column that names what moved; a row without one is refused. ``fields`` are the
    ones worth telling about, so leave signs of life out. To change them later, use this again
    in a new ``FormChange``.
    """
    for name in (table, kind, key, *fields):
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
            raise ValueError(f"not a plain name: {name!r}")

    def differs(names: Sequence[str]) -> str:
        return " OR ".join(f"OLD.{name} IS NOT NEW.{name}" for name in names)

    statements = []
    for event, row, when in (
        ("INSERT", "NEW", "1"),
        ("DELETE", "OLD", "1"),
        ("UPDATE", "NEW", differs((key, *fields))),
        ("UPDATE", "OLD", differs((key,))),
    ):
        name = f'"moved:{table}:{kind}:{event}:{row}"'
        # An outer INSERT OR IGNORE or OR REPLACE replaces the conflict handling of the
        # statements in here. Hence DELETE and INSERT, not an upsert, and RAISE for no key.
        statements += [
            f"DROP TRIGGER IF EXISTS {name}",
            f"CREATE TRIGGER {name} AFTER {event} ON {table} WHEN {when} BEGIN"
            f" SELECT RAISE(ABORT, 'no key to announce') WHERE {row}.{key} IS NULL;"
            f" UPDATE moved_count SET number = number + 1;"
            f" DELETE FROM moved WHERE kind = '{kind}' AND key = CAST({row}.{key} AS TEXT);"
            f" INSERT INTO moved SELECT '{kind}', {row}.{key}, number FROM moved_count; END",
        ]
    return tuple(statements)


class Saver:
    """One program's way to one database. Its calls block: never use them on an event loop."""

    def __init__(
        self,
        path: Path,
        changes: Sequence[FormChange] = (),
        *,
        lock_wait_s: float = OPEN_LOCK_WAIT_S,
    ) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._writer = self._connect(lock_wait_s)
        use_wal(self._writer)
        # Without this a REPLACE removes the row it replaces with no delete trigger.
        self._writer.execute("PRAGMA recursive_triggers = ON")
        self._change_form((_OWN_FORM, *changes))
        # Connections of their own, so that reading does not wait for a save that waits for the
        # disk, nor the event loop for a thread's long read.
        # Its holder may take it again: ``moved_since`` inside ``reading`` is of the same moment.
        self._readers = [(threading.RLock(), self._connect(lock_wait_s)) for _ in range(2)]
        for _, reader in self._readers:
            reader.execute("PRAGMA query_only = ON")
        _ring(path)  # what an earlier run saved and did not live to ring for

    def _connect(self, lock_wait_s: float) -> sqlite3.Connection:
        return sqlite3.connect(
            self._path, timeout=lock_wait_s, isolation_level=None, check_same_thread=False
        )

    def close(self) -> None:
        with self._lock:
            self._writer.close()
        for lock, reader in self._readers:
            with lock:
                reader.close()

    def save(self, step: Step) -> tuple[int, ...]:
        """Save all of ``step`` and return how many rows each statement changed, or raise the
        ``SaveError`` that says what is saved. Nothing here repeats a step by itself."""
        if _on_event_loop():
            raise RuntimeError("a save can wait for the disk; use asyncio.to_thread")
        counts = []
        with self._lock:
            with self._transaction(durable=step.durable) as conn:
                before = _number(conn)
                if step.id is not None and not _changed(
                    conn, "INSERT OR IGNORE INTO saving_steps VALUES (?)", (step.id,)
                ):
                    raise AlreadySaved(step.id)
                for index, statement in enumerate(step.statements):
                    found = _changed(conn, statement.sql, statement.values)
                    if statement.rows == AT_LEAST_ONE:
                        matched = found > 0
                    else:
                        matched = statement.rows in (ANY_NUMBER, found)
                    if not matched:
                        raise NotMatched(index, statement.rows, found)
                    counts.append(found)
                moved = _number(conn) != before
        if moved:
            _ring(self._path)
        return tuple(counts)

    def was_saved(self, step_id: str) -> bool:
        return bool(self.read("SELECT 1 FROM saving_steps WHERE id = ?", (step_id,)))

    def number(self) -> int:
        """The number that the last move got."""
        return self.read("SELECT number FROM moved_count")[0][0]

    def moved_since(self, number: int, kinds: Sequence[str]) -> tuple[list[Moved], int]:
        """What moved after ``number``, and the number this read reached: the next one to ask
        from. A failed read raises; an empty list means that nothing moved."""
        marks = ", ".join("?" * len(kinds))
        # One statement, so that no save fits between the rows and the number.
        rows = self.read(
            "SELECT c.number, m.kind, m.key, m.number FROM moved_count c LEFT JOIN moved m"
            # The plus keeps SQLite on the numbers: a kind can have thousands of records.
            f" ON m.number > ? AND +m.kind IN ({marks}) ORDER BY m.number",
            (number, *kinds),
        )
        if not rows:
            raise sqlite3.DatabaseError("the counter of moved records is missing")
        return [Moved(*row[1:]) for row in rows if row[1] is not None], rows[0][0]

    @contextmanager
    def reading(self) -> Iterator[Read]:
        """Several reads of one and the same moment, or ``NotRead``."""
        lock, reader = self._readers[_on_event_loop()]
        with lock:
            try:
                reader.execute("BEGIN")
                yield lambda sql, *values: reader.execute(sql, values).fetchall()
            except (sqlite3.Error, ValueError) as exc:  # ValueError: a time that is none
                raise NotRead(str(exc)) from exc
            finally:
                if reader.in_transaction:
                    reader.execute("ROLLBACK")

    def read(self, sql: str, values: tuple[Value, ...] = ()) -> list[tuple]:
        lock, reader = self._readers[_on_event_loop()]
        with lock:
            return reader.execute(sql, values).fetchall()

    def _change_form(self, changes: Sequence[FormChange]) -> None:
        def missing() -> list[FormChange]:
            has_form = "SELECT 1 FROM sqlite_master WHERE name = 'saving_changes'"
            if not self._writer.execute(has_form).fetchone():
                return list(changes)
            applied = {row[0] for row in self._writer.execute("SELECT name FROM saving_changes")}
            return [change for change in changes if change.name not in applied]

        if not missing():
            return
        with self._transaction(durable=True) as conn:
            for change in missing():  # again: another program may have done it meanwhile
                for sql in change.statements:
                    conn.execute(sql)
                conn.execute("INSERT INTO saving_changes VALUES (?)", (change.name,))

    @contextmanager
    def _transaction(self, *, durable: bool) -> Iterator[sqlite3.Connection]:
        conn = self._writer
        try:
            if durable:
                conn.execute("PRAGMA synchronous = FULL")
            else:
                sync_by_journal_mode(conn)
            conn.execute("BEGIN IMMEDIATE")
            yield conn
        except BaseException as exc:
            _roll_back(conn)
            if isinstance(exc, SaveError) or not isinstance(exc, Exception):
                raise
            raise NotSaved(str(exc)) from exc
        try:
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            _roll_back(conn)
            raise NotKnown(str(exc)) from exc


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _roll_back(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:  # SQLite has already done it after some errors
        conn.execute("ROLLBACK")


def _changed(conn: sqlite3.Connection, sql: str, values: tuple[Value, ...]) -> int:
    return conn.execute(sql, values).rowcount


def _number(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT number FROM moved_count").fetchone()[0]


def bell_path(database: Path) -> Path:
    """Named after the file: the test copy of the database lies in the same folder."""
    return database.with_name(database.name + ".bell")


def _ring(database: Path) -> None:
    """Tell every listener to look. A failure is only logged: the step is saved already, and
    listeners look by themselves too."""
    try:
        bell = os.open(bell_path(database), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            os.pwrite(bell, b"\n", 0)
        finally:
            os.close(bell)
    except OSError:
        log.warning("could not ring the bell of %s", database, exc_info=True)


async def rings(database: Path, *, look_every_s: float = LOOK_EVERY_S) -> AsyncIterator[None]:
    """One turn at once, then one after each ring or ``look_every_s``: read in every turn.

    The first turn comes when the bell is already being listened to, and a ring during a turn
    gives another, so a change is never missed between reading and listening.
    """
    bell_path(database).touch(0o600)
    bell = RustNotify([str(bell_path(database))], False, False, 0, False, False)
    stop = threading.Event()
    try:
        while True:
            yield
            await asyncio.to_thread(bell.watch, 100, 20, int(look_every_s * 1000), stop)
    finally:
        stop.set()  # a cancelled listener's thread ends too
