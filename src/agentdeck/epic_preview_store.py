"""What an epic's preview branch last said about each pull request, and its notices (#5259).

``epic_preview`` rebuilds ``epic/<n>-preview``; a pull request that does not merge onto it is
left out, and the deck says so on the part's issue, on the epic and in the part's Work chat.
Two tables keep those notices exactly once each, across crashes and restarts:

- ``epic_preview_parts``: per preview and pull request, whether it is in or out, and a
  ``generation`` that grows by one at each change between the two. The generation names one
  change, so a pull request that goes out, back in and out again with the same head and
  files gets a new notice each time; a retry of one change reuses its id.
- ``epic_preview_outbox``: one row per notice and recipient, written in the same transaction
  as the change it announces. A row is ``pending`` until it is tried, ``trying`` while a try
  whose result is not known yet stands (a crash or a timeout leaves it so: the sender then
  reads the recipient back before it sends again), and ``sent`` or ``skipped`` once settled.

Mixed into ``db.Db``: every method runs under the store's one lock and connection.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

SCHEMA = """
-- Whether each open pull request into an epic is in its preview branch (#5259).
CREATE TABLE IF NOT EXISTS epic_preview_parts (
    preview TEXT NOT NULL,
    pull INTEGER NOT NULL,
    state TEXT NOT NULL,
    detail TEXT NOT NULL,
    generation INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (preview, pull)
);
-- One notice to one recipient about a preview's change (#5259).
CREATE TABLE IF NOT EXISTS epic_preview_outbox (
    notice_id TEXT NOT NULL,
    recipient TEXT NOT NULL,
    text TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (notice_id, recipient)
);
"""

IN = "in"
OUT = "out"
PENDING = "pending"
TRYING = "trying"
SENT = "sent"
SKIPPED = "skipped"
#: A pull request no longer open into the epic. Its row stays, so its generation keeps
#: growing if it comes back, and a later notice never reuses an earlier one's id.
GONE = "gone"
#: Settled rows are kept this long, for diagnosis.
KEEP = timedelta(days=30)


class Wanted(NamedTuple):
    """What a rebuild found for one pull request: ``IN`` or ``OUT``, and why when out."""

    state: str
    detail: str = ""


class Outgoing(NamedTuple):
    notice_id: str
    recipient: str
    text: str
    state: str
    created_at: datetime


def notice_id(preview: str, pull: int, generation: int, stamp: str) -> str:
    """The id of one change of one pull request in one preview. It is made once, in the
    transaction that records the change, and stored with its rows; the time in it keeps it
    unique even after a pruned row lets a generation number come round again."""
    raw = f"{preview}\n{pull}\n{generation}\n{stamp}".encode()
    return hashlib.sha256(raw).hexdigest()[:24]


#: ``(pull, wanted, notice id) -> [(recipient, text)]``: the notices one change sends.
Notices = Callable[[int, Wanted, str], Sequence[tuple[str, str]]]


class EpicPreviewStore:
    """The parts and outbox reads and writes; ``db.Db`` supplies the lock and connection."""

    _lock: Any
    _conn: sqlite3.Connection

    def epic_preview_reconcile(
        self,
        preview: str,
        wanted: Mapping[int, Wanted],
        notices: Notices,
        now: datetime | None = None,
    ) -> list[str]:
        """Record a rebuild's in/out for every open pull request of ``preview``; the ids of
        the notices it queued.

        A pull request first seen in is recorded quietly, and first seen out is announced.
        After that, only a change between in and out is announced: a new generation and its
        outbox rows, in one transaction with the row itself. A pull request no longer open
        (merged, closed, moved to another base) is marked ``GONE``, with nothing said; one
        that comes back is treated like one first seen, under a new generation, except that one
        last out and back in is announced, so its "left out" notice is never left standing."""
        now = now or datetime.now(UTC)
        stamp = now.isoformat()
        queued: list[str] = []
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            held = {
                int(pull): (str(state), int(generation), str(detail))
                for pull, state, generation, detail in self._conn.execute(
                    "SELECT pull, state, generation, detail FROM epic_preview_parts"
                    " WHERE preview = ?",
                    (preview,),
                )
            }
            for pull in set(held) - set(wanted):
                if held[pull][0] != GONE:
                    self._conn.execute(
                        "UPDATE epic_preview_parts SET state = ?, detail = ?, updated_at = ?"
                        " WHERE preview = ? AND pull = ?",
                        (GONE, held[pull][0], stamp, preview, pull),
                    )
            for pull, want in wanted.items():
                state, generation, before = held.get(pull, ("", 0, ""))
                if state == want.state:
                    self._conn.execute(
                        "UPDATE epic_preview_parts SET detail = ?, updated_at = ?"
                        " WHERE preview = ? AND pull = ?",
                        (want.detail, stamp, preview, pull),
                    )
                    continue
                generation += 1
                self._conn.execute(
                    "INSERT INTO epic_preview_parts"
                    " (preview, pull, state, detail, generation, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT (preview, pull) DO UPDATE SET state = excluded.state,"
                    " detail = excluded.detail, generation = excluded.generation,"
                    " updated_at = excluded.updated_at",
                    (preview, pull, want.state, want.detail, generation, stamp),
                )
                if want.state == IN and (not state or (state == GONE and before != OUT)):
                    continue  # first seen in, or back in after a gap it was not out before
                ident = notice_id(preview, pull, generation, stamp)
                rows = [
                    (ident, recipient, text, PENDING, stamp, stamp)
                    for recipient, text in notices(pull, want, ident)
                ]
                self._conn.executemany(
                    "INSERT OR IGNORE INTO epic_preview_outbox"
                    " (notice_id, recipient, text, state, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    rows,
                )
                if rows:
                    queued.append(ident)
            self._conn.execute(
                "DELETE FROM epic_preview_outbox WHERE state IN (?, ?) AND updated_at < ?",
                (SENT, SKIPPED, (now - KEEP).isoformat()),
            )
            self._conn.execute(
                "DELETE FROM epic_preview_parts WHERE state = ? AND updated_at < ?",
                (GONE, (now - 2 * KEEP).isoformat()),
            )
        return queued

    def epic_preview_outbox_due(self) -> list[Outgoing]:
        """Every notice row not yet settled, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT notice_id, recipient, text, state, created_at FROM epic_preview_outbox"
                " WHERE state IN (?, ?) ORDER BY created_at, notice_id, recipient",
                (PENDING, TRYING),
            ).fetchall()
        return [
            Outgoing(str(a), str(b), str(c), str(d), datetime.fromisoformat(str(e)))
            for a, b, c, d, e in rows
        ]

    def epic_preview_outbox_mark(
        self, notice: str, recipient: str, state: str, now: datetime | None = None
    ) -> None:
        stamp = (now or datetime.now(UTC)).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE epic_preview_outbox SET state = ?, updated_at = ?"
                " WHERE notice_id = ? AND recipient = ?",
                (state, stamp, notice, recipient),
            )
