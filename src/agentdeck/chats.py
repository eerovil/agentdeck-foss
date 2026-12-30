"""What the deck has saved about its chats: the one place that reads and saves it (#6719).

A chat is one conversation with the person. Its sessions are the agents' conversations it has
been carried on in, one after another. Every fact stays with the session it came from, and the
chat's own view, such as which title counts, is worked out on reading.

Three answers are kept apart. A chat or fact that is not there is ``None`` or empty. One that
the records cannot tell is ``NOT_KNOWN``. A read that failed raises ``NotRead``.

A save is one ``Step`` whose conditions sit in its statements, so when two programs save at
once the database decides. ``also`` takes the caller's own statements into the same step; a
save that answers False has saved none of them.

The records are still in the tables of ``db.py``, which this module's triggers follow, so that
``moved_since`` also tells what a program saved without coming through here. Such a save does
not ring the bell. Calls block: never use them on an event loop.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum, StrEnum
from pathlib import Path
from typing import Final, NamedTuple

from .saving import (
    ANY_NUMBER,
    AT_LEAST_ONE,
    FormChange,
    Moved,
    NotMatched,
    NotRead,
    Read,
    Saver,
    Statement,
    Step,
    Value,
    announced,
)

_TRIES = 5  # each new try means that another program's save came first


class Missing(Enum):
    NOT_KNOWN = "not known"

    def __bool__(self) -> bool:
        raise TypeError("NOT_KNOWN is neither yes nor no; compare with `is`")


NOT_KNOWN: Final = Missing.NOT_KNOWN


class Refused(Exception):
    """The records as they are do not allow this; nothing was saved."""


class By(StrEnum):
    """Who gave a title. The first one counts most."""

    PERSON = "user"
    AGENT = "agent"
    MADE_UP = "deckhand"


class Kind(StrEnum):
    """What a start is for."""

    SIDE = "side"  # the one side chat in the message box
    CUT = "cut"  # a chat of its own, cut from a reply by the person or for a Work
    CONTINUATION = "continuation"  # a chat of its own that carries the work on
    NEXT = "next"  # the same chat's next session


@dataclass(frozen=True)
class ChatSession:
    key: str
    added_at: datetime
    # As last seen in the agent's own file; None when it has not been seen there.
    file_title: str | None
    folder: str | None
    kind: str | None
    started_here: bool  # it has a secret name, which every session the deck starts gets
    is_helper: bool = False
    parent: str | None = None  # of a helper, as it was saved: a key, or the part after the account


@dataclass(frozen=True)
class Title:
    session: str
    text: str
    by: By
    at: datetime
    evidence: str


@dataclass(frozen=True)
class Link:
    """A pull request or an issue. ``work`` is the Work a pull request is for, or ""."""

    session: str
    repository: str
    number: int
    at: datetime
    work: str = ""

    @property
    def identity(self) -> tuple[str, int]:
        return self.repository.lower(), self.number


@dataclass(frozen=True)
class Report:
    """What the agent said of itself. Only ``waiting`` asks for the person."""

    session: str
    state: str  # waiting or finished
    detail: str
    at: datetime


@dataclass(frozen=True)
class Question:
    """A question as seen in the agent's file. ``seen_line`` moves without being announced."""

    session: str
    text: str
    source: str
    asked_at: datetime
    asked_line: int
    seen_line: int
    seen_session: str | None
    answered_line: int | None
    answered_session: str | None


@dataclass(frozen=True)
class Start:
    """A new session that was asked for, from the claim on. ``session`` is None until it is
    known. ``cut`` is the agent program's own name for the place ``line``. ``heard_*`` is how
    far a side chat has been told of its main chat."""

    token: str
    kind: Kind
    source: str
    line: int | None
    cut: str | None
    request: str | None
    at: datetime
    handed_over: bool | Missing
    session: str | None
    heard_session: str | None = None
    heard_line: int | None = None


@dataclass(frozen=True)
class Move:
    """The chat went on in another session. A ``source`` on number 1 means that there were
    earlier moves nobody saved. ``line`` is the last one read of the source, and ``target_line``
    the last one the target already had: 0 for a new session."""

    number: int
    source: str | None
    line: int | Missing
    target: str
    target_line: int | Missing
    at: datetime
    why: str


@dataclass(frozen=True)
class Chat:
    id: str
    created_at: datetime
    addresses: tuple[str, ...]  # old ids that lead here
    sessions: tuple[ChatSession, ...]  # in the order they were added
    titles: tuple[Title, ...]
    pull_request_links: tuple[Link, ...]
    issue_links: tuple[Link, ...]
    reports: tuple[Report, ...]
    questions: tuple[Question, ...]
    opened: Mapping[str, datetime]
    hidden: Mapping[str, tuple[tuple[int, int], ...]]  # first and last line, by session
    person_wrote_at: datetime | None
    origin: Start | None  # how this chat was split off or continued from another
    starts: tuple[Start, ...]  # those asked for from this chat, oldest first
    helper_of: str | Missing | None  # the parent's chat id; None: not a helper
    helpers: tuple[str, ...]
    moves: tuple[Move, ...] | Missing

    @property
    def title(self) -> Title | None:
        order = list(By)
        return min(self.titles, key=lambda t: (order.index(t.by), -t.at.timestamp()), default=None)

    @property
    def pull_requests(self) -> tuple[Link, ...]:
        return _each_once(self.pull_request_links)

    @property
    def issues(self) -> tuple[Link, ...]:
        return _each_once(self.issue_links)

    @property
    def report(self) -> Report | None:
        return self.reports[-1] if self.reports else None

    @property
    def question(self) -> Question | None:
        return self.questions[-1] if self.questions else None

    @property
    def opened_at(self) -> datetime | None:
        return max(self.opened.values(), default=None)

    @property
    def side_chat(self) -> Start | None:
        """The newest one, also while it is still starting."""
        return next((s for s in reversed(self.starts) if s.kind is Kind.SIDE), None)


class Facts(NamedTuple):
    """Every fact of every chat, for a program that keeps copies: ``Chats.facts``."""

    titles: list[Title]
    pull_requests: list[Link]
    issues: list[Link]
    reports: list[Report]
    questions: list[Question]
    opened: dict[str, datetime]
    hidden: dict[str, tuple[tuple[int, int], ...]]
    wrote: dict[str, datetime]  # by chat
    helpers: dict[str, str | None]  # the parent as it was saved
    tokens: dict[str, str]


@dataclass(frozen=True)
class ChatIdentity:
    """One chat and the keys of its sessions, oldest first."""

    chat_id: str
    legs: tuple[str, ...]

    @property
    def newest_session_key(self) -> str:
        """Where the chat grew last, which is what adding a session needs. Which one is working
        is another question: ``chat_identity.working_leg`` (#1501)."""
        return self.legs[-1]


@dataclass(frozen=True)
class ChatSnapshot:
    """Which chat every session is in. It never changes: a later one is another object."""

    legs_by_chat: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    chat_by_session: Mapping[str, str] = field(default_factory=dict)
    aliases: Mapping[str, str] = field(default_factory=dict)  # an old address, and its chat

    def chat_by_id(self, chat_id: str) -> ChatIdentity | None:
        """By its id or an old address."""
        id = self.aliases.get(chat_id, chat_id)
        legs = self.legs_by_chat.get(id)
        return ChatIdentity(id, legs) if legs else None

    def chat_for_session(self, session_key: str) -> ChatIdentity | None:
        id = self.chat_by_session.get(session_key)
        return ChatIdentity(id, self.legs_by_chat[id]) if id is not None else None


