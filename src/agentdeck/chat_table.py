"""The recent chats and those it is told to ``keep``, in the page program's memory (#6719).

A ``ChatTable`` puts together what ``chats`` has saved, what ``reading`` finds in the agents'
files, and the word ``chat_state`` gives. It can be thrown away at any time.

Pages draw from ``listing`` and ``one``, which never wait: a finished picture is swapped in
whole after each change. Both give a ``mark`` that covers everything they give. An open page
keeps its mark and draws itself again when it differs. ``turned`` tells when to compare.

Only the chats that moved and their parents are worked out again, never the whole picture.
It saves nothing. A file whose session has no chat yet shows when the records have one.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from collections.abc import Collection, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path

from .chat_state import (
    Asked,
    End,
    FileSays,
    NoCore,
    State,
    Turn,
    Word,
    Work,
    down_the_family,
    judge,
)
from .chats import Chat, Chats
from .core_says import CoreRecords, Said
from .reading import Conversation, CouldNotRead, Reading
from .reading.facts import Talk, first_line
from .saving import NotRead, SaveError, rings

log = logging.getLogger(__name__)

RECENT = timedelta(days=7)  # since its file was last written
NEWEST = 200  # of each account, however old
USED = timedelta(hours=1)  # since the person opened or wrote to it, or it was made
TIDY = timedelta(minutes=5)
RETRY_S = 5.0
AT_ONCE = 10  # old chats read in one go: a change of another chat waits for no more
_LAST = 2**62  # above every number of a move


@dataclass(frozen=True)
class Row:
    """One chat as pages show it. What only a Work knows is not here."""

    chat: Chat
    state: State
    at: datetime  # of its own newest line; lists are in this order
    title: str | None
    parent: str | None  # whose helper it is
    is_helper: bool  # also when nobody knows whose
    helpers: tuple[str, ...]  # newest first
    folder: str | None
    talk: Talk | None  # the newest message each way
    earlier: Mapping[str, State]  # each session that the chat has left, by its own file alone
    number: int = 0  # another one when anything a page can show has changed
    state_number: int = 0  # the same, of what it or an earlier session does

    def shown(self) -> Row:
        """Without what may change unseen: a sign of life counts to the minute."""
        talk = self.talk and replace(self.talk, at=_minute(self.talk.at))
        earlier = {key: _shown(state) for key, state in self.earlier.items()}
        return replace(
            self,
            number=0,
            state_number=0,
            at=_minute(self.at),
            state=_shown(self.state),
            talk=talk,
            earlier=earlier,
        )

    @property
    def until(self) -> datetime | None:
        """When it must be worked out again, though nothing has moved."""
        states = (self.state, *self.earlier.values())
        return min((state.until for state in states if state.until), default=None)


@dataclass(frozen=True)
class Listing:
    rows: tuple[Row, ...]
    total: int  # also those left out
    mark: str
    old_since: datetime | None  # the records can not be read since then; None: all is well


@dataclass(frozen=True)
class One:
    row: Row
    parent: Row | None
    helpers: tuple[Row, ...]
    mark: str
    old_since: datetime | None


@dataclass(frozen=True)
class _Picture:
    rows: Mapping[str, Row] = field(default_factory=dict)
    order: tuple[str, ...] = ()
    addresses: Mapping[str, str] = field(default_factory=dict)
    old_since: datetime | None = None


class ChatTable:
    """``readings`` by account key; make them with ``recent=RECENT`` and ``newest=NEWEST``.

    ``core`` when the new core is the chosen one: today's says nothing here. ``follow`` runs
    for as long as the program does. Nothing is known before ``ready``."""

    def __init__(
        self,
        database: Path,
        readings: Mapping[str, Reading],
        core: CoreRecords | None = None,
    ) -> None:
        self._database, self._readings, self._core = database, dict(readings), core
        self._chats = Chats(database)
        self._taking = threading.Lock()  # one change of what follows at a time
        self._place: int | None = None  # how far the moves have been taken in
        self._held: dict[str, Chat] = {}
        self._chat_of: dict[str, str] = {}  # by session
        self._parent_of: dict[str, str | None] = {}
        self._helpers: dict[str, set[str]] = {}
        self._inside: dict[str, set[str]] = {}  # helpers' files without a chat, by its session
        self._recent: set[str] = set()  # sessions
        self._kept: Collection[str] = frozenset()  # sessions, by ``keep``
        self._tidy_at: datetime | None = None
        self._opened: dict[str, datetime] = {}  # by ``open``
        self._to_look: set[str] = set()  # sessions and chats still to do: emptied when a
        self._to_judge: set[str] = set()  # change is in, so a failed one is made again
        self._numbers = 0
        self._run = uuid.uuid4().hex[:8]  # the numbers of another start are not comparable
        self._picture = _Picture()
        self._heard: set[str] = set()  # sessions whose files have moved
        self._woken = asyncio.Event()
        self._turned = asyncio.Event()
        self.ready = asyncio.Event()

    def close(self) -> None:
        self._chats.close()
        if self._core:
            self._core.close()

    # What pages read

    def state_numbers(self) -> dict[str, int]:
        """Of every chat at hand; another number when what it is doing has changed."""
        return {id: row.state_number for id, row in self._picture.rows.items()}

    @property
    def old_since(self) -> datetime | None:
        return self._picture.old_since

    def told(self) -> tuple[Mapping[str, Row], Mapping[str, str]]:
        """Every chat at hand, and the old addresses: for the program that serves the pages."""
        return self._picture.rows, self._picture.addresses

    def listing(self, newest: int | None = None) -> Listing:
        """The recent chats and those it is told to ``keep``, newest first. Not helpers, nor an
        agent's run that nobody started or opened here, once it is over: a program runs hundreds
        of those in a day."""
        now = self._picture
        rows, total = tuple(now.rows[id] for id in now.order[:newest]), len(now.order)
        return Listing(rows, total, f"{self._mark(now, rows)}/{total}", now.old_since)

    def one(self, id: str) -> One | None:
        """A chat by its id or an old address, with its family. ``None``: not at hand; ``open``
        tells whether there is one."""
        now = self._picture
        if (row := now.rows.get(now.addresses.get(id, id))) is None:
            return None
        parent = now.rows.get(row.parent or "")
        helpers = tuple(now.rows[helper] for helper in row.helpers)
        return One(row, parent, helpers, self._mark(now, (row, parent, *helpers)), now.old_since)

    def state_of(self, id: str, earlier: str | None = None) -> tuple[State | None, datetime | None]:
        """Only what the chat is doing, or did in a session that it has left, and since when that
        is old. A pass asks it of every session, so it leaves the family and the mark alone
        (#6885)."""
        now = self._picture
        row = now.rows.get(now.addresses.get(id, id))
        state = row and (row.earlier.get(earlier) if earlier else row.state)
        return state, now.old_since

    async def open(self, id: str) -> One | None:
        """The same, and a chat that is not at hand is read first. ``None``: there is none.
        When the records cannot be read, a chat at hand is given as it was, marked old."""
        try:
            await asyncio.to_thread(self._take, set(), opened=id)
        except (NotRead, SaveError):
            if self.one(id) is None:
                raise  # not known whether there is one
        finally:
            self._turn()
        return self.one(id)

    async def keep(self, sessions: Collection[str]) -> None:
        """The chats of these are at hand however old, until the next call. Reads what is
        missing, a few at a time."""
        self._kept = sessions
        ids = await asyncio.to_thread(self._chats.ids_of, set(sessions) - self._chat_of.keys())
        missing = sorted(set(ids.values()))
        for at in range(0, len(missing), AT_ONCE):
            try:
                await asyncio.to_thread(self._take, set(), kept=missing[at : at + AT_ONCE])
            finally:
                self._turn()  # also when it failed: the picture is then marked old

    @property
    def turned(self) -> asyncio.Event:
        """Set at the next change. Take it before comparing a mark, so that none is missed."""
        return self._turned

    def _mark(self, now: _Picture, rows: Iterable[Row | None]) -> str:
        numbers = ".".join(str(row.number) if row else "-" for row in rows)
        return f"{self._run}:{'old' if now.old_since else ''}:{numbers}"

    # Following

    async def read_apart(self) -> None:
        """Before ``follow``: accounts never read before are read outside this program."""
        async with asyncio.TaskGroup() as tasks:
            for reading in self._readings.values():
                tasks.create_task(reading.read_apart())

    async def follow(self) -> None:
        first = {account: asyncio.Event() for account in self._readings}
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._hear_records())
            for account, reading in self._readings.items():
                tasks.create_task(self._hear_files(account, reading, first[account]))
            for event in first.values():
                await event.wait()
            while True:
                self._woken.clear()
                heard, self._heard = self._heard, set()
                try:
                    await asyncio.to_thread(self._take, heard)
                    wait = self._until_due()
                except (NotRead, SaveError):
                    log.warning("the chat table keeps its last picture", exc_info=True)
                    wait = RETRY_S
                else:
                    self.ready.set()
                self._turn()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._woken.wait(), wait)

    async def _hear_records(self) -> None:
        async for _ in rings(self._database):
            self._woken.set()

    async def _hear_files(self, account: str, reading: Reading, first: asyncio.Event) -> None:
        async for ids in reading.follow():
            self._heard.update(f"{account}:{id}" for id in ids)
            first.set()
            self._woken.set()

    def _until_due(self) -> float | None:
        """Seconds to the moment when the next state stops holding."""
        due = min((r.until for r in self._picture.rows.values() if r.until), default=None)
        return due and max(0.0, (due - datetime.now(UTC)).total_seconds())

    def _turn(self) -> None:
        turned, self._turned = self._turned, asyncio.Event()
        turned.set()

    # Taking changes in; in a thread

    def _take(self, files: set[str], opened: str | None = None, kept: Iterable[str] = ()) -> None:
        """Take in what has moved since the last time, in the records and in ``files``."""
        with self._taking:
            now = datetime.now(UTC)
            try:
                self._to_look |= files
                self._take_in(opened, kept, now)
            except (NotRead, SaveError):
                self._picture = replace(self._picture, old_since=self._picture.old_since or now)
                raise

    def _take_in(self, opened: str | None, kept: Iterable[str], now: datetime) -> None:
        moved, reached = self._chats.moved_since(_LAST if self._place is None else self._place)
        new = {*moved, *kept}
        if opened and (found := self._chats.chats([opened])):
            self._opened[found[opened].id] = now
            self._to_judge.add(found[opened].id)
            new.add(opened)
        if tidy := self._tidy_at is None or now >= self._tidy_at:
            recent = self._recent_files(now)
            self._to_look |= recent - self._recent
            self._recent = recent
            new |= self._chats.used_since(now - USED) - self._held.keys()
        for key in self._to_look:
            if (file := self._file(key)) and file.written_at > now - RECENT:
                self._recent.add(key)

        look = self._to_look & (self._recent | self._chat_of.keys())
        ids = self._chats.ids_of(look - self._chat_of.keys())
        self._note_inside(look - self._chat_of.keys() - ids.keys())
        read = self._chats.chats(new | (set(ids.values()) - self._held.keys()))
        for id in moved - {chat.id for chat in read.values()}:
            self._forget(id)
        for chat in read.values():
            if self._is_own(chat, now) or {chat.id, *chat.addresses} & self._held.keys():
                self._hold(chat)
        self._to_judge |= {self._chat_of[key] for key in look if key in self._chat_of}
        self._bring_families(now)
        if tidy:
            self._let_go(now)

        if self._core and self._place is not None:
            told, all_of_them = self._core.moved_since(self._place)
            self._to_judge |= {self._picture.addresses.get(id, id) for id in told}
            self._to_judge |= self._held.keys() if all_of_them else set()
        due = (id for id, row in self._picture.rows.items() if _is_due(row, now))
        self._to_judge.update(due)
        self._picture = self._judge(now)
        self._to_look, self._to_judge, self._place = set(), set(), reached
        if tidy:
            self._tidy_at = now + TIDY

    def _file(self, session: str) -> Conversation | None:
        account, _, id = session.rpartition(":")
        reading = self._readings.get(account)
        found = reading.conversation(id) if reading else None
        return None if found is None or found.gone else found

    def _recent_files(self, now: datetime) -> set[str]:
        recent = set()
        for account, reading in self._readings.items():
            found = [one for one in reading.conversations().values() if not one.gone]
            chats = filter(_is_chat, sorted(found, key=lambda one: one.written_at, reverse=True))
            fresh = [one for one in found if one.written_at > now - RECENT]
            recent |= {f"{account}:{one.id}" for one in (*islice(chats, NEWEST), *fresh)}
        return recent

    def _note_inside(self, sessions: Iterable[str]) -> None:
        """Helpers that are no chats of their own work for the chat that has them."""
        for key in sessions:
            if (file := self._file(key)) and file.parent_id:
                parent = f"{key.rpartition(':')[0]}:{file.parent_id}"
                self._inside.setdefault(parent, set()).add(key)
                if parent in self._chat_of:
                    self._to_judge.add(self._chat_of[parent])

    def _is_own(self, chat: Chat, now: datetime) -> bool:
        """Whether it is recent by itself, and not only as somebody's family."""
        used = (chat.created_at, chat.opened_at, chat.person_wrote_at, self._opened.get(chat.id))
        return any(at and at > now - USED for at in used) or any(
            session.key in self._recent or session.key in self._kept for session in chat.sessions
        )

    def _hold(self, chat: Chat) -> None:
        for old in chat.addresses:
            self._forget(old)
        before = self._held.get(chat.id)
        for session in before.sessions if before else ():
            self._chat_of.pop(session.key, None)
        self._held[chat.id] = chat
        self._chat_of |= {session.key: chat.id for session in chat.sessions}
        self._to_judge.add(chat.id)
        hidden = before.hidden if before else {}
        for session in chat.sessions:
            account, _, id = session.key.rpartition(":")
            lines = chat.hidden.get(session.key, ())
            if lines != hidden.get(session.key, ()) and account in self._readings:
                self._readings[account].hide(id, lines)
        read = [bool((file := self._file(s.key)) and file.facts) for s in chat.sessions]
        # The present session always: an earlier one that was read tells nothing of it.
        for session in chat.sessions if not any(read) else chat.sessions[-1:] * (not read[-1]):
            if self._file(session.key):
                account, _, id = session.key.rpartition(":")
                with suppress(CouldNotRead):  # it then stays not known
                    self._readings[account].open(id)

    def _forget(self, id: str) -> None:
        if (chat := self._held.pop(id, None)) is None:
            return
        for session in chat.sessions:
            if self._chat_of.get(session.key) == id:
                del self._chat_of[session.key]
        self._set_parent(id, None)
        self._to_judge |= self._helpers.get(id, set())

    def _set_parent(self, id: str, parent: str | None) -> None:
        before = self._parent_of.pop(id, None)
        if before:
            self._helpers.get(before, set()).discard(id)
        if parent:
            self._parent_of[id] = parent
            self._helpers.setdefault(parent, set()).add(id)
        if parent != before:
            self._to_judge |= {one for one in (before, parent) if one}

    def _bring_families(self, now: datetime) -> None:
        """All above a chat that is at hand, and the helpers of one that is recent itself."""
        level = {id for id in self._to_judge if id in self._held}
        helpers = {
            helper
            for id in level
            if self._is_own(self._held[id], now)
            for helper in self._held[id].helpers
        }
        for chat in self._chats.chats(helpers - self._held.keys()).values():
            self._hold(chat)
            level.add(chat.id)
        while level:
            parents = self._parents(level)
            for id in level:
                self._set_parent(id, parents.get(id))
            read = self._chats.chats(set(parents.values()) - self._held.keys())
            for chat in read.values():
                self._hold(chat)
            level = {chat.id for chat in read.values()}

    def _parents(self, ids: Iterable[str]) -> dict[str, str]:
        """By the records, else by the helper's own file."""
        found, by_file = {}, {}
        for id in ids:
            chat = self._held[id]
            if isinstance(chat.helper_of, str):
                found[id] = chat.helper_of
            elif (file := self._file(chat.sessions[-1].key)) and file.parent_id:
                by_file[id] = f"{chat.sessions[-1].key.rpartition(':')[0]}:{file.parent_id}"
        chats = self._chats.ids_of(set(by_file.values())) if by_file else {}
        found |= {id: chats[key] for id, key in by_file.items() if key in chats}
        return {id: parent for id, parent in found.items() if parent != id}

    def _let_go(self, now: datetime) -> None:
        """Of the chats that are not recent any more, nor family of one that is."""
        keep = {id for id, chat in self._held.items() if self._is_own(chat, now)}
        keep |= {helper for id in keep for helper in self._helpers.get(id, ())}
        above = keep
        while above := {p for id in above if (p := self._parent_of.get(id))} - keep:
            keep = keep | above
        for id in self._held.keys() - keep:
            self._forget(id)

    def _judge(self, now: datetime) -> _Picture:
        rows = {id: row for id, row in self._picture.rows.items() if id in self._held}
        todo, level = set(), self._to_judge & self._held.keys()
        while level:
            todo |= level
            level = ({self._parent_of.get(id) for id in level} & self._held.keys()) - todo
        said = self._ask_core(todo, now)
        for id, done in down_the_family(sorted(todo), self._parent_of):
            helpers = {helper for helper in self._helpers.get(id, ()) if helper in rows}
            before = rows.get(id)
            row = self._row(
                self._held[id], [rows[h] for h in helpers], done, todo, now, said.get(id), before
            )
            was, now_shown = before and before.shown(), row.shown()
            self._numbers += was != now_shown
            row = replace(
                row,
                number=before.number if was == now_shown else self._numbers,
                state_number=before.state_number
                if was and (was.state, was.earlier) == (now_shown.state, now_shown.earlier)
                else self._numbers,
            )
            rows[id] = row
        order = sorted((r for r in rows.values() if _is_listed(r)), key=lambda r: r.at)
        addresses = {old: id for id, chat in self._held.items() for old in chat.addresses}
        return _Picture(rows, tuple(row.chat.id for row in reversed(order)), addresses)

    def _ask_core(self, ids: set[str], now: datetime) -> dict[str, Said]:
        """By chat, also when the core still has it by an old address."""
        if self._core is None:
            return {}
        chat_of = {old: id for id in ids for old in (*self._held[id].addresses, id)}
        said = self._core.of(chat_of, now)
        return {chat_of[id]: said[id] for id in chat_of if id in said}

    def _row(
        self,
        chat: Chat,
        helpers: list[Row],
        done: tuple[str, ...],
        todo: set[str],
        now: datetime,
        said: Said | None,
        before: Row | None,
    ) -> Row:
        found = {s.key: file for s in chat.sessions if (file := self._file(s.key))}
        # In a loop of parents, one that is not worked out yet does not count.
        works = [h.state.work for h in helpers if h.chat.id in done or h.chat.id not in todo]
        for key in found:
            for inside in self._inside.get(key, ()):
                file = None if inside in self._chat_of else self._file(inside)
                if file and file.facts and file.facts.turn.end is None:
                    works.append(Work(file.facts.turn.opened_at, _life(file)))
        files = {key: file_says(file) for key, file in found.items() if file.facts}
        core, until = said or (NoCore.NOT_ITS, None)
        state = judge(
            chat,
            files,
            core,
            now,
            helpers=[work for work in works if work],
            before=before and before.state,
        )
        if until:
            state = replace(state, until=min(state.until or until, until))
        earlier = {
            s.key: judge(
                # As a chat of its own: neither the core nor a helper speaks for it any more.
                replace(chat, sessions=(s,), reports=(), questions=()),
                {s.key: files[s.key]},
                NoCore.NOT_ITS,
                now,
            )
            for s in chat.sessions[:-1]
            if s.key in files
        }
        speaks = found.get(state.session or "")
        facts = speaks.facts if speaks else None
        last = chat.sessions[-1]
        lives = [life for file in found.values() if (life := _life(file))]
        return Row(
            chat=chat,
            state=state,
            at=max(lives, default=chat.created_at),
            title=chat.title.text
            if chat.title
            else (facts and (facts.title or first_line(facts.first_prompt))) or last.file_title,
            parent=self._parent_of.get(chat.id),
            is_helper=chat.helper_of is not None or not all(map(_is_chat, found.values())),
            helpers=tuple(
                row.chat.id for row in sorted(helpers, key=lambda row: row.at, reverse=True)
            ),
            folder=(facts and facts.folder) or last.folder,
            talk=facts and facts.talk,
            earlier=earlier,
        )


