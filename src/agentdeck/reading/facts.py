"""What Reading gives about one conversation file, and how one fact is worked out.

The shapes are the same for every agent program. ``None`` always means that the file does not
say. No state is decided here: whether a chat works, asks or rests is for the module State.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, NamedTuple, Protocol

#: The longest prompt, reply or command kept. A whole text is read from the file on a click.
TEXT_MAX = 4000

type Note = dict[str, Any]


class Line(Protocol):
    """One whole line of a conversation file, as its program's reader understands it."""

    kind: str


@dataclass(frozen=True)
class Fact[L: Line]:
    """One fact, worked out line by line.

    ``read`` changes the note, which starts empty and is all that is remembered between two
    lines. The note is what is saved, so it holds only what JSON can. ``give`` makes the value
    from it and may change freely; raise ``version`` when a note made by the earlier ``read``
    would no longer be right. Only this fact is then read again.

    ``kinds`` are the kinds of line it looks at. It is shown no other.
    """

    name: str
    version: int
    kinds: frozenset[str]
    read: Callable[[Note, L], None]
    give: Callable[[Note], Any]


@dataclass(frozen=True)
class Program[L: Line]:
    """How one agent program keeps its conversations."""

    name: str
    folder: str  # inside the account's own folder
    patterns: tuple[tuple[str, ...], ...]  # where files lie in it, a part per folder
    name_of: Callable[[tuple[str, ...]], Name | None]
    line: Callable[[dict, int, bool], L]  # the line, its number, and whether it is a helper's
    marks: Callable[[str], bytes]  # what every line of that kind has in it, unparsed
    facts: tuple[Fact[L], ...]
    # Whether the first line alone gives ``opening``, so that old files need no more than it.
    opens_with_first_line: bool


class Name(NamedTuple):
    """What a file's place and name tell. ``parent`` only where a helper's file lies under it."""

    id: str
    parent: str | None = None


@dataclass(frozen=True)
class Opening:
    kind: str | None = None  # chat, helper or approval review; None: not known
    started_at: datetime | None = None
    folder: str | None = None
    session_id: str | None = None  # Codex: a helper's file names its chat's session
    parent_id: str | None = None
    source: str | None = None
    nickname: str | None = None
    role: str | None = None


@dataclass(frozen=True)
class Talk:
    """The newest message each way. A keep-warm turn is no message."""

    prompt: str | None = None
    reply: str | None = None
    last: str | None = None  # "person" or "agent"
    at: datetime | None = None
    in_keep_warm: bool = False  # the newest turn is one


@dataclass(frozen=True)
class LastLine:
    """The newest line that shows work."""

    what: str  # prompt, news, reply, thinking, call, result, failure or stopped
    at: datetime | None = None
    goes_on: bool | None = None  # whether the turn goes on after it; None: not said
    tool: str | None = None  # of a call, and of the results after it
    words: str | None = None
    line: int = 0


@dataclass(frozen=True)
class Spot:
    line: int
    at: datetime | None


@dataclass(frozen=True)
class Wrote:
    """Where the agent last got a turn's worth of words, by what they were. A message that
    still waits for the agent is not here yet."""

    message: Spot | None = None  # a person's, or another agent's
    news: Spot | None = None  # of background work
    keep_warm: Spot | None = None


@dataclass(frozen=True)
class Failure:
    limit: bool  # the account's usage limit; False: anything else
    words: str
    until: datetime | None = None  # when the limit ends, if that is said


@dataclass(frozen=True)
class Turn:
    """The newest turn. It is open while it has no end; without ``opened_at`` that is not known."""

    opened_at: datetime | None = None
    opened_by: str | None = None  # message, news or keep-warm; Codex does not say
    ended_at: datetime | None = None
    end: str | None = None  # finished, stopped or failed; None: not ended
    failure: Failure | None = None
    final_reply: str | None = None


@dataclass(frozen=True)
class Asked:
    text: str
    choices: tuple[tuple[str, str], ...] = ()  # label and explanation


@dataclass(frozen=True)
class Question:
    """The newest question. It is open until it is answered or the chat goes on without."""

    id: str
    asked_line: int
    asked_at: datetime | None
    asked: tuple[Asked, ...]
    open: bool
    answered_line: int | None = None
    answered_at: datetime | None = None


@dataclass(frozen=True)
class Command:
    """A background command the chat has not heard the end of."""

    id: str
    since: datetime | None
    description: str = ""
    command: str = ""
    ended: bool = False  # it has ended, but the chat has not read that yet


@dataclass(frozen=True)
class Helper:
    """A helper as its chat's file tells of it. Its own file, if it has one, tells more."""

    id: str
    started_at: datetime | None
    life_at: datetime | None  # the last sign of life
    ended: bool
    heard: bool  # the chat has read its result


@dataclass(frozen=True)
class Background:
    commands: tuple[Command, ...] = ()
    helpers: tuple[Helper, ...] = ()


@dataclass(frozen=True)
class Context:
    """How full the context window is, and what the last call did with the prompt cache."""

    tokens: int | None = None
    compacted: bool = False  # and no call since, so the size is not known
    at: datetime | None = None
    cache_life: timedelta | None = None
    cache_read: int = 0
    cache_written: int = 0


@dataclass(frozen=True)
class Models:
    now: str | None = None
    next: str | None = None


@dataclass(frozen=True)
class Tokens:
    input: int
    output: int
    cached: int


@dataclass(frozen=True)
class Facts:
    opening: Opening
    folder: str | None = None
    title: str | None = None
    first_prompt: str | None = None
    talk: Talk = Talk()
    last: LastLine | None = None
    wrote: Wrote = Wrote()
    turn: Turn = Turn()
    question: Question | None = None
    background: Background = Background()
    context: Context = Context()
    models: Models = Models()
    tokens: Tokens | None = None


def give_question(note: Note) -> Question | None:
    if "id" not in note:
        return None
    return Question(
        note["id"],
        note["line"],
        when(note["at"]),
        tuple(Asked(text, tuple(map(tuple, choices))) for text, choices in note["asked"]),
        note["open"],
        note.get("answered_line"),
        when(note.get("answered")),
    )


def give_wrote(note: Note) -> Wrote:
    return Wrote(**{by: Spot(line, when(at)) for by, (line, at) in note.items()})


def give_helpers(note: Note) -> tuple[Helper, ...]:
    """From ``helpers``: id: [started, last sign of life, ended, heard]."""
    return tuple(
        Helper(id, when(started), when(life), ended, heard)
        for id, (started, life, ended, heard) in note.get("helpers", {}).items()
    )


def when(value: object) -> datetime | None:
    """A time as the programs write it."""
    if not isinstance(value, str):
        return None
    try:
        found = datetime.fromisoformat(value)
    except ValueError:
        return None
    return found if found.tzinfo else None


def text_of(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def first_line(value: object, limit: int = 160) -> str | None:
    lines = value.splitlines() if isinstance(value, str) else ()
    return next((line.strip()[:limit] for line in lines if line.strip()), None)