class Claimed(NamedTuple):
    """``start`` is the one that stands; ``new`` says that this call made it."""

    start: Start
    new: bool


class Seen(NamedTuple):
    """A session as its agent's file shows it."""

    session: str
    account: str
    title: str | None
    folder: str | None
    kind: str | None


def _each_once(links: Iterable[Link]) -> tuple[Link, ...]:
    """In the order they came. The Work is taken from the first that names one."""
    found: dict[tuple[str, int], Link] = {}
    for link in links:
        first = found.setdefault(link.identity, link)
        if link.work and not first.work:
            found[link.identity] = link
    return tuple(found.values())


_BY_SESSION = "chat_session"
_BY_CHAT = "chat"
_BY_TOKEN = "chat_token"
_BY_HELPER = "chat_helper"
_BY_MEMBER = "chat_member"  # a session that got a chat or another one
_KINDS = (_BY_SESSION, _BY_CHAT, _BY_TOKEN, _BY_HELPER, _BY_MEMBER, "chat_move")

_FORM = FormChange(
    "chats-announced-1",
    tuple(
        sql
        for table, kind, key, fields in (
            ("chat_legs", _BY_CHAT, "chat_id", ("session_key", "position")),
            ("chat_legs", _BY_MEMBER, "session_key", ("chat_id",)),
            ("chat_aliases", _BY_CHAT, "chat_id", ("alias_chat_id",)),
            ("chat_person_messages", _BY_CHAT, "chat_id", ("at",)),
            # Not when it was last seen, which every look at the files writes.
            ("sessions_seen", _BY_SESSION, "session_key", ("title", "cwd", "kind")),
            ("generated_titles", _BY_SESSION, "session_key", ("title", "source", "updated_at")),
            ("session_pull_requests", _BY_SESSION, "session_key",
             ("repository", "number", "work_id")),
            ("session_issues", _BY_SESSION, "session_key", ("repository", "number")),
            ("session_attention_reports", _BY_SESSION, "session_key",
             ("state", "detail", "updated_at")),
            ("session_open_questions", _BY_SESSION, "session_key",
             ("question", "source", "asked_at", "asked_seq", "answered_seq",
              "answered_session_key")),
            ("session_last_opened", _BY_SESSION, "session_key", ("opened_at",)),
            ("transcript_rollbacks", _BY_SESSION, "session_key", ("first_seq", "last_seq")),
            ("chat_successors", _BY_SESSION, "source_session_key",
             ("token", "target_session_key")),
            ("chat_forks", _BY_SESSION, "source_session_key",
             ("token", "kind", "cut_ref", "seen_session_key", "seen_seq")),
            ("continued_chat_starts", _BY_SESSION, "source_session_key", ("token", "state")),
            # Also by token: the chat that came of a start reads it too.
            ("chat_forks", _BY_TOKEN, "token", ("cut_ref", "seen_session_key", "seen_seq")),
            ("continued_chat_starts", _BY_TOKEN, "token", ("state",)),
            ("session_tokens", _BY_TOKEN, "token", ("session_key",)),
            ("delegated_sessions", _BY_HELPER, "session_key", ("parent_session_id",)),
        )
        for sql in announced(table, kind, key, fields)
    ),
)  # fmt: skip

# Every start in one form. A row of ``continued_chat_starts`` that shares its token with one of
# the other two tables only tells whether that start was handed over.
_STARTS = """
SELECT f.token, coalesce(f.kind, 'cut') AS kind, f.source_session_key AS source,
    f.source_seq, f.cut_ref, f.action_id AS request, f.reserved_at AS at, c.state,
    t.session_key AS session, f.seen_session_key, f.seen_seq
FROM chat_forks f LEFT JOIN continued_chat_starts c USING (token)
    LEFT JOIN session_tokens t USING (token)
UNION ALL
SELECT s.token, 'next', s.source_session_key, NULL, NULL, s.token, s.reserved_at, c.state,
    s.target_session_key, NULL, NULL
FROM chat_successors s LEFT JOIN continued_chat_starts c USING (token)
UNION ALL
SELECT c.token, 'continuation', c.source_session_key, NULL, NULL, c.token, c.reserved_at, c.state,
    t.session_key, NULL, NULL
FROM continued_chat_starts c LEFT JOIN session_tokens t USING (token)
WHERE c.token NOT IN (SELECT token FROM chat_successors)
    AND c.token NOT IN (SELECT token FROM chat_forks)
"""

# The sessions of the chat that session ?1 belongs to, itself included also when it has none.
_SAME_CHAT = (
    "(SELECT ?1 UNION SELECT other.session_key FROM chat_legs own"
    " JOIN chat_legs other USING (chat_id) WHERE own.session_key = ?1)"
)

# Which of two states pages showed while the old one was still there (#6869). Nothing uses it any
# more, but the version before reads it, if this one is ever undone.
_SHOWN_FORM = FormChange(
    "chats-shown-1",
    (
        "CREATE TABLE chat_state_shown (one INTEGER PRIMARY KEY CHECK (one = 0),"
        " shows TEXT NOT NULL CHECK (shows IN ('today', 'beside', 'new')))",
        "INSERT INTO chat_state_shown VALUES (0, 'today')",
        *announced("chat_state_shown", "chat_state_shown", "one", ("shows",)),
    ),
)


def _time(text: str | float) -> datetime:
    if isinstance(text, (float, int)):
        return datetime.fromtimestamp(text, UTC)
    at = datetime.fromisoformat(text)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _text(at: datetime | None) -> str:
    return (at or datetime.now(UTC)).astimezone(UTC).isoformat()


def _start(row: Sequence) -> Start:
    token, kind, source, line, cut, request, at, state, session, heard, heard_line = row
    handed_over = NOT_KNOWN if state is None else state == "dispatched"
    return Start(
        token, Kind(kind), source, line, cut, request, _time(at), handed_over, session, heard,
        heard_line,
    )  # fmt: skip


def _accounts(read: Read) -> list[str]:
    """The accounts that have sessions, by jumping from one to the next in the index."""
    found: list[str] = []
    after = ""
    while key := read("SELECT min(session_key) FROM chat_legs WHERE session_key > ?", after)[0][0]:
        found.append(key.rpartition(":")[0])
        after = found[-1] + ";"  # the sign after ":"
    return found


def _legs(read: Read, ids: Iterable[str] | None) -> dict[str, tuple[str, ...]]:
    """The sessions of these chats, or of all, oldest first."""
    found: dict[str, list[str]] = {}
    of = "chat_legs" if ids is None else "json_each(?) CROSS JOIN chat_legs ON chat_id = value"
    values = () if ids is None else (json.dumps(list(ids)),)
    for id, key in read(
        f"SELECT chat_id, session_key FROM {of} ORDER BY chat_id, position", *values
    ):
        found.setdefault(id, []).append(key)
    return {id: tuple(keys) for id, keys in found.items()}


def _chat_ids(read: Read, sessions: Iterable[str]) -> dict[str, str]:
    return dict(
        read(
            "SELECT session_key, chat_id FROM json_each(?) CROSS JOIN chat_legs"
            " ON session_key = value",
            json.dumps(list(sessions)),
        )
    )


def _leads_to(read: Read, ids: Iterable[str]) -> dict[str, str]:
    """The chat of each of these that is an old address."""
    return dict(
        read(
            "SELECT alias_chat_id, chat_id FROM json_each(?) CROSS JOIN chat_aliases"
            " ON alias_chat_id = value",
            json.dumps(list(ids)),
        )
    )


