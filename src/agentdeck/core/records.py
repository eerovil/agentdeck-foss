"""The core's rows, and every change of them.

A send's state changes only "from this to that", with one row expected (``move``): no match
means that someone else moved it first, and then nothing is done. Sends waiting, handing over
and taken are under way; every other state is an end, but late proof still turns *not known*
into *read*.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from ..saving import ANY_NUMBER, FormChange, NotMatched, Saver, Statement, Step, Value, announced

WAITING, HANDING_OVER, TAKEN, READ = "waiting", "handing over", "taken", "read"
NOT_SENT, NOT_KNOWN = "not sent", "not known"
CANCELLED, DISMISSED = "cancelled", "dismissed"
UNDER_WAY = (WAITING, HANDING_OVER, TAKEN)
STATES = (*UNDER_WAY, READ, NOT_SENT, NOT_KNOWN, CANCELLED, DISMISSED)

MESSAGE, WAKE_UP, ANSWER, START = "message", "wake-up", "answer", "start"
# Someone waits for a start, and a waiting one holds the chat's move.
DEADLINE_S = {MESSAGE: 30 * 60.0, ANSWER: 30 * 60.0, START: 180.0, WAKE_UP: 6 * 3600.0}
# After a day a settled row loses its words, and after 30 it goes.
WORDS_KEPT_S = 24 * 3600.0
ROW_KEPT_S = 30 * WORDS_KEPT_S
# How long after its last sign of life the runner's word about a chat still counts.
ALIVE_FOR_S = 180.0
# Where a Codex chat's permission switches are kept, with what switching off puts back.
CODEX_SWITCHES = {
    "permission_prompts": ("session_permission_prompts", "previous_policy_json"),
    "bypass_permissions": ("session_bypass_permissions", "previous_settings_json"),
}
# An unread message of a chat at rest is the person's to look at after this.
NEEDS_YOU_AFTER_S = 300.0
# What this version writes. A runner leaves rows of a higher number alone.
FORMAT = 1
OLD, NEW = "old", "new"
SET_ASIDE = "Its program still runs, but the deck has no way to it."

_PROVIDER_IDS = uuid.UUID("5b0d3f0e-6e1c-4a55-9c4e-1f7a3f6a6692")

FORM = FormChange(
    "core-1",
    (
        """CREATE TABLE core_sends (
            number INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL UNIQUE,
            chat TEXT NOT NULL,
            sender TEXT NOT NULL,
            kind TEXT NOT NULL,
            text TEXT,
            files TEXT,
            fingerprint TEXT NOT NULL,
            question TEXT,
            again_of TEXT,
            state TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            format INTEGER NOT NULL,
            created_at REAL NOT NULL,
            deadline_at REAL NOT NULL,
            changed_at REAL NOT NULL,
            attempt INTEGER NOT NULL DEFAULT 0,
            session TEXT,
            provider_id TEXT,
            boot TEXT,
            file TEXT,
            place INTEGER,
            read_place INTEGER,
            carried_by TEXT,
            rule_text TEXT,
            rule_version TEXT,
            note_ids TEXT)""",
        "CREATE INDEX core_sends_by_state ON core_sends (state, chat, number)",
        "CREATE INDEX core_sends_by_chat ON core_sends (chat, number)",
        "CREATE UNIQUE INDEX core_one_live_answer ON core_sends (chat, question)"
        " WHERE kind = 'answer' AND state IN ('waiting', 'handing over', 'taken')",
        "CREATE UNIQUE INDEX core_one_waiting_wake_up ON core_sends (chat)"
        " WHERE kind = 'wake-up' AND state = 'waiting'",
        *announced("core_sends", "core_send", "id", ("state", "reason")),
        # ``view`` is the connection's own summary, which pages show; the columns beside it are
        # what the core decides by. ``session`` NULL: nobody may write to this chat.
        """CREATE TABLE core_chats (
            id TEXT PRIMARY KEY,
            account TEXT NOT NULL,
            worker_key TEXT,
            session TEXT,
            token TEXT,
            folder TEXT,
            model TEXT,
            effort TEXT,
            permission_mode TEXT,
            role TEXT,
            moving_to TEXT,
            known INTEGER NOT NULL DEFAULT 0,
            working_since REAL,
            last_end_at REAL,
            last_end TEXT,
            question TEXT,
            background INTEGER NOT NULL DEFAULT 0,
            stopped_by_person INTEGER NOT NULL DEFAULT 0,
            orderly_stop INTEGER NOT NULL DEFAULT 0,
            trouble TEXT NOT NULL DEFAULT '',
            view TEXT,
            seen_at REAL)""",
        "CREATE UNIQUE INDEX core_chat_by_worker ON core_chats (account, worker_key)",
        *announced(
            "core_chats",
            "core_chat",
            "id",
            ("account", "session", "known", "trouble", "moving_to", "view"),
        ),
        # Which accounts the runner has joined, and when it last said so.
        "CREATE TABLE core_joined (account TEXT PRIMARY KEY, alive_at REAL NOT NULL)",
        "CREATE TABLE core_mode (one INTEGER PRIMARY KEY CHECK (one = 0), mode TEXT NOT NULL)",
        *announced("core_mode", "core_mode", "one", ("mode",)),
    ),
)

DOOR_FORM = FormChange(
    "core-2",
    (
        # What a start asks for, or what an answer says, as JSON. The runner reads it.
        "ALTER TABLE core_sends ADD COLUMN options TEXT",
        "CREATE UNIQUE INDEX core_sent_again_once ON core_sends (again_of)"
        " WHERE again_of IS NOT NULL AND state != 'cancelled'",
        # Ids whose senders gave them up before they arrived: a late one is refused.
        "CREATE TABLE core_given_up (id TEXT PRIMARY KEY, at REAL NOT NULL)",
        # A chat's moves between sessions, only ever added to. A line is NULL when not known.
        """CREATE TABLE chat_moves (
            chat_id TEXT NOT NULL,
            n INTEGER NOT NULL,
            from_session_key TEXT,
            from_line INTEGER,
            to_session_key TEXT NOT NULL,
            to_line INTEGER,
            at REAL NOT NULL,
            why TEXT NOT NULL,
            PRIMARY KEY (chat_id, n))""",
        *announced("chat_moves", "chat_move", "chat_id", ("to_session_key",)),
        # "The core is back" for an account, and gone: not its signs of life.
        *announced("core_joined", "core_account", "account", ("account",)),
    ),
)
WAKING_FORM = FormChange(
    "core-3",
    (
        # What a chat has to be told, once each: ``id`` names what happened, and
        # ``carried_by`` the wake-up that tells it, or why none will.
        """CREATE TABLE core_reasons (
            id TEXT PRIMARY KEY,
            chat TEXT NOT NULL,
            kind TEXT NOT NULL,
            at REAL NOT NULL,
            noticed_at REAL NOT NULL,
            detail TEXT NOT NULL,
            carried_by TEXT)""",
        "CREATE INDEX core_reasons_by_chat ON core_reasons (chat, carried_by)",
        # Since which start of the computer the chat's record is.
        "ALTER TABLE core_chats ADD COLUMN boot TEXT",
        # How many running turns a restart of the runner would cut.
        "ALTER TABLE core_joined ADD COLUMN would_cut INTEGER NOT NULL DEFAULT 0",
    ),
)

FORMS = (FORM, DOOR_FORM, WAKING_FORM)


@dataclass(frozen=True)
class Send:
    number: int
    id: str
    chat: str
    sender: str
    kind: str
    text: str | None
    files: str | None
    fingerprint: str
    question: str | None
    again_of: str | None
    state: str
    reason: str
    format: int
    created_at: float
    deadline_at: float
    changed_at: float
    attempt: int
    session: str | None
    provider_id: str | None
    boot: str | None
    file: str | None
    place: int | None
    options: str | None
    note_ids: str | None
    carried_by: str | None

    @property
    def notes(self) -> list[str]:
        """The deck's notes that ride in front of the words."""
        return json.loads(self.note_ids or "[]")

    @property
    def asked(self) -> dict[str, Any]:
        """What a start or an answer asks for."""
        return json.loads(self.options or "{}")

    @property
    def paths(self) -> tuple[list[str], list[str]]:
        """The pictures shown to the agent with the words, and the files named in them."""
        kept = json.loads(self.files or "{}")
        return kept.get("images", []), kept.get("files", [])

    @property
    def shown_state(self) -> str:
        """The state, or *not known* for one that this version has no name for."""
        return self.state if self.state in STATES else NOT_KNOWN