_ENDS = {"finished": End.FINISHED, "stopped": End.STOPPED, "failed": End.FAILED}


def file_says(file: Conversation) -> FileSays:
    """What the state rule needs of a file that has been read whole."""
    facts = file.facts
    turn, asked, message = facts.turn, facts.question, facts.wrote.message
    failure = turn.failure
    end = turn.end and (End.LIMITED if failure and failure.limit else _ENDS[turn.end])
    question = None
    if asked and asked.open:
        question = Asked(asked.asked[0].text if asked.asked else "", asked.asked_at)
    others = [Work(h.started_at, h.life_at) for h in facts.background.helpers if not h.ended]
    others += [Work(c.since, None, command=True) for c in facts.background.commands if not c.ended]
    return FileSays(
        _life(file),
        Turn(turn.opened_at, turn.ended_at, end, failure and failure.until),
        question,
        message and message.at,
        tuple(others),
        file.confirmed,
    )


def _life(file: Conversation) -> datetime | None:
    return file.facts.last.at if file.facts and file.facts.last else None


def _is_chat(file: Conversation) -> bool:
    kind = file.opening.kind if file.opening else None
    return not file.parent_id and kind in (None, "chat")


def _is_listed(row: Row) -> bool:
    chat = row.chat
    ours = len(chat.sessions) > 1 or any(session.started_here for session in chat.sessions)
    goes_on = row.state.word in (Word.ASKS, Word.WORKING)
    return not row.is_helper and bool(ours or chat.title or chat.opened or goes_on)


def _shown(state: State) -> State:
    others = state.others and replace(state.others, life_at=_minute(state.others.life_at))
    return replace(state, life_at=_minute(state.life_at), until=None, others=others)


def _is_due(row: Row, now: datetime) -> bool:
    return row.until is not None and row.until <= now


def _minute(at: datetime | None) -> datetime | None:
    return at and at.replace(second=0, microsecond=0)