def _parents(read: Read, named: Iterable[str]) -> dict[str, str]:
    """The chat of each parent as it was saved: a session key, or only the part after the
    account's name."""
    asked = set(named)
    bare = {name for name in asked if ":" not in name}
    keys = {name: name for name in asked - bare}
    if bare:
        keys |= {f"{account}:{name}": name for account in _accounts(read) for name in bare}
    return {keys[key]: chat for key, chat in _chat_ids(read, keys).items()}


# The facts that stay with a session: what to read of each table, and what to make of a row.
_ROWS: dict[str, tuple[str, Callable]] = {
    "generated_titles": (
        "title, source, updated_at, evidence_signature",
        lambda key, text, by, at, evidence: Title(key, text, By(by), _time(at), evidence),
    ),
    "session_pull_requests": (
        "repository, number, added_at, work_id",
        lambda key, repository, number, at, work: Link(key, repository, number, _time(at), work),
    ),
    "session_issues": (
        "repository, number, added_at",
        lambda key, repository, number, at: Link(key, repository, number, _time(at)),
    ),
    "session_attention_reports": (
        "state, detail, updated_at",
        lambda key, state, detail, at: Report(key, state, detail or "", _time(at)),
    ),
    "session_open_questions": (
        "question, source, asked_at, asked_seq, observed_seq, observed_session_key,"
        " answered_seq, answered_session_key",
        lambda key, text, source, at, *rest: Question(key, text, source, _time(at), *rest),
    ),
    "session_last_opened": ("opened_at", lambda key, at: (key, _time(at))),
    "transcript_rollbacks": ("first_seq, last_seq", lambda key, *lines: (key, lines)),
}
_ORDERED = {
    "session_pull_requests": "added_at, t.rowid",
    "session_issues": "added_at, t.rowid",
    "transcript_rollbacks": "first_seq",
}


def _rows(read: Read, table: str, keys: str | None = None) -> list:
    """The facts in one table, of these sessions in the order given, or of all."""
    columns, make = _ROWS[table]
    # One kind was guessed from a question mark by an older deck (#6106).
    which = " AND source <> 'trailing'" if table == "session_open_questions" else ""
    order = _ORDERED.get(table, "t.rowid")
    if keys is None:
        sql = f"SELECT session_key, {columns} FROM {table} t WHERE true{which} ORDER BY {order}"
        return [make(*row) for row in read(sql)]
    sql = (
        f"SELECT session_key, {columns} FROM json_each(?) CROSS JOIN {table} t"
        f" ON session_key = value{which} ORDER BY json_each.key, {order}"
    )
    return [make(*row) for row in read(sql, keys)]


def _by_session(rows: Iterable[tuple[str, tuple[int, int]]]) -> dict[str, tuple]:
    found: dict[str, tuple] = {}
    for session, lines in rows:
        found[session] = (*found.get(session, ()), lines)
    return found


def _chats(read: Read, asked: Iterable[str]) -> dict[str, Chat]:
    """The chats by the id that was asked for. Unknown ids are left out."""
    asked = list(dict.fromkeys(asked))
    leads_to = _leads_to(read, asked)
    ids = json.dumps(list(dict.fromkeys(leads_to.get(id, id) for id in asked)))
    created: dict[str, datetime] = {}
    sessions: dict[str, list[ChatSession]] = {}
    chat_of: dict[str, str] = {}
    parent_of: dict[str, str | None] = {}
    for id, created_at, key, added_at, *seen, started_here, is_helper, parent in read(
        "SELECT chat_id, c.created_at, l.session_key, added_at, title, cwd, kind,"
        " EXISTS (SELECT 1 FROM session_tokens t WHERE t.session_key = l.session_key),"
        " d.session_key IS NOT NULL, d.parent_session_id"
        " FROM json_each(?) CROSS JOIN chats c ON c.chat_id = value"
        " CROSS JOIN chat_legs l USING (chat_id) LEFT JOIN sessions_seen s"
        " ON s.session_key = l.session_key LEFT JOIN delegated_sessions d"
        " ON d.session_key = l.session_key ORDER BY chat_id, position",
        ids,
    ):
        created[id] = _time(created_at)
        helps = bool(is_helper)
        session = ChatSession(key, _time(added_at), *seen, bool(started_here), helps, parent)
        if helps:
            parent_of[key] = parent
        sessions.setdefault(id, []).append(session)
        chat_of[key] = id
    if not sessions:
        return {}
    # In the chats' own order, so each table's rows come oldest session first.
    keys = json.dumps(list(chat_of))

    def facts(table: str) -> dict[str, tuple]:
        found: dict[str, list] = {}
        for row in _rows(read, table, keys):
            found.setdefault(chat_of[row.session], []).append(row)
        return {id: tuple(rows) for id, rows in found.items()}

    titles, reports = facts("generated_titles"), facts("session_attention_reports")
    questions = facts("session_open_questions")
    pull_requests, issues = facts("session_pull_requests"), facts("session_issues")
    opened: dict[str, dict[str, datetime]] = {}
    for session, at in _rows(read, "session_last_opened", keys):
        opened.setdefault(chat_of[session], {})[session] = at
    hidden: dict[str, dict[str, tuple[tuple[int, int], ...]]] = {}
    for session, lines in _by_session(_rows(read, "transcript_rollbacks", keys)).items():
        hidden.setdefault(chat_of[session], {})[session] = lines

    addresses: dict[str, list[str]] = {}
    for old, id in read("SELECT alias_chat_id, chat_id FROM chat_aliases ORDER BY rowid"):
        addresses.setdefault(id, []).append(old)
    # Also under an old address: a page may have saved it before the chats were joined.
    wrote: dict[str, datetime] = {}
    place_of = {place: id for id in sessions for place in (id, *addresses.get(id, ()))}
    for place, at in read(
        "SELECT value, at FROM json_each(?) CROSS JOIN chat_person_messages ON chat_id = value",
        json.dumps(list(place_of)),
    ):
        id = place_of[place]
        wrote[id] = max(_time(at), wrote.get(id, _time(at)))

    origins: dict[str, Start] = {}
    starts: dict[str, list[Start]] = {}
    for row in read(
        f"WITH asked AS (SELECT value FROM json_each(?)), start AS ({_STARTS})"
        " SELECT * FROM start WHERE source IN asked OR session IN asked ORDER BY at",
        keys,
    ):
        start = _start(row)
        if start.source in chat_of:
            starts.setdefault(chat_of[start.source], []).append(start)
        if start.session in chat_of and start.kind is not Kind.NEXT:
            origins[chat_of[start.session]] = start

    parent_chats = _parents(read, {parent for parent in parent_of.values() if parent})
    helper_of: dict[str, str | Missing] = {}
    for session, parent in parent_of.items():
        # The newest session that names one tells, as in ``AppState._parent_key``.
        parent_chat = parent_chats.get(parent, NOT_KNOWN)
        if parent_chat is NOT_KNOWN or parent_chat == chat_of[session]:
            helper_of.setdefault(chat_of[session], NOT_KNOWN)
        else:
            helper_of[chat_of[session]] = parent_chat
    names = {key: id for key, id in chat_of.items()}
    names |= {key.rpartition(":")[2]: id for key, id in chat_of.items()}
    helpers: dict[str, dict[str, None]] = {}
    for parent, helper in read(
        "SELECT parent_session_id, chat_id FROM delegated_sessions JOIN chat_legs"
        " USING (session_key) WHERE parent_session_id IN (SELECT value FROM json_each(?))"
        " ORDER BY created_at",
        json.dumps(list(names)),
    ):
        if helper != names[parent]:
            helpers.setdefault(names[parent], {})[helper] = None

    moves: dict[str, list[Move]] = {}
    # The new long-running core makes this table (#6694).
    if read("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chat_moves'"):
        for id, number, source, line, target, target_line, at, why in read(
            "SELECT chat_id, n, from_session_key, from_line, to_session_key, to_line, at, why"
            " FROM json_each(?) CROSS JOIN chat_moves ON chat_id = value ORDER BY chat_id, n",
            ids,
        ):
            line = NOT_KNOWN if line is None else line
            target_line = NOT_KNOWN if target_line is None else target_line
            moves.setdefault(id, []).append(
                Move(number, source or None, line, target, target_line, _time(at), why)
            )

    found = {
        id: Chat(
            id=id,
            created_at=created[id],
            addresses=tuple(addresses.get(id, ())),
            sessions=tuple(sessions[id]),
            titles=titles.get(id, ()),
            pull_request_links=pull_requests.get(id, ()),
            issue_links=issues.get(id, ()),
            reports=reports.get(id, ()),
            questions=questions.get(id, ()),
            opened=opened.get(id, {}),
            hidden=hidden.get(id, {}),
            person_wrote_at=wrote.get(id),
            origin=origins.get(id),
            starts=tuple(starts.get(id, ())),
            helper_of=helper_of.get(id),
            helpers=tuple(helpers.get(id, ())),
            moves=tuple(moves[id]) if id in moves else NOT_KNOWN,
        )
        for id in sessions
    }
    return {id: found[real] for id in asked if (real := leads_to.get(id, id)) in found}