@dataclass(frozen=True)
class Chat:
    """What the core knows of a chat. ``known`` 0: no runner that is alive has seen it, so it is
    neither working nor resting."""

    id: str
    account: str
    worker_key: str | None
    session: str | None
    token: str | None
    folder: str | None
    model: str | None
    effort: str | None
    permission_mode: str | None
    role: str | None
    moving_to: str | None
    known: int
    working_since: float | None
    last_end_at: float | None
    last_end: str | None
    question: str | None
    background: int
    stopped_by_person: int
    orderly_stop: int
    boot: str | None
    trouble: str
    view: str | None
    seen_at: float | None

    @property
    def working(self) -> bool | None:
        """None is *not known*, which is never *resting*."""
        if not self.known:
            return None
        return bool(self.working_since or self.question or self.background)


def _names(kind: type) -> list[str]:
    return [field.name for field in fields(kind)]


def sends(saver: Saver, where: str, values: tuple[Value, ...] = ()) -> list[Send]:
    rows = saver.read(f"SELECT {', '.join(_names(Send))} FROM core_sends WHERE {where}", values)
    return [Send(*row) for row in rows]


def send_by_id(saver: Saver, send_id: str) -> Send | None:
    return next(iter(sends(saver, "id = ?", (send_id,))), None)


