"""What a chat is doing, worked out in one place (#6719).

``judge`` gets what the records, the agent's file and the core say, and the time. It looks up
nothing itself, so every program gets the same answer from the same facts. The order of its
rules is the order in ``.claude/codebase/chat-state.md``, with the scenarios behind them.

An answer that is ``NOT_KNOWN``, or not ``confirmed``, is for showing. It never gives a reason
to start, repeat or tell anything.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum, StrEnum

from .chats import Chat

# How long work counts after its last sign of life, when nothing else confirms it.
QUIET = timedelta(minutes=10)


class Word(StrEnum):
    ASKS = "asks"
    WORKING = "working"
    LIMITED = "limited"
    FAILED = "failed"
    RESTING = "resting"
    NOT_KNOWN = "not known"


class Why(StrEnum):
    QUESTION = "it asked a question"
    REPORT = "it said that it needs the person"
    SENT = "a message was just sent to it"
    TURN = "its turn is open"
    OTHERS = "others work for it"
    LIMIT = "its account reached a usage limit"
    FAILURE = "its last turn failed"
    FINISHED = "its last turn ended"
    STOPPED = "a person stopped it"
    WENT_QUIET = "it went quiet in the middle of a turn"
    NO_TURN = "no turn of it is known"
    NOT_READ = "its file has not been read"
    NO_CORE = "the core cannot be asked"
    LOST = "the core should have it but does not"


class End(StrEnum):
    """How a turn ended."""

    FINISHED = "finished"
    STOPPED = "stopped"
    FAILED = "failed"
    LIMITED = "limited"


class NoCore(Enum):
    """Why there is no record of the core's."""

    NOT_ITS = "the core does not run this chat"
    LOST = "the core should have it but does not"
    UNREAD = "the core's record could not be read"


@dataclass(frozen=True)
class Work:
    """Something that works for a chat. ``sure``: whoever runs it confirms that it still goes
    on, so its silence does not matter."""

    since: datetime | None
    life_at: datetime | None
    sure: bool = False
    command: bool = False  # only commands that an agent left running

    @property
    def until(self) -> datetime | None:
        """When it no longer counts. Without any time there is no sign that it ever ran."""
        life = _newest(self.life_at, self.since)
        return life and life + QUIET


@dataclass(frozen=True)
class Asked:
    text: str
    at: datetime | None


@dataclass(frozen=True)
class Turn:
    """The newest turn. Without ``opened_at`` there has been none, or nobody can tell."""

    opened_at: datetime | None = None
    ended_at: datetime | None = None
    end: End | None = None  # None: not ended
    limit_until: datetime | None = None

    @property
    def open(self) -> bool:
        return self.opened_at is not None and self.end is None


@dataclass(frozen=True)
class FileSays:
    """One session's file. ``confirmed`` is False when it can not be read any more, and this is
    what was last known."""

    life_at: datetime | None = None
    turn: Turn = Turn()
    question: Asked | None = None  # one that holds the turn and has no answer yet
    message_at: datetime | None = None  # when somebody's message last reached the agent
    others: tuple[Work, ...] = ()  # helpers and background commands
    confirmed: bool = True


@dataclass(frozen=True)
class CoreSays:
    """The core's record of a chat it runs. ``session`` None: it names none."""

    session: str | None
    turn: Turn = Turn()
    life_at: datetime | None = None
    question: Asked | None = None
    holds: bool = True  # the question holds the turn; False: the agent may go on without
    others: tuple[Work, ...] = ()
    sent_at: datetime | None = None  # the newest message that has not been taken up