def _new_chat(session: str, at: str, id: str | None = None) -> tuple[Statement, ...]:
    id = id or uuid.uuid4().hex
    free = "WHERE NOT EXISTS (SELECT 1 FROM chat_legs WHERE session_key = ?)"
    return (
        Statement(
            f"INSERT INTO chats (chat_id, created_at) SELECT ?, ? {free}"
            " AND NOT EXISTS (SELECT 1 FROM chat_aliases WHERE alias_chat_id = ?)",
            (id, at, session, id),
            1,
        ),
        Statement(
            "INSERT INTO chat_legs (chat_id, position, session_key, added_at)"
            f" SELECT ?, 0, ?, ? {free}",
            (id, session, at, session),
            1,
        ),
    )


class ChatReads:
    """The questions about chats, asked on a connection of the caller's: inside its own open
    transaction, or on a file that must not be written. Errors are SQLite's own."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def _reading(self) -> AbstractContextManager[Read]:
        return nullcontext(lambda sql, *values: self._connection.execute(sql, values).fetchall())

    def chat(self, id: str) -> Chat | None:
        """By its id or an old address."""
        return self.chats([id]).get(id)

    def chat_of(self, session: str) -> Chat | None:
        with self._reading() as read:
            id = _chat_ids(read, [session]).get(session)
            return _chats(read, [id]).get(id) if id else None

    def chats(self, ids: Iterable[str]) -> dict[str, Chat]:
        """Many at once, by the id asked for. A chat the deck never had is left out."""
        with self._reading() as read:
            return _chats(read, ids)

    def ids_of(self, sessions: Iterable[str]) -> dict[str, str]:
        """The chat id of each session. One without a chat is left out."""
        with self._reading() as read:
            return _chat_ids(read, sessions)

    def used_since(self, at: datetime) -> set[str]:
        """The chats that were made, or that the person opened or wrote to, after ``at``."""
        with self._reading() as read:
            rows = read(
                "SELECT chat_id FROM chats WHERE created_at > ?1 UNION"
                " SELECT chat_id FROM chat_person_messages WHERE at > ?1 UNION SELECT chat_id"
                " FROM session_last_opened JOIN chat_legs USING (session_key)"
                " WHERE opened_at > ?1",
                _text(at),
            )
            return {row[0] for row in rows}

    def session_of(self, token: str) -> str | None:
        """The session that was started with this secret name."""
        with self._reading() as read:
            rows = read("SELECT session_key FROM session_tokens WHERE token = ?", token)
            return rows[0][0] if rows else None

    def token_of(self, session: str) -> str | None:
        """The secret name the session was started with: the oldest, if it has several."""
        with self._reading() as read:
            rows = read(
                "SELECT token FROM session_tokens WHERE session_key = ?"
                " ORDER BY created_at, rowid LIMIT 1",
                session,
            )
            return rows[0][0] if rows else None

    def tokens_of(self, sessions: Iterable[str]) -> dict[str, str]:
        """The secret names of these sessions, each with its session."""
        with self._reading() as read:
            return dict(
                read(
                    "SELECT token, session_key FROM json_each(?) CROSS JOIN session_tokens"
                    " ON session_key = value",
                    json.dumps(list(sessions)),
                )
            )

    def sessions_of(
        self, tokens: Iterable[str], *, since: datetime | None = None
    ) -> dict[str, str]:
        """The session of each of these secret names that has one, or got its first ``since``."""
        with self._reading() as read:
            return dict(
                read(
                    "SELECT token, session_key FROM json_each(?) CROSS JOIN session_tokens"
                    " ON token = value WHERE created_at >= ?",
                    json.dumps(list(tokens)),
                    _text(since) if since else "",
                )
            )

    def sessions_in(self, id: str) -> tuple[str, ...]:
        """The sessions of the chat with this id or old address, oldest first."""
        with self._reading() as read:
            moved = read("SELECT chat_id FROM chat_aliases WHERE alias_chat_id = ?", id)
            id = moved[0][0] if moved else id
            return _legs(read, [id]).get(id, ())

    def sessions_beside(self, session: str) -> tuple[str, ...]:
        """All sessions of its chat, oldest first; itself alone when it has no chat."""
        with self._reading() as read:
            id = _chat_ids(read, [session]).get(session)
            return _legs(read, [id])[id] if id else (session,)

    def titles_of(self, sessions: Iterable[str]) -> list[Title]:
        with self._reading() as read:
            return _rows(read, "generated_titles", json.dumps(list(sessions)))

    def settled_tokens(self) -> dict[str, str]:
        """Every secret name with its session, but those a next session still waits on: tying
        one of these again would change nothing."""
        with self._reading() as read:
            return dict(
                read(
                    "SELECT token, session_key FROM session_tokens WHERE token NOT IN"
                    " (SELECT token FROM chat_successors WHERE target_session_key IS NULL)"
                )
            )

    def helpers_since(self, at: datetime) -> set[str]:
        """The sessions first saved as a helper then or later."""
        with self._reading() as read:
            sql = "SELECT session_key FROM delegated_sessions WHERE created_at >= ?"
            rows = read(sql, _text(at))
            return {row[0] for row in rows}

    def tokens(self) -> dict[str, str]:
        """Every secret name whose session is known, with that session."""
        with self._reading() as read:
            return dict(read("SELECT token, session_key FROM session_tokens"))

    def ties(self) -> int:
        """How many secret names have their session. It only grows."""
        with self._reading() as read:
            return read("SELECT count(*) FROM session_tokens")[0][0]

    def folders(self) -> dict[str, str]:
        """The folder each session was last seen in."""
        with self._reading() as read:
            return dict(
                read(
                    "SELECT session_key, cwd FROM sessions_seen WHERE cwd IS NOT NULL AND cwd != ''"
                )
            )

    def facts(self) -> Facts:
        """Everything, in one pass over each table."""
        with self._reading() as read:
            return Facts(
                _rows(read, "generated_titles"),
                _rows(read, "session_pull_requests"),
                _rows(read, "session_issues"),
                _rows(read, "session_attention_reports"),
                _rows(read, "session_open_questions"),
                dict(_rows(read, "session_last_opened")),
                _by_session(_rows(read, "transcript_rollbacks")),
                {id: _time(at) for id, at in read("SELECT chat_id, at FROM chat_person_messages")},
                dict(read("SELECT session_key, parent_session_id FROM delegated_sessions")),
                dict(read("SELECT token, session_key FROM session_tokens")),
            )

    def start_of(self, *, source: str = "", target: str = "", request: str = "") -> Start | None:
        """The newest next session asked for from ``source``, the start that ``target`` came of,
        or the start of this ``request``."""
        with self._reading() as read:
            if source:
                return self._start_where(read, "source = ? AND kind = 'next'", source)
            where, value = ("session = ?", target) if target else ("request = ?", request)
            return self._start_where(read, where, value)

    def start(self, token: str) -> Start | None:
        with self._reading() as read:
            return self._start_where(read, "token = ?", token)

    @staticmethod
    def _start_where(read: Read, where: str, value: str) -> Start | None:
        """The newest such start."""
        rows = read(f"SELECT * FROM ({_STARTS}) WHERE {where} ORDER BY at DESC LIMIT 1", value)
        return _start(rows[0]) if rows else None

    @staticmethod
    def _append(read: Read, source: str, session: str, now: str) -> list[Statement]:
        ids = _chat_ids(read, [source, session])
        if source not in ids:
            raise Refused("the session to go on from has no chat")
        id, own = ids[source], ids.get(session)
        keys = [
            row[0]
            for row in read(
                "SELECT session_key FROM chat_legs WHERE chat_id = ? ORDER BY position", id
            )
        ]
        if own == id:
            if keys.index(session) == keys.index(source) + 1:
                return []
            raise Refused("the session already has another place in this chat")
        if keys[-1] != source:
            raise Refused("the chat already went on from that session")
        statements = []
        if own is not None:
            # Seen in the agent's files before its start was tied. Its chat's id stays an address.
            if read(
                "SELECT 1 FROM chat_legs WHERE chat_id = ? AND session_key <> ? UNION ALL"
                " SELECT 1 FROM chat_successors WHERE source_session_key = ?",
                own, session, session,
            ):  # fmt: skip
                raise Refused(f"the session belongs to chat {own} already")
            statements = [
                Statement(
                    "DELETE FROM chat_legs WHERE chat_id = ?1 AND session_key = ?2 AND NOT EXISTS"
                    " (SELECT 1 FROM chat_legs WHERE chat_id = ?1 AND session_key <> ?2) AND NOT"
                    " EXISTS (SELECT 1 FROM chat_successors WHERE source_session_key = ?2)",
                    (own, session),
                    1,
                ),
                # An address leads to a chat, never to another address.
                Statement(
                    "UPDATE chat_aliases SET chat_id = ? WHERE chat_id = ?", (id, own), ANY_NUMBER
                ),
                Statement("INSERT INTO chat_aliases VALUES (?, ?)", (own, id), 1),
                Statement("DELETE FROM chats WHERE chat_id = ?", (own,), 1),
            ]
        return [
            *statements,
            Statement(
                "INSERT INTO chat_legs (chat_id, position, session_key, added_at)"
                " SELECT ?1, ?2, ?3, ?4 WHERE (SELECT count(*) FROM chat_legs WHERE chat_id = ?1)"
                " = ?2 AND NOT EXISTS (SELECT 1 FROM chat_legs WHERE session_key = ?3)",
                (id, len(keys), session, now),
                1,
            ),
        ]


class Tie(NamedTuple):
    chat: str
    source: str | None  # the session that the chat goes on from; None: a new chat
    statements: tuple[Statement, ...]


class CoreChats(ChatReads):
    """What the new core asks, over its own ``Saver``, and the statements for its own steps."""

    def __init__(self, saver: Saver) -> None:
        self._saver = saver

    def _reading(self) -> AbstractContextManager[Read]:
        return self._saver.reading()

    def here(self) -> bool:
        """A database made by the core alone has no chats."""
        with self._reading() as read:
            return bool(read("SELECT 1 FROM sqlite_master WHERE name = 'chat_legs'"))

    def present(self, ids: Iterable[str]) -> dict[str, str]:
        """The chat that each id means now."""
        ids = list(ids)
        if not ids or not self.here():
            return {id: id for id in ids}
        with self._reading() as read:
            moved = _leads_to(read, ids)
        return {id: moved.get(id, id) for id in ids}

    def moving_chat(self, token: str) -> str | None:
        """The chat that reserved ``token`` for the session it goes on in."""
        start = self.start(token) if self.here() else None
        if start is None or start.kind is not Kind.NEXT:
            return None
        return self.ids_of([start.source]).get(start.source)

    def hidden_lines(self, session: str) -> list[tuple[int, int]]:
        with self._reading() as read:
            return [
                lines for _, lines in _rows(read, "transcript_rollbacks", json.dumps([session]))
            ]

    def tie(self, session: str, *, token: str | None, new_chat: str) -> Tie:
        """Give a started session its chat. The statements expect exactly what was read here:
        after a ``NotMatched`` or ``NotSaved``, ask again. The token gets its session from the
        web, which sees the same start."""
        now = _text(None)
        with self._reading() as read:
            start = self._start_where(read, "token = ?", token) if token else None
            source = start.source if start and start.kind is Kind.NEXT else None
            ids = _chat_ids(read, [session, *([source] if source else [])])
            if source in ids:
                return Tie(ids[source], source, tuple(self._append(read, source, session, now)))
        if (own := ids.get(session)) is None:
            return Tie(new_chat, None, _new_chat(session, now, new_chat))
        # Seen in the agent's files first, and given an id, which stays.
        address = Statement(
            "INSERT INTO chat_aliases (alias_chat_id, chat_id) SELECT ?1, ?2"
            " WHERE EXISTS (SELECT 1 FROM chats WHERE chat_id = ?2)"
            " AND NOT EXISTS (SELECT 1 FROM chats WHERE chat_id = ?1)",
            (new_chat, own),
            1,
        )
        return Tie(own, None, (address,))


class Chats(ChatReads):
    """One program's way to what is saved about chats. A failed read raises ``NotRead``."""

    def __init__(self, database: Path) -> None:
        """``database`` must already have the tables of ``db.py``."""
        self._saver = Saver(database, (_FORM, _SHOWN_FORM))
        self._members = ChatSnapshot()
        self._members_at: int | None = None
        self._members_lock = threading.Lock()

    def close(self) -> None:
        self._saver.close()

    def _reading(self) -> AbstractContextManager[Read]:
        return self._saver.reading()

    def members(self) -> ChatSnapshot:
        """Which chat every session is in, now. Pages ask this thousands of times, so it is kept
        and only what moved is read again."""
        with self._members_lock:
            before, at = self._members, self._members_at
            try:
                number = self._saver.number()
            except sqlite3.Error as exc:
                raise NotRead(str(exc)) from exc
            if number == at:
                return before
            with self._reading() as read:
                if at is None:
                    legs, ids = _legs(read, None), None
                else:
                    moved, number = self._moved(at, (_BY_CHAT, _BY_MEMBER))
                    keys = json.dumps([row.key for row in moved if row.kind == _BY_MEMBER])
                    ids = {row.key for row in moved if row.kind == _BY_CHAT}
                    ids.update(before.chat_by_session.get(key, "") for key in json.loads(keys))
                    ids.update(_chat_ids(read, json.loads(keys)).values())
                    ids.discard("")
                    legs = _legs(read, ids)
                aliases = dict(read("SELECT alias_chat_id, chat_id FROM chat_aliases"))
            self._members_at = number
            if ids is not None:
                if aliases == before.aliases and all(
                    legs.get(id, ()) == before.legs_by_chat.get(id, ()) for id in ids
                ):
                    return before
                gone = [key for id in ids for key in before.legs_by_chat.get(id, ())]
                chat_of = dict(before.chat_by_session)
                for key in gone:
                    del chat_of[key]
                every = {id: of for id, of in before.legs_by_chat.items() if id not in ids}
                legs, new = every | legs, legs
            else:
                chat_of, new = {}, legs
            chat_of |= {key: id for id, of in new.items() for key in of}
            self._members = ChatSnapshot(legs, chat_of, aliases)
            return self._members

    def _moved(self, number: int, kinds: Sequence[str]) -> tuple[list[Moved], int]:
        try:
            return self._saver.moved_since(number, kinds)
        except sqlite3.Error as exc:
            raise NotRead(str(exc)) from exc

    def moved_since(self, number: int) -> tuple[set[str], int]:
        """The chats that read differently after ``number``, and the number to ask from next.
        Moves of a session that has no chat yet are left out: its chat is told when made. A
        helper that gets another parent is told of with its new one: take it from the old one."""
        moved, reached = self._moved(number, _KINDS)
        by: dict[str, set[str]] = {kind: set() for kind in _KINDS}
        for row in moved:
            by[row.kind].add(row.key)
        found = by[_BY_CHAT] | by["chat_move"]
        sessions = by[_BY_SESSION] | by[_BY_HELPER]
        with self._reading() as read:
            if by[_BY_TOKEN]:
                for pair in read(
                    f"WITH start AS ({_STARTS}) SELECT source, session FROM start"
                    " WHERE token IN (SELECT value FROM json_each(?1)) UNION"
                    " SELECT NULL, session_key FROM json_each(?1) CROSS JOIN session_tokens"
                    " ON token = value",
                    json.dumps(list(by[_BY_TOKEN])),
                ):
                    sessions.update(key for key in pair if key)
            if family := by[_BY_HELPER] | by[_BY_MEMBER]:
                parents = read(
                    "SELECT DISTINCT parent_session_id FROM json_each(?) CROSS JOIN"
                    " delegated_sessions ON session_key = value"
                    " WHERE parent_session_id IS NOT NULL",
                    json.dumps(list(family)),
                )
                found.update(_parents(read, [row[0] for row in parents]).values())
            if members := by[_BY_MEMBER]:
                # Their helpers name them by the whole key or by the part after the account.
                names = members | {key.rpartition(":")[2] for key in members}
                helpers = read(
                    "SELECT session_key FROM delegated_sessions"
                    " WHERE parent_session_id IN (SELECT value FROM json_each(?))",
                    json.dumps(list(names)),
                )
                sessions.update(row[0] for row in helpers)
            found.update(_chat_ids(read, sessions).values())
            joined = _leads_to(read, found)
        return {joined.get(id, id) for id in found}, reached

    # Saving sessions

    def saw(
        self, seen: Sequence[Seen], *, at: datetime | None = None, also: Sequence[Statement] = ()
    ) -> dict[str, str]:
        """Keep what the agents' files show of these sessions, give each one without a chat a
        chat of its own, and return their chat ids."""
        now = _text(at)
        upserts = [
            Statement(
                "INSERT INTO sessions_seen (session_key, account_key, title, cwd, kind,"
                " first_seen, last_seen) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)"
                " ON CONFLICT (session_key) DO UPDATE SET title = excluded.title,"
                " cwd = excluded.cwd, kind = excluded.kind, last_seen = excluded.last_seen",
                (*row, now),
                1,
            )
            for row in seen
        ]

        def decide(read: Read) -> list[Statement]:
            known = _chat_ids(read, [row.session for row in seen])
            new = dict.fromkeys(row.session for row in seen if row.session not in known)
            return [sql for session in new for sql in _new_chat(session, now)] + upserts

        self._decide_and_save(decide, also)
        return self.ids_of(row.session for row in seen)

    def own_chat(self, session: str) -> str:
        """Give a session that has no chat one of its own. Returns its chat id."""
        self._decide_and_save(
            lambda read: [] if _chat_ids(read, [session]) else [*_new_chat(session, _text(None))],
            (),
        )
        return self.ids_of([session])[session]

    def tie(self, token: str, session: str, *, also: Sequence[Statement] = ()) -> str:
        """``session`` turned out to be the one started with this secret name. It becomes the
        next session of its chat when it was started as one. Returns its chat id."""

        def decide(read: Read) -> list[Statement]:
            now = _text(None)
            tie = Statement(
                "INSERT INTO session_tokens (token, session_key, created_at) VALUES (?, ?, ?)"
                " ON CONFLICT (token) DO UPDATE SET session_key = excluded.session_key",
                (token, session, now),
                1,
            )
            start = self._start_where(read, "token = ?", token)
            if start is None or start.kind is not Kind.NEXT:
                return [tie] if _chat_ids(read, [session]) else [tie, *_new_chat(session, now)]
            if start.session == session:
                return [tie]
            if start.session is not None:
                raise Refused("this start already has another session")
            settle = Statement(
                "UPDATE chat_successors SET target_session_key = ?, linked_at = ?"
                " WHERE token = ? AND target_session_key IS NULL",
                (session, now, token),
                1,
            )
            return [tie, *self._append(read, start.source, session, now), settle]

        self._decide_and_save(decide, also)
        return self.ids_of([session])[session]

    def add_session(self, source: str, session: str, *, also: Sequence[Statement] = ()) -> str:
        """``session`` carries on the chat of ``source``, its newest session. Returns the
        chat id. Repeating it changes nothing."""
        self._decide_and_save(lambda read: self._append(read, source, session, _text(None)), also)
        return self.ids_of([source])[source]

    def helper(self, session: str, parent: str | None, *, also: Sequence[Statement] = ()) -> None:
        """``session`` was started by a program, for ``parent`` when that is known. A known
        parent is not forgotten."""
        self._save(
            Statement(
                "INSERT INTO delegated_sessions (session_key, created_at, parent_session_id)"
                " VALUES (?, ?, ?) ON CONFLICT (session_key) DO UPDATE SET parent_session_id ="
                " excluded.parent_session_id WHERE excluded.parent_session_id IS NOT NULL",
                (session, _text(None), parent),
                ANY_NUMBER,
            ),
            also=also,
        )

    # Starts. A new session may be asked of an agent program only by the caller for whom
    # ``hand_over`` answers True.

    def claim(
        self,
        kind: Kind,
        token: str,
        source: str,
        *,
        line: int | None = None,
        cut: str | None = None,
        request: str | None = None,
        instead_of: str | None = None,
        also: Sequence[Statement] = (),
    ) -> Claimed:
        """Reserve a start before anything is asked of an agent program, or get the one that
        already stands: for the same ``request``, for the same source's next session, or a side
        chat other than ``instead_of``, the one the caller knew of. A continuation or a next
        session has its token as its request; the other two are cut after a ``line``."""
        if (line is None) == (kind in (Kind.SIDE, Kind.CUT)):
            raise ValueError(
                f"a start of the kind {kind} {'needs' if line is None else 'has no'} line"
            )
        now = _text(None)
        state = Statement(
            "INSERT INTO continued_chat_starts (token, source_session_key, state, reserved_at)"
            " SELECT ?1, ?2, 'reserved', ?3 WHERE NOT EXISTS"
            f" (SELECT 1 FROM ({_STARTS}) WHERE token = ?1 AND ?4)",
            # The other kinds have their own row by now, which has been checked.
            (token, source, now, kind is Kind.CONTINUATION),
            1,
        )
        if kind is Kind.CONTINUATION:
            statements = [state]
        elif kind is Kind.NEXT:
            statements = [
                Statement(
                    "INSERT INTO chat_successors (source_session_key, token, reserved_at)"
                    " SELECT ?1, ?2, ?3 WHERE NOT EXISTS (SELECT 1 FROM chat_successors WHERE"
                    f" source_session_key = ?1) AND NOT EXISTS (SELECT 1 FROM ({_STARTS}) WHERE"
                    " token = ?2) AND ?1 = (SELECT session_key FROM chat_legs WHERE chat_id ="
                    " (SELECT chat_id FROM chat_legs WHERE session_key = ?1)"
                    " ORDER BY position DESC LIMIT 1)",
                    (source, token, now),
                    1,
                ),
                state,
            ]
        else:
            side = kind is Kind.SIDE
            statements = [
                Statement(
                    "INSERT INTO chat_forks (source_session_key, token, source_seq, action_id,"
                    " reserved_at, kind, cut_ref, seen_session_key, seen_seq)"
                    " SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9 WHERE NOT EXISTS"
                    f" (SELECT 1 FROM ({_STARTS}) WHERE token = ?2 OR request = ?4)"
                    " AND (?6 IS NULL OR ?10 IS (SELECT token FROM chat_forks WHERE kind = 'side'"
                    f" AND source_session_key IN {_SAME_CHAT}"
                    " ORDER BY reserved_at DESC, rowid DESC LIMIT 1))",
                    (source, token, line, request, now, "side" if side else None, cut,
                     source if side else None, line if side else None, instead_of),
                    1,
                ),
                state,
            ]  # fmt: skip
        try:
            self._save(*statements, also=also)
            new = True
        except NotMatched as exc:
            if exc.index >= len(statements):
                raise
            new = False
        with self._reading() as read:
            start = self._start_where(read, "token = ?", token)
            if start is None and request is not None:
                start = self._start_where(read, "request = ?", request)
            if start is None and kind is Kind.NEXT:
                start = self._start_where(read, "source = ? AND kind = 'next'", source)
            if start is None and kind is Kind.SIDE:
                start = self._start_where(read, f"kind = 'side' AND source IN {_SAME_CHAT}", source)
        if start is None or start.kind is not kind:
            raise Refused("the chat already went on from that session, or the token is in use")
        return Claimed(start, new)

    def hand_over(self, token: str, *, also: Sequence[Statement] = ()) -> bool:
        """The last thing before the agent program is asked. True for one caller only."""
        return self._matched(self.hand_over_statement(token), also=also)

    @staticmethod
    def hand_over_statement(token: str, *, newest_run: tuple[str, str] | None = None) -> Statement:
        """For the core to take the reservation and save the start in the same step."""
        guard = (
            " AND COALESCE((SELECT run_id FROM delivery_routes WHERE work_id = ?"
            " ORDER BY decided_at DESC, rowid DESC LIMIT 1) = ?, 1)"
            if newest_run
            else ""
        )
        return Statement(
            "UPDATE continued_chat_starts SET state = 'dispatched'"
            " WHERE token = ? AND state = 'reserved'" + guard,
            (token, *(newest_run or ())),
            1,
        )

    def let_go(
        self, token: str, *, handed_over: bool = True, also: Sequence[Statement] = ()
    ) -> None:
        """Forget a start of which it is certain that it never reached the agent program. One
        that has its session stays, and without ``handed_over`` one that some program was
        allowed to ask for."""
        untied = "token = ?1 AND NOT EXISTS (SELECT 1 FROM session_tokens WHERE token = ?1)"
        if not handed_over:
            untied += (
                " AND NOT EXISTS (SELECT 1 FROM continued_chat_starts WHERE token = ?1"
                " AND state = 'dispatched')"
            )
        self._save(
            Statement(f"DELETE FROM chat_forks WHERE {untied}", (token,), ANY_NUMBER),
            Statement(
                f"DELETE FROM chat_successors WHERE {untied} AND target_session_key IS NULL",
                (token,),
                ANY_NUMBER,
            ),
            Statement(f"DELETE FROM continued_chat_starts WHERE {untied}", (token,), ANY_NUMBER),
            also=also,
        )

    def heard(self, token: str, session: str, line: int, *, also: Sequence[Statement] = ()) -> None:
        """How far the side chat has been told of its main chat."""
        self._save(
            Statement(
                "UPDATE chat_forks SET seen_session_key = ?, seen_seq = ? WHERE token = ?",
                (session, line, token),
                1,
            ),
            also=also,
        )

    # Saving facts

    def name(
        self,
        session: str,
        title: str,
        by: By,
        *,
        evidence: str = "",
        at: datetime | None = None,
        also: Sequence[Statement] = (),
    ) -> bool:
        """Name the chat of ``session``. False when the person's own name stands in the way."""
        return self._matched(
            Statement(
                "INSERT INTO generated_titles (session_key, title, source, evidence_signature,"
                f" updated_at) SELECT ?1, ?3, ?2, ?4, ?5 WHERE {_MAY_NAME}"
                " ON CONFLICT (session_key) DO UPDATE SET title = excluded.title, source ="
                " excluded.source, evidence_signature = excluded.evidence_signature,"
                " updated_at = excluded.updated_at",
                (session, by, title, evidence, _text(at)),
                1,
            ),
            _clear("generated_titles", session, but_own=True),
            also=also,
        )

    def clear_name(self, session: str, by: By, *, also: Sequence[Statement] = ()) -> bool:
        """Take the chat's name away. False when there was none, or only the person may."""
        return self._matched(
            Statement(
                f"DELETE FROM generated_titles WHERE session_key IN {_SAME_CHAT} AND {_MAY_NAME}",
                (session, by),
                AT_LEAST_ONE,
            ),
            also=also,
        )

    def add_links(
        self,
        session: str,
        pull_requests: Iterable[tuple[str, int, str]] = (),
        issues: Iterable[tuple[str, int]] = (),
        *,
        guessed: bool = False,
        also: Sequence[Statement] = (),
    ) -> None:
        """Register links for the chat of ``session``. A pull request comes with its Work, or
        with ""; a ``guessed`` Work never replaces one that is known."""
        self._save(*_add_links(session, pull_requests, issues, guessed=guessed), also=also)

    def replace_links(
        self,
        session: str,
        *,
        pull_requests: Sequence[tuple[str, int, str]] | None = None,
        issues: Sequence[tuple[str, int]] | None = None,
        guessed: bool = False,
        also: Sequence[Statement] = (),
    ) -> None:
        """Make these the chat's whole list. A list that is None is left alone."""
        statements = [
            _drop_links(table, session, rows, "NOT IN")
            for table, rows in (
                ("session_pull_requests", pull_requests),
                ("session_issues", issues),
            )
            if rows is not None
        ]
        added = _add_links(session, pull_requests or (), issues or (), guessed=guessed)
        self._save(*statements, *added, also=also)

    def remove_links(
        self,
        session: str,
        pull_requests: Sequence[tuple[str, int]] = (),
        issues: Sequence[tuple[str, int]] = (),
        *,
        also: Sequence[Statement] = (),
    ) -> None:
        self._save(
            _drop_links("session_pull_requests", session, pull_requests, "IN"),
            _drop_links("session_issues", session, issues, "IN"),
            also=also,
        )

    def report(
        self,
        session: str,
        state: str,
        detail: str = "",
        *,
        at: datetime | None = None,
        also: Sequence[Statement] = (),
    ) -> None:
        """The agent says ``waiting`` or ``finished``. It replaces the chat's earlier report."""
        if state not in ("waiting", "finished"):
            raise ValueError(f"no such report: {state!r}")
        self._save(
            Statement(
                "INSERT INTO session_attention_reports (session_key, state, detail, updated_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT (session_key) DO UPDATE SET state ="
                " excluded.state, detail = excluded.detail, updated_at = excluded.updated_at",
                (session, state, detail, _text(at)),
                1,
            ),
            _clear("session_attention_reports", session, but_own=True),
            also=also,
        )

    def clear_report(
        self, session: str, *, until: datetime | None = None, also: Sequence[Statement] = ()
    ) -> bool:
        """``until`` is the time of the report the caller read; a newer one stays."""
        clear = _clear("session_attention_reports", session, until=("updated_at", until))
        return self._matched(clear, also=also)

    def ask(self, question: Question, *, also: Sequence[Statement] = ()) -> None:
        """Keep a question as it is seen now, in place of its session's earlier one."""
        q = question
        self._save(
            Statement(
                "INSERT INTO session_open_questions (session_key, question, source, asked_at,"
                " asked_seq, observed_seq, observed_session_key, answered_seq,"
                " answered_session_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (session_key) DO UPDATE SET question = excluded.question,"
                " source = excluded.source, asked_at = excluded.asked_at,"
                " asked_seq = excluded.asked_seq, observed_seq = excluded.observed_seq,"
                " observed_session_key = excluded.observed_session_key,"
                " answered_seq = excluded.answered_seq,"
                " answered_session_key = excluded.answered_session_key",
                (q.session, q.text, q.source, _text(q.asked_at), q.asked_line, q.seen_line,
                 q.seen_session, q.answered_line, q.answered_session),
                1,
            ),
            also=also,
        )  # fmt: skip

    def clear_question(
        self, session: str, *, until: datetime | None = None, also: Sequence[Statement] = ()
    ) -> bool:
        """``until`` is when the question the caller read was asked; a newer one stays."""
        clear = _clear("session_open_questions", session, until=("asked_at", until))
        return self._matched(clear, also=also)

    def opened(
        self, session: str, *, at: datetime | None = None, also: Sequence[Statement] = ()
    ) -> None:
        """The person opened the chat, which is also its read mark. It never goes back."""
        self._save(
            Statement(
                "INSERT INTO session_last_opened (session_key, opened_at) VALUES (?, ?)"
                " ON CONFLICT (session_key) DO UPDATE SET opened_at = excluded.opened_at"
                " WHERE excluded.opened_at > opened_at",
                (session, _text(at)),
                ANY_NUMBER,
            ),
            also=also,
        )

    def person_wrote(
        self, id: str, *, at: datetime | None = None, also: Sequence[Statement] = ()
    ) -> None:
        """The person's own message to the chat was accepted. It never goes back."""
        self._save(
            Statement(
                "INSERT INTO chat_person_messages (chat_id, at) SELECT coalesce((SELECT chat_id"
                " FROM chat_aliases WHERE alias_chat_id = ?1), ?1), ?2 WHERE true"
                " ON CONFLICT (chat_id) DO UPDATE SET at = excluded.at WHERE excluded.at > at",
                (id, _text(at)),
                ANY_NUMBER,
            ),
            also=also,
        )

    def hide_lines(
        self, session: str, first: int, last: int, *, also: Sequence[Statement] = ()
    ) -> None:
        self._save(
            Statement(
                "INSERT INTO transcript_rollbacks (session_key, first_seq, last_seq,"
                " rolled_back_at) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (session, first, last, _text(None)),
                ANY_NUMBER,
            ),
            also=also,
        )

    def _save(self, *own: Statement, also: Sequence[Statement]) -> tuple[int, ...]:
        return self._saver.save(Step((*own, *also)))

    def _matched(self, *own: Statement, also: Sequence[Statement]) -> bool:
        """Whether the first statement found something to change. If not, nothing is saved, the
        caller's own statements neither. One of those not matching is an error all the same."""
        try:
            self._save(*own, also=also)
            return True
        except NotMatched as exc:
            if exc.index:
                raise
            return False

    def _decide_and_save(
        self, decide: Callable[[Read], list[Statement]], also: Sequence[Statement]
    ) -> None:
        """Save what ``decide`` makes of the records, again when they changed in between."""
        for left in reversed(range(_TRIES)):
            with self._reading() as read:
                own = decide(read)
            try:
                self._save(*own, also=also)
                return
            except NotMatched as exc:
                if exc.index >= len(own) or not left:
                    raise