def chats(saver: Saver, where: str = "1", values: tuple[Value, ...] = ()) -> list[Chat]:
    known = (
        "known AND EXISTS (SELECT 1 FROM core_joined j"
        " WHERE j.account = core_chats.account AND alive_at > ?)"
    )
    columns = ", ".join(known if name == "known" else name for name in _names(Chat))
    since = time.time() - ALIVE_FOR_S
    rows = saver.read(f"SELECT {columns} FROM core_chats WHERE {where}", (since, *values))
    return [Chat(*row) for row in rows]


def chat_by_id(saver: Saver, chat_id: str) -> Chat | None:
    """One chat's record; no runner is needed to read it. None: *not known*, and never
    *resting*. A failed read raises, and means the same."""
    return next(iter(chats(saver, "id = ?", (chat_id,))), None)


def mode(saver: Saver) -> str:
    """Which core may own the agents. A failed read raises: then neither may."""
    rows = saver.read("SELECT mode FROM core_mode")
    chosen = rows[0][0] if rows else OLD
    if chosen not in (OLD, NEW):
        raise ValueError(f"unknown choice of core: {chosen!r}")
    return chosen


def choose_mode(chosen: str) -> Step:
    return Step(
        (Statement("INSERT OR REPLACE INTO core_mode VALUES (0, ?)", (chosen,), 1),), durable=True
    )


def provider_id(send_id: str) -> str:
    """The id Claude is given for a message. Always the same for one row, so that a message
    that goes back to waiting is still one message to a holder that saw it after all."""
    return str(uuid.uuid5(_PROVIDER_IDS, send_id))


def fingerprint(
    chat: str, text: str, files: Iterable[str] = (), options: str | None = None
) -> str:
    """Of what is sent and where, the files' contents included."""
    hashes = [hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in files]
    said = [chat, text, hashes, *([options] if options else [])]
    return hashlib.sha256(json.dumps(said).encode()).hexdigest()


def move(send: Send, to: str, reason: str = "", **also: Value) -> Statement:
    """From the state that ``send`` was read in, and the same attempt, to ``to``."""
    names = "".join(f", {name} = ?" for name in also)
    return Statement(
        f"UPDATE core_sends SET state = ?, reason = ?, changed_at = ?{names}"
        " WHERE id = ? AND state = ? AND attempt = ?",
        (to, reason, time.time(), *also.values(), send.id, send.state, send.attempt),
        1,
    )