@dataclass(frozen=True)
class State:
    word: Word
    why: Why
    session: str | None  # the one that speaks for the chat
    since: datetime | None = None
    life_at: datetime | None = None
    confirmed: bool = True
    until: datetime | None = None  # work it out again then, though nothing has moved
    turn_open: bool = False  # its own; work by others does not count
    turn_sure: bool = False  # the core confirms that it is open
    others: Work | None = None  # all of what works for it, as one
    command: bool = False  # one it left running has not ended, however quiet
    question: str | None = None  # also when the word is another
    limit_until: datetime | None = None

    @property
    def work(self) -> Work | None:
        """What this chat, as a helper, is to its parent."""
        own = self.word is Word.WORKING and self.why is not Why.OTHERS
        mine = Work(self.since, self.life_at, self.turn_sure) if own else None
        return _together(work for work in (self.others, mine) if work)


def judge(
    chat: Chat,
    files: Mapping[str, FileSays],
    core: CoreSays | NoCore,
    now: datetime,
    *,
    helpers: Iterable[Work] = (),
    jobs: Iterable[Work] = (),
    before: State | None = None,
) -> State:
    """``files`` by session; one that has not been read is left out. ``helpers`` are the helper
    chats' ``State.work``, ``jobs`` its heavy jobs, queued or running. ``before`` is the last
    answer, for when the core's record cannot be read."""
    session = _speaker(chat, files, core)
    if core is NoCore.UNREAD:
        return _without_core(before, session, files, now)
    if core is NoCore.LOST:
        return State(Word.NOT_KNOWN, Why.LOST, session, confirmed=False)
    asked = core if isinstance(core, CoreSays) else CoreSays(session)
    runs = core is asked
    file = files.get(session) if session else None
    told = asked.turn.opened_at is not None or asked.turn.end is not None
    turn = asked.turn if told or file is None else file.turn
    life = _newest(asked.life_at, file and file.life_at, turn.opened_at, turn.ended_at)
    works = [
        work
        for work in (*asked.others, *(file.others if file else ()), *helpers, *jobs)
        if work.sure or (work.until and now < work.until)
    ]
    others = _together(works)
    # A file alone cannot tell an agent that is thinking from one that is gone. The core can.
    turn_until = life + QUIET if turn.open and life and not told else None
    quiet = turn_until is not None and (runs or now >= turn_until)
    held = asked.question if asked.holds else None
    held = held or _question_in(chat, files, session, told)
    question = held or asked.question
    state = State(
        Word.NOT_KNOWN,
        Why.NOT_READ,
        session,
        life_at=_newest(life, others and others.life_at),
        confirmed=file.confirmed if file else runs,
        until=_soonest(
            None if quiet else turn_until, *(work.until for work in works if not work.sure)
        ),
        turn_open=turn.open and not quiet,
        turn_sure=turn.open and told,
        others=others,
        command=any(work.command for work in (*asked.others, *(file.others if file else ()))),
        question=question and question.text,
        limit_until=turn.limit_until,
    )

    def is_(word: Word, why: Why, since: datetime | None, until: datetime | None = None) -> State:
        return replace(state, word=word, why=why, since=since, until=_soonest(state.until, until))

    if asked.sent_at and now < asked.sent_at + QUIET:
        return is_(Word.WORKING, Why.SENT, asked.sent_at, asked.sent_at + QUIET)
    if held:
        return is_(Word.ASKS, Why.QUESTION, held.at)
    if state.turn_open:
        return is_(Word.WORKING, Why.TURN, turn.opened_at)
    if question:
        return is_(Word.ASKS, Why.QUESTION, question.at)
    if (report := chat.report) and report.state == "waiting":
        reached = _newest(*(file.message_at for file in files.values()))
        if reached is None or reached <= report.at:
            return is_(Word.ASKS, Why.REPORT, report.at)
    if others:
        return is_(Word.WORKING, Why.OTHERS, others.since)
    if quiet:
        return replace(is_(Word.RESTING, Why.WENT_QUIET, life), confirmed=runs)
    if turn.end:
        return is_(*_AFTER[turn.end], turn.ended_at)
    if runs or file:
        return is_(Word.RESTING, Why.NO_TURN, chat.created_at)
    return state