# Whether ?2 may change the name of the chat of session ?1: a name the person gave is theirs.
_MAY_NAME = (
    f"(?2 = '{By.PERSON}' OR NOT EXISTS (SELECT 1 FROM generated_titles WHERE source ="
    f" '{By.PERSON}' AND session_key IN {_SAME_CHAT}))"
)


def _clear(
    table: str,
    session: str,
    *,
    but_own: bool = False,
    until: tuple[str, datetime | None] = ("", None),
) -> Statement:
    """Take the fact from all sessions of the chat, or from all others than ``session``; with
    ``until``, a column and a time, only what is no newer."""
    which = " AND session_key <> ?1" if but_own else ""
    values: tuple[Value, ...] = (session,)
    column, time = until
    if time is not None:
        which += f" AND {column} <= ?2"
        values += (_text(time),)
    return Statement(
        f"DELETE FROM {table} WHERE session_key IN {_SAME_CHAT}{which}",
        values,
        ANY_NUMBER if but_own else AT_LEAST_ONE,
    )


def _add_links(
    session: str,
    pull_requests: Iterable[tuple[str, int, str]],
    issues: Iterable[tuple[str, int]],
    *,
    guessed: bool,
) -> list[Statement]:
    now = _text(None)
    new = (
        "WHERE NOT EXISTS (SELECT 1 FROM {table} WHERE lower(repository) = lower(?2)"
        f" AND number = ?3 AND session_key IN {_SAME_CHAT})"
    )
    statements = []
    for repository, number, work in pull_requests:
        values: tuple[Value, ...] = (session, repository, number, now, work)
        statements += [
            Statement(
                "INSERT INTO session_pull_requests (session_key, repository, number, added_at,"
                f" work_id) SELECT ?1, ?2, ?3, ?4, ?5 {new.format(table='session_pull_requests')}",
                values,
                ANY_NUMBER,
            ),
            Statement(
                "UPDATE session_pull_requests SET work_id = ?4 WHERE lower(repository) = lower(?2)"
                f" AND number = ?3 AND session_key IN {_SAME_CHAT} AND ?4 <> '' AND work_id <> ?4"
                " AND (NOT ?5 OR NOT EXISTS (SELECT 1 FROM session_pull_requests WHERE"
                " lower(repository) = lower(?2) AND number = ?3 AND work_id <> ''"
                f" AND session_key IN {_SAME_CHAT}))",
                (session, repository, number, work, guessed),
                ANY_NUMBER,
            ),
        ]
    statements += [
        Statement(
            "INSERT INTO session_issues (session_key, repository, number, added_at)"
            f" SELECT ?1, ?2, ?3, ?4 {new.format(table='session_issues')}",
            (session, repository, number, now),
            ANY_NUMBER,
        )
        for repository, number in issues
    ]
    return statements


def _drop_links(table: str, session: str, links: Sequence[tuple], which: str) -> Statement:
    named = json.dumps([f"{repository.lower()}#{number}" for repository, number, *_ in links])
    return Statement(
        f"DELETE FROM {table} WHERE session_key IN {_SAME_CHAT} AND"
        f" lower(repository) || '#' || number {which} (SELECT value FROM json_each(?2))",
        (session, named),
        ANY_NUMBER,
    )