def moved(saver: Saver, step: Step) -> bool:
    """Save ``step``; False when someone else moved the row first."""
    try:
        saver.save(step)
    except NotMatched:
        return False
    return True


def moves_over() -> Statement:
    """A chat moves for as long as a start of it is under way, and no longer."""
    return Statement(
        "UPDATE core_chats SET moving_to = NULL WHERE moving_to IS NOT NULL AND NOT EXISTS"
        " (SELECT 1 FROM core_sends WHERE chat = core_chats.id AND kind = 'start'"
        " AND state IN ('waiting', 'handing over'))",
        (),
        ANY_NUMBER,
    )


def settle_overdue(saver: Saver) -> None:
    """A message that nobody took in time is not sent. Done by whoever looks first, so that it
    also happens while no runner runs."""
    overdue = "state = 'waiting' AND deadline_at <= ? AND format <= ?"
    now = time.time()
    if saver.read(f"SELECT 1 FROM core_sends WHERE {overdue} LIMIT 1", (now, FORMAT)):
        reason = "It waited too long: the chat could not be reached in time."
        saver.save(
            Step(
                (
                    Statement(
                        f"UPDATE core_sends SET state = ?, reason = ?, changed_at = ?"
                        f" WHERE {overdue}",
                        (NOT_SENT, reason, now, now, FORMAT),
                        ANY_NUMBER,
                    ),
                    moves_over(),
                ),
                durable=True,
            )
        )


def busy_in(saver: Saver, folder: str) -> bool | None:
    """Whether a chat works in ``folder`` or waits to start there. None is *not known*: some
    account has no runner that is alive, so nothing may be removed."""
    inside = "(folder = ? OR substr(folder, 1, ?) = ?)"
    place = (folder, len(folder) + 1, folder + "/")
    starts = sends(saver, "kind = 'start' AND state IN ('waiting', 'handing over', 'not known')")
    asked = [str(send.asked.get("cwd") or "") for send in starts]
    if any(cwd == folder or cwd.startswith(folder + "/") for cwd in asked):
        return True
    here = chats(saver, inside, place)
    if any(chat.working for chat in here):
        return True
    return None if any(chat.working is None for chat in here) else False


def files_folder(database: Path) -> Path:
    """Where the pictures of messages lie until their words go."""
    return database.with_name(database.name + ".files")


def clean_files(database: Path, now: float) -> None:
    """Remove pictures of two days ago: the words they came with have gone by then."""
    for folder in files_folder(database).glob("*"):
        if folder.stat().st_mtime < now - 2 * WORDS_KEPT_S:
            shutil.rmtree(folder, ignore_errors=True)


def clean(now: float) -> Step:
    """Take the words from rows settled a day ago, and the rows settled 30 days ago. A row that
    is under way or not known stays whole until it is settled."""
    settled = "state IN ('read', 'not sent', 'cancelled')"
    return Step(
        (
            Statement(
                "UPDATE core_sends SET text = NULL, rule_text = NULL, files = NULL,"
                " note_ids = NULL, options = NULL"
                f" WHERE text IS NOT NULL AND ({settled} AND changed_at < ?"
                " OR state = 'dismissed')",
                (now - WORDS_KEPT_S,),
                ANY_NUMBER,
            ),
            Statement(
                f"DELETE FROM core_sends WHERE ({settled} OR state = 'dismissed')"
                " AND changed_at < ? AND created_at < ?",
                (now - ROW_KEPT_S, now - ROW_KEPT_S),
                ANY_NUMBER,
            ),
            Statement("DELETE FROM core_given_up WHERE at < ?", (now - ROW_KEPT_S,), ANY_NUMBER),
            Statement(
                "DELETE FROM core_reasons WHERE carried_by IS NOT NULL AND noticed_at < ?",
                (now - ROW_KEPT_S,),
                ANY_NUMBER,
            ),
        )
    )