_AFTER = {
    End.FINISHED: (Word.RESTING, Why.FINISHED),
    End.STOPPED: (Word.RESTING, Why.STOPPED),
    End.FAILED: (Word.FAILED, Why.FAILURE),
    End.LIMITED: (Word.LIMITED, Why.LIMIT),
}


def _without_core(
    before: State | None, session: str | None, files: Mapping[str, FileSays], now: datetime
) -> State:
    file = files.get(session) if session else None
    life = _newest(before and before.life_at, file and file.life_at)
    unknown = State(Word.NOT_KNOWN, Why.NO_CORE, session, life_at=life, confirmed=False)
    if before is None:
        return unknown
    # Nobody confirms anything now, so what others do counts by its last sign of life.
    others = before.others and replace(before.others, sure=False)
    if others and not (others.until and now < others.until):
        others = None
    until = others and others.until
    kept = replace(before, confirmed=False, others=others, turn_sure=False, until=until)
    if before.word is not Word.WORKING:
        return kept
    if life is None or now >= life + QUIET:
        return unknown
    return replace(kept, life_at=life, until=_soonest(until, life + QUIET))


def _speaker(chat: Chat, files: Mapping[str, FileSays], core: CoreSays | NoCore) -> str | None:
    """The session that the core names. Else the one that last showed life, but a newest one
    that has shown none has just been moved to."""
    if isinstance(core, CoreSays) and core.session:
        return core.session
    if not chat.sessions:
        return None
    newest = chat.sessions[-1].key
    if newest not in files or files[newest].life_at is None:
        return newest
    alive = [(life, place, session.key) for place, session in enumerate(chat.sessions)
             if (file := files.get(session.key)) and (life := file.life_at)]  # fmt: skip
    return max(alive)[2]


def _question_in(
    chat: Chat, files: Mapping[str, FileSays], session: str | None, told: bool
) -> Asked | None:
    """The open question in the file of ``session``, or of the one before when the chat has
    just moved: until the first turn there, the question still waits. When no file tells of a
    turn, the saved question counts: agent programs delete old files. ``told``: the core tells
    of a turn in ``session``, so nothing older counts."""
    keys = [s.key for s in chat.sessions]
    if session not in keys:
        keys.append(session or "")
    for key in reversed(keys[: keys.index(session or "") + 1]):
        file = files.get(key)
        if told and key == session:
            return file.question if file else None
        if file and (file.question or file.turn.opened_at or file.turn.end):
            return file.question
    saved = chat.question
    return Asked(saved.text, saved.asked_at) if saved and saved.answered_line is None else None


def _newest(*times: datetime | None) -> datetime | None:
    return max((at for at in times if at), default=None)


def _soonest(*times: datetime | None) -> datetime | None:
    return min((at for at in times if at), default=None)


def _together(works: Iterable[Work]) -> Work | None:
    works = tuple(works)
    if not works:
        return None
    return Work(
        min((work.since for work in works if work.since), default=None),
        _newest(*(work.life_at for work in works), *(work.since for work in works)),
        any(work.sure for work in works),
        all(work.command for work in works),
    )


def down_the_family(
    chats: Sequence[str], parent_of: Mapping[str, str | None]
) -> Iterator[tuple[str, tuple[str, ...]]]:
    """Each chat with its helpers, helpers first, so that work goes up to every parent. In a
    loop of parents, the one that would close it counts as having none."""
    helpers: dict[str, list[str]] = {chat: [] for chat in chats}
    for chat in chats:
        if (parent := parent_of.get(chat)) in helpers and parent != chat:
            helpers[parent].append(chat)
    done: set[str] = set()
    for start in chats:
        path = [(start, False)]
        entered: set[str] = set()
        while path:
            chat, ready = path.pop()
            if ready:
                done.add(chat)
                yield chat, tuple(helper for helper in helpers[chat] if helper in done)
            elif chat not in done and chat not in entered:
                entered.add(chat)
                path.append((chat, True))
                path += [(helper, False) for helper in helpers[chat]]
