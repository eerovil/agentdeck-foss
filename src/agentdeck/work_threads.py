"""A Work's conversations with people (#6471): which threads belong to which Work, and the
program on this host that keeps the messages.

That program answers reads on a private socket (``[messages] socket``). The deck keeps only the
links, never a message's text, sender or title. ``follow`` runs in the services process and links
a thread to a Work when a message in it names the Work's issue; the owner connects and
disconnects on the Work's page, and a helper may connect too (#6492). Drafts, and what wakes
an agent, are in ``work_drafts``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import httpx

from .chats import ChatReads
from .work import WorkRef

log = logging.getLogger(__name__)

SCHEMA = """
-- One conversation or thread of a Work (#6471). A removed link keeps its row, so a later
-- message that names the issue does not bring it back. ``moved`` grows with every message in
-- the thread and every change of the link, so an open page knows when to read again. ``why`` is
-- a helper's own few words for a link it made (#6492).
CREATE TABLE IF NOT EXISTS work_threads (
    work_id TEXT NOT NULL,
    place TEXT NOT NULL,
    service TEXT NOT NULL,
    url TEXT,
    source TEXT NOT NULL,
    linked_at TEXT NOT NULL,
    removed_at TEXT,
    moved INTEGER NOT NULL DEFAULT 1,
    why TEXT,
    PRIMARY KEY (work_id, place)
);
CREATE INDEX IF NOT EXISTS work_threads_by_place ON work_threads (place);
-- How far the messages have been followed, in the message program's own numbers.
CREATE TABLE IF NOT EXISTS messages_followed (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    file TEXT NOT NULL,
    next INTEGER NOT NULL
);
-- How far the owner has dealt with a conversation (#6480): the time of the newest message they
-- saw then. A newer one brings it back to the Messages tab.
CREATE TABLE IF NOT EXISTS places_handled (
    place TEXT PRIMARY KEY,
    up_to TEXT NOT NULL
);
"""

# With a matter's press after it, the secret name of its agent's first session.
TOKEN = "wc-new:"
MATTER = "matter:"  # before the id of a matter with no ticket (``matters``)
PLACE = "place:"  # before a conversation's id where a Work's would stand: one with no Work
OWNER, ADDRESS = "owner", "address"  # who linked it: a press, or an issue address in a message
HELPER = "helper"  # or a helper, which reads the conversations (#6492)
HOLD_S = 25.0  # how long one read waits for something new
READ_S = 3.0  # how long a page waits
RETRY_S = 30.0
_ISSUE = re.compile(
    r"(?<![\w/.-])https://github\.com/([\w.-]+/[\w.-]+)/issues/([1-9]\d*)(?![\w-])", re.IGNORECASE
)


class Unavailable(Exception):
    """The message program did not answer."""


class NotReached(Unavailable):
    """The message program was not reached at all, so it did nothing."""


class ThreadLink(NamedTuple):
    work_id: str
    place: str
    service: str
    url: str | None
    source: str
    why: str | None = None


def named_works(text: str) -> list[str]:
    """The Works whose issue address stands in ``text``, each once."""
    return list(dict.fromkeys(WorkRef(r, int(n)).work_id for r, n in _ISSUE.findall(text)))


def _now() -> str:
    return datetime.now(UTC).isoformat()


class WorkThreadStore:
    """The links' reads and writes; ``db.Db`` supplies the lock and connection."""

    _lock: Any
    _conn: sqlite3.Connection
    _reading: Any

    def messages_followed(self) -> tuple[str, int]:
        with self._reading() as conn:
            row = conn.execute("SELECT file, next FROM messages_followed").fetchone()
        return (str(row[0]), int(row[1])) if row else ("", 0)

    def follow_messages(
        self,
        file: str,
        next_: int,
        messages: Iterable[tuple[str, str, bool]],
        links: Iterable[ThreadLink],
    ) -> bool:
        """Store one answer whole: its new links, the linked threads that got a message, and
        the point to go on from. Safe to repeat. True when a Work's page has something new.
        ``messages`` are each one's place, time and whether another person wrote it.
        A conversation of an open matter stays there: the matter offers the Work instead."""
        from .matters import name_work
        from .work_drafts import note_news

        messages = list(messages)
        with self._lock, self._conn:
            before = self._conn.total_changes
            self._conn.executemany(
                "UPDATE work_threads SET moved = moved + 1 WHERE place = ? AND removed_at IS NULL",
                [(place,) for place, _created, _person in messages],
            )
            self._conn.executemany(
                "INSERT OR IGNORE INTO work_threads"
                " (work_id, place, service, url, source, linked_at) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (*link[:5], _now())
                    for link in links
                    if not name_work(self._conn, link.place, link.work_id)
                ],
            )
            moved = self._conn.total_changes > before
            note_news(self._conn, messages, datetime.now(UTC))
            self._conn.execute(
                "INSERT OR REPLACE INTO messages_followed (id, file, next) VALUES (1, ?, ?)",
                (file, next_),
            )
        return moved

    def connect_thread(self, link: ThreadLink) -> None:
        """The owner's own link. Only this brings a removed one back. ``Refused`` while an open
        matter has the conversation."""
        from .matters import _held
        from .work_drafts import Refused

        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if _held(self._conn, link.place):
                raise Refused(
                    "it is in a matter on the Messages tab. Open it there and move all of it here"
                )
            self._connect(link)

    def _connect(self, link: ThreadLink) -> None:
        self._conn.execute(
            "INSERT INTO work_threads (work_id, place, service, url, source, linked_at)"
            " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (work_id, place) DO UPDATE SET"
            " service = excluded.service, url = excluded.url, source = excluded.source,"
            " linked_at = excluded.linked_at, removed_at = NULL, why = NULL, moved = moved + 1",
            (*link[:5], _now()),
        )

    def suggest_thread(self, link: ThreadLink) -> bool:
        """A helper's link (#6492). False when the Work has the conversation already. ``Refused``
        for a Work the deck does not know, one the owner took the conversation from, and a
        conversation in an open matter."""
        from .matters import _held
        from .work_drafts import Refused

        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT removed_at FROM work_threads WHERE work_id = ? AND place = ?", link[:2]
            ).fetchone()
            if row is not None and row[0]:
                raise Refused("the owner disconnected this conversation from that Work")
            if row is not None:
                return False
            known = "SELECT 1 FROM works WHERE work_id = ?"
            if self._conn.execute(known, (link.work_id,)).fetchone() is None:
                raise Refused("the deck knows no such Work")
            if _held(self._conn, link.place):
                raise Refused("the owner has that conversation in a matter")
            self._conn.execute(
                "INSERT INTO work_threads"
                " (work_id, place, service, url, source, why, linked_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (*link, _now()),
            )
        return True

    def work_threads(self, work_id: str) -> list[ThreadLink]:
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT work_id, place, service, url, source, why FROM work_threads"
                " WHERE work_id = ? AND removed_at IS NULL ORDER BY linked_at, place",
                (work_id,),
            ).fetchall()
        return [ThreadLink(*row) for row in rows]

    def linked_places(self) -> dict[str, str]:
        """Every place some Work holds, and the Work it was connected to last."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT place, work_id FROM work_threads WHERE removed_at IS NULL"
                " AND work_id NOT LIKE 'matter:%' ORDER BY linked_at"
            )
            return {str(place): str(work) for place, work in rows}

    def linked_repositories(self) -> list[str]:
        """The repository, in lower case, of each Work and conversation that are connected."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT work_id FROM work_threads WHERE removed_at IS NULL"
                " AND work_id LIKE 'github_issue:%'"
            )
            return [str(row[0]).partition(":")[2].partition("#")[0] for row in rows]

    def handled_places(self) -> dict[str, str]:
        with self._reading() as conn:
            return dict(conn.execute("SELECT place, up_to FROM places_handled").fetchall())

    def handle_place(self, place: str, up_to: str) -> None:
        """Never back: a press on an older page leaves a later mark as it is."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO places_handled VALUES (?, ?) ON CONFLICT (place) DO UPDATE SET"
                " up_to = max(up_to, excluded.up_to)",
                (place, up_to),
            )

    def messages_mark(self) -> str:
        """Moves with every new message and with whatever changes a conversation's row."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT (SELECT next FROM messages_followed),"
                " (SELECT sum(moved) FROM work_threads),"
                " (SELECT group_concat(state || revision) FROM message_drafts"
                "  WHERE state IN ('waiting', 'sending', 'refused', 'uncertain')),"
                " (SELECT max(rowid) || max(up_to) FROM places_handled),"
                " (SELECT group_concat(start || wanted || became || named) FROM matters)"
            ).fetchone()
            pressed = conn.execute("SELECT press FROM matters WHERE press != ''").fetchall()
            started = len(ChatReads(conn).sessions_of(TOKEN + press for (press,) in pressed))
        return hashlib.sha1(repr((*row, started)).encode(), usedforsecurity=False).hexdigest()[:12]

    def work_threads_mark(self, work_id: str) -> int:
        """Grows whenever the Work's conversations may look different."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT coalesce(sum(moved), 0) FROM work_threads WHERE work_id = ?", (work_id,)
            ).fetchone()
        return int(row[0])


async def ask(
    socket: str, path: str, params: Iterable[tuple[str, str]] = (), *, wait: float = READ_S
) -> dict:
    """One read. ``Unavailable`` for anything but a whole answer; it never says what was asked."""
    request = httpx.Request("GET", f"http://messages/v1/{path}", params=list(params))
    code, body = await _exchange(socket, request, wait)
    if code != 200:
        raise Unavailable(f"status {code}")
    return body


async def give(socket: str, path: str, body: dict, *, wait: float = 10.0) -> tuple[int, dict]:
    """One write: the answer's status and body. ``NotReached`` when it surely did nothing;
    any other ``Unavailable`` leaves that unknown."""
    return await _exchange(
        socket, httpx.Request("POST", f"http://messages/v1/{path}", json=body), wait
    )


async def _exchange(socket: str, request: httpx.Request, wait: float) -> tuple[int, dict]:
    code, _headers, content = await fetch(socket, request, wait)
    try:
        body = json.loads(content)
    except ValueError as exc:
        raise Unavailable(type(exc).__name__) from exc
    if isinstance(body, dict):
        return code, body
    raise Unavailable(f"status {code}")


async def fetch(socket: str, request: httpx.Request, wait: float) -> tuple[int, dict, bytes]:
    """The answer's status, headers and bytes. Past httpx's client, which writes every address,
    search words too, to the log."""
    try:
        async with (
            asyncio.timeout(wait),
            httpx.AsyncHTTPTransport(uds=str(Path(socket).expanduser())) as transport,
        ):
            response = await transport.handle_async_request(request)
            await response.aread()
        return response.status_code, dict(response.headers), response.content
    except httpx.ConnectError as exc:
        raise NotReached(type(exc).__name__) from exc
    except (httpx.HTTPError, OSError, TimeoutError) as exc:
        raise Unavailable(type(exc).__name__) from exc


async def follow_once(socket: str, db: WorkThreadStore, *, hold: float = HOLD_S) -> bool:
    """Wait for new messages and store what they mean for the links."""
    file, since = await asyncio.to_thread(db.messages_followed)
    params = [("file", file), ("since", str(since)), ("wait", str(hold))]
    news = await ask(socket, "new", params, wait=hold + 10)
    try:
        messages = news["messages"]
        links = [
            ThreadLink(work_id, m["place"], m["service"], m["link"], ADDRESS)
            for m in messages
            for work_id in named_works(m["text"])
        ]
        told = [
            (m["place"], m["created"], not (m["mine"] or m.get("bot", True))) for m in messages
        ]
        point = (str(news["file"]), int(news["next"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise Unavailable("an answer of another shape") from exc
    if not messages and point == (file, since):
        return False
    return await asyncio.to_thread(db.follow_messages, *point, told, links)


async def follow(
    socket: str,
    db: WorkThreadStore,
    moved: Callable[[], None],
    tend: Callable[[], Awaitable[bool]],
    read: Callable[[], None] = lambda: None,
) -> None:
    """Follow new messages until cancelled. After each read ``tend`` the drafts and say ``read``.
    While the program is away nothing is lost: the stored point stays where it was."""
    away = False
    while True:
        try:
            if await follow_once(socket, db):
                moved()
            if await tend():
                moved()
            read()
            if away:
                log.info("messages: following again")
            away = False
        except (Unavailable, sqlite3.Error) as exc:
            if not away:
                log.warning("messages: cannot follow, trying every %.0f s: %s", RETRY_S, exc)
            away = True
            await asyncio.sleep(RETRY_S)
