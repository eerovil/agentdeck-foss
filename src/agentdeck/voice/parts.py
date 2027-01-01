"""How a part joins a talk without knowing it: ``requests`` and ``chat`` are each a ``Part``,
and ``talk`` is the ``Host`` they get. ``talk`` calls every hook from its one queue of events,
so no hook runs beside another, and none may wait: slow work goes through ``Host.work``. What
the parts need of each other they read from the timeline."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple, Protocol

from .timeline import Entry, Timeline

SEND_S = 30.0


class HistoryFailed(Exception):
    """The deck chat's messages cannot be read now."""


class Reply(NamedTuple):
    seq: int
    at: str
    text: str
    final: bool = False  # nothing more came before somebody wrote to it, or its turn ended


class History(NamedTuple):
    """The deck chat's own replies on its working leg, oldest first."""

    leg: str
    replies: tuple[Reply, ...] = ()
    newest_is_reply: bool = False  # else somebody has written to it since
    working: bool = False
    written: tuple[tuple[int, str], ...] = ()  # what others wrote to it, by the same ``seq``
    steps: tuple[str, ...] = ()  # what it has done since somebody wrote to it, newest last
    unchanged: Callable[[], bool] = lambda: True  # the chat still stands as it was read


class Ear(Protocol):
    received: int  # frames of sound so far: compare with an entry's or a line's frame
    speaking: bool  # somebody is, now

    def quiet(self, since: int) -> float | None: ...

    def dozes(self, now: float) -> bool:
        """Whether it has only just fallen asleep, in quiet."""


class Line(Protocol):
    n: int
    text: str
    source: str
    state: str
    ended: int | None  # the frame at which it had been played to its end
    entry: Entry | None  # once the page has got it


class Host(Protocol):
    timeline: Timeline
    ear: Ear
    #: The one chat this talk belongs to, by its identity, where the place's chat can change
    #: (the kitchen); "" elsewhere. What is said here goes to no other chat.
    chat: str

    early_discussion: bool
    send: Callable[[dict], None] | None
    closed: bool

    def say(self, text: str, source: str) -> Line | None:
        """Say it after what is already waiting; None when nothing in it can be said. It wakes
        a talk that rests. The talk's own line (``own``) is said later if it is stopped."""

    def ask(self, note: str = "", source: str = "", only: re.Pattern | None = None) -> None:
        """Have the quick model answer what is unanswered, or only ``note``. Its lines have
        ``source``, also when it has to be asked twice."""

    def talk_over(self) -> None:
        """What waits to be said, and what is given to say next, goes though somebody speaks,
        and only a tap stops it. Their words meanwhile are answered after it."""

    def drop(self, source: str) -> None:
        """Say nothing of ``source`` of which no line has begun; one that has goes on."""

    def note(self, text: str) -> None:
        """Tell the quick model something with its next message."""

    def so_far(self) -> list[str]:
        """The talk's last lines, with who said each."""

    def line(self, entry: Entry) -> str: ...

    def waiting(self) -> list[str]:
        """What waits for the owner, a line for each with its question; none where not known."""

    def work(self, job: Awaitable[Any], then: Callable[[Any], None]) -> None:
        """Run ``job`` outside; its result, or the exception it ended with, comes back to
        ``then`` as an event. Whether it is stale by then is the caller's to check, against
        the timeline position it was asked at."""

    def save(self) -> bool:
        """Whether the talk is on disk and still this one's."""

    def page(self, **message: Any) -> None:
        """A message to the page, if one is on the line."""


class Part:
    """Every hook does nothing by default."""

    host: Host  # set by the talk

    def take_up(self) -> None:
        """The talk begins or goes on, perhaps from a process that ended half-way."""

    def line_breaks(self, clean: bool) -> None:
        """The page is gone, and nothing is cut or dropped for it yet. ``clean``: an update of
        the deck cut it off, and no words of theirs were lost or left without an answer."""

    def line_lost(self) -> None:
        """The page is gone; what it was playing was cut."""

    def speech(self, frame: int) -> None:
        """Somebody began to speak, at ``frame``; no words yet. Then comes exactly one of
        ``heard``, ``unheard`` and ``echo`` for it, unless the line is lost or it rests."""

    def heard(self, entry: Entry, frame: int) -> bool:
        """Words of the owner's. ``entry.more["frame"]`` is their first frame, ``frame`` that
        of the last phrase in them. True: this part took them, and the quick model is not
        asked."""
        return False

    def unheard(self, frame: int, why: str) -> bool:
        """A sound with no words, sound that went missing, or speech over a voice that is not
        to be interrupted. True: this part asks them about it."""
        return False

    def echo(self, frame: int) -> None:
        """That speech was the voice's own, or surely somebody else's, or it added no words to
        what is answered already."""

    def tells(self, entries: list[Entry]) -> list[str]:
        """What the quick model must know as it answers the words in ``entries``."""
        return []

    def written(self, wishes: list[str], entries: list[Entry], lines: list[Line]) -> bool:
        """The quick model has answered ``entries`` to the end: what it says they want done,
        and what it said aloud. True: this part took the wishes."""
        return False

    def played(self, line: Line) -> None:
        """A line was played to its end."""

    def stopped(self, lines: list[Line], by_them: bool) -> None:
        """These lines were cut, or dropped before they were given to the page. ``by_them``:
        because they spoke, else because something failed."""

    def tick(self, now: float, calm: bool) -> None:
        """A few times a second. ``calm``: nobody has spoken for a moment, and nothing is
        being said, written or waited for."""

    def rests(self) -> None:
        """It stops listening until it is called."""

    def holds(self) -> bool:
        """Whether the talk must not rest now."""
        return False

    def closing(self, by_them: bool = False) -> str:
        """The talk ends: what the owner must be told, if anything. ``by_them``: they closed
        it, and ``leave`` follows."""
        return ""

    async def leave(self) -> None:
        """They have closed the talk: what is still to be done then, in a few seconds."""
