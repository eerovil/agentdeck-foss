"""The Work keeper's table (#4865, #5092): which epics' chats are woken every quiet hour.

A row per Work. ``running`` means the hourly wake is on, ``stopped`` off; ``started_at``
names the on period, so a wake from an earlier period is never taken for this one. The
``cap``, ``start_token`` and ``cleanup_pending`` columns are left from the keeper chat mode
(#4865) and only kept so no migration is needed.

Mixed into ``db.Db``: every method runs under the store's one lock and connection.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, NamedTuple

SCHEMA = """
-- A Work kept by a keeper chat (#4865). ``chat_id`` is the Work chat's durable identity;
-- ``start_token`` is its keeper leg's session token, also the successor reservation's.
CREATE TABLE IF NOT EXISTS work_keepers (
    work_id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL,
    start_token TEXT NOT NULL,
    state TEXT NOT NULL,
    cap INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    stopped_at TEXT,
    cleanup_pending INTEGER NOT NULL DEFAULT 0
);
-- Steps were rows here before they became the parent's own GitHub sub-issues (#4865).
DROP TABLE IF EXISTS work_keeper_steps;
"""

# Keeper states. ``starting`` is left from the keeper chat mode; the cut-over makes it
# ``running`` (#5092).
STARTING, RUNNING, STOPPED = "starting", "running", "stopped"
DEFAULT_CAP = 5
#: Every hourly wake's scheduled-message id starts with this, then the Work id and ``:``.
WAKE_PREFIX = "keeper-wake:"
#: Messages of the keeper chat mode the cut-over cancels unsent (#5092).
OLD_PREFIXES = ("keeper:", "keeper-stopped:")


class KeeperRow(NamedTuple):
    work_id: str
    chat_id: str
    start_token: str
    state: str
    cap: int
    started_at: datetime
    stopped_at: datetime | None
    cleanup_pending: bool


def _when(value: object) -> datetime | None:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _now() -> str:
    return datetime.now(UTC).isoformat()


_KEEPER_COLUMNS = (
    "work_id, chat_id, start_token, state, cap, started_at, stopped_at, cleanup_pending"
)


def _keeper(row: tuple) -> KeeperRow:
    work_id, chat_id, token, state, cap, started, stopped, cleanup = row
    return KeeperRow(
        str(work_id),
        str(chat_id),
        str(token),
        str(state),
        int(cap),
        _when(started) or datetime.min.replace(tzinfo=UTC),
        _when(stopped),
        bool(cleanup),
    )


class WorkKeeperStore:
    """The keeper's reads and writes; ``db.Db`` supplies the lock and connection."""

    _lock: Any
    _conn: sqlite3.Connection

    def _log_failure(self, what: str, exc: sqlite3.Error) -> None:  # pragma: no cover
        raise NotImplementedError

    def _query_or_raise(self, sql: str, params: tuple = ()) -> list[tuple]:  # pragma: no cover
        raise NotImplementedError

    # --- keepers ----------------------------------------------------------

    @contextmanager
    def _write_txn(self) -> Iterator[None]:
        """One write transaction that takes SQLite's write lock before its first read.

        The store lock only fences this process's threads. ``BEGIN IMMEDIATE`` makes a
        read-then-write atomic against another process's connection too (#5092): its
        own write waits on this one, so a Stop, a Start or a wake never acts on a read
        another process changed in between.
        """
        # The connection's own context commits, and rolls back on an error or on a commit
        # that fails, so a failed write never stays open for a later one to commit.
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            yield

    def keeper(self, work_id: str) -> KeeperRow | None:
        rows = self._query_or_raise(
            f"SELECT {_KEEPER_COLUMNS} FROM work_keepers WHERE work_id = ?", (work_id,)
        )
        return _keeper(rows[0]) if rows else None

    def keepers(self, states: tuple[str, ...] = (STARTING, RUNNING, STOPPED)) -> list[KeeperRow]:
        marks = ",".join("?" for _ in states)
        rows = self._query_or_raise(
            f"SELECT {_KEEPER_COLUMNS} FROM work_keepers WHERE state IN ({marks})"
            " ORDER BY started_at",
            tuple(states),
        )
        return [_keeper(row) for row in rows]

    def keeper_on(self, work_id: str, chat_id: str) -> bool:
        """Turn the Work's hourly wake on: a new on period. False when it is already on.

        A failed write raises ``sqlite3.Error``: the wake is then unchanged, which the
        caller must never show as "already on".
        """
        with self._write_txn():
            row = self._conn.execute(
                "SELECT state FROM work_keepers WHERE work_id = ?", (work_id,)
            ).fetchone()
            if row is not None and str(row[0]) in (STARTING, RUNNING):
                return False
            self._conn.execute(
                "INSERT OR REPLACE INTO work_keepers"
                f" ({_KEEPER_COLUMNS}) VALUES (?, ?, '', ?, ?, ?, NULL, 0)",
                (work_id, chat_id, RUNNING, DEFAULT_CAP, _now()),
            )
            return True

    def keeper_off(self, work_id: str) -> bool:
        """Turn the Work's hourly wake off, and cancel its wakes not yet taken for delivery.

        One write transaction, which another process's claim waits on too: a wake is
        either claimed (``dispatching``) before this, and goes, or cancelled here, and the
        claim's conditional update no longer takes it. False when it was not on; a
        failed write raises ``sqlite3.Error``, the wake unchanged, never "was not on".
        """
        prefix = f"{WAKE_PREFIX}{work_id}:"
        with self._write_txn():
            done = self._conn.execute(
                "UPDATE work_keepers SET state = ?, stopped_at = ?"
                " WHERE work_id = ? AND state IN (?, ?)",
                (STOPPED, _now(), work_id, STARTING, RUNNING),
            ).rowcount
            self._conn.execute(
                "UPDATE scheduled_messages SET state = 'cancelled', updated_at = ?"
                " WHERE substr(id, 1, ?) = ? AND state IN ('scheduled', 'failed')",
                (_now(), len(prefix), prefix),
            )
        return bool(done)

    def schedule_keeper_wake(self, work_id: str, started_at: datetime, message: Any) -> bool:
        """Store one hourly wake for ``work_id``; True when this call stored it.

        In one transaction: only while the wake is on in the period ``started_at`` names,
        and only while no earlier wake of the Work is unsent (``scheduled``) or in delivery
        (``dispatching``, retried under its own id). So at most one wake per Work is ever
        waiting, and ``keeper_off`` either cancels it or finds none written.
        """
        prefix = f"{WAKE_PREFIX}{work_id}:"
        now = _now()
        try:
            with self._write_txn():
                row = self._conn.execute(
                    "SELECT state, started_at FROM work_keepers WHERE work_id = ?", (work_id,)
                ).fetchone()
                if row is None or str(row[0]) != RUNNING or _when(row[1]) != started_at:
                    return False
                waiting = self._conn.execute(
                    "SELECT 1 FROM scheduled_messages WHERE substr(id, 1, ?) = ?"
                    " AND state IN ('scheduled', 'dispatching') LIMIT 1",
                    (len(prefix), prefix),
                ).fetchone()
                if waiting is not None:
                    return False
                return bool(
                    self._conn.execute(
                        "INSERT OR IGNORE INTO scheduled_messages (id, chat_id, message,"
                        " due_at, created_at, state, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, 'scheduled', ?)",
                        (
                            message.id,
                            message.chat_id,
                            message.text,
                            message.due_at.isoformat(),
                            message.created_at.isoformat(),
                            now,
                        ),
                    ).rowcount
                )
        except sqlite3.Error as exc:
            self._log_failure("keeper wake", exc)
            return False

    def keeper_cut_over(self) -> bool:
        """Once per process (#5092): a keeper left ``starting`` by the keeper chat mode has
        its hourly wake on, and that mode's unsent messages are cancelled. True once it
        committed; False on a failed write, which the next sweep tries again."""
        now = _now()
        try:
            with self._lock, self._conn:
                self._conn.execute(
                    "UPDATE work_keepers SET state = ? WHERE state = ?", (RUNNING, STARTING)
                )
                for prefix in OLD_PREFIXES:
                    self._conn.execute(
                        "UPDATE scheduled_messages SET state = 'cancelled', updated_at = ?"
                        " WHERE substr(id, 1, ?) = ? AND state IN ('scheduled', 'failed')",
                        (now, len(prefix), prefix),
                    )
        except sqlite3.Error as exc:
            self._log_failure("keeper cut-over", exc)
            return False
        return True
