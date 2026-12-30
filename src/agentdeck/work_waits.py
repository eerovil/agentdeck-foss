"""What a Work waits for, in one shape (#6701): who acts next, what kind, for what, since and
until when.

A Work carries one list of these (``WorkCard.waits``). Each source turns its own record into a
``Wait`` where the facts are gathered (``web.work_view``, ``work_overview.build_work_card``),
and ``work_story`` reads only the list, by who acts next and never by kind: a wait on the person
needs them, an idle agent with any other wait is waiting, and one with none has stopped. So a
new kind of wait needs its source and nothing in the rule, and one that nobody gave words or an
actor reads as waiting for something, never as needing the person.

Nothing here is stored. What could not be read is a wait of its own (``unknown``), not an
empty list.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from . import work_date
from .wake_on import KIND_TIME

# Who acts next.
PERSON = "person"
AGENT = "agent"
DECK = "deck"
PROGRAM = "program"
WORK = "work"  # another Work
NOBODY = "nobody"  # set aside on purpose: not the person's turn either

MAC_COMMAND = "mac_command"  # one the person approved (#6513)
REMINDER = "reminder"  # a time the agent set itself (#6076)
EVENT = "event"  # a merge, CI, a deploy, a review
PARKED = "parked"  # the ``parked`` label (#3560)
COMMAND = "command"  # one the agent left running (#6429)
JOB = "job"  # in the deck's queue (#6106)
RESTART = "restart"  # the runtime's restart wakes its chat (#5495)
RETRY = "retry"  # the deck tries again after a usage limit (#2928)
PARTS = "parts"  # its open sub-issues (#5910)
SCHEDULE = "schedule"  # a schedule's issue stays open on purpose (#2998)
UNKNOWN = "unknown"
NOT_TOLD = "not_told"  # nobody can tell whether its agent works (#6869)
HANDOVER = "handover"  # a message is on its way to its chat (#6257)
SETTLING = "settling"  # a stop too new to tell, or its agent is asked about it (#6346)

#: Which of several is named: the first here, any other kind just before the agent's own.
_ORDER = (
    MAC_COMMAND, REMINDER, EVENT, PARKED, COMMAND, JOB, RESTART, RETRY, PARTS, SCHEDULE,
)  # fmt: skip
#: The deck or a message starts the agent again by itself, within minutes.
RESUMES = frozenset({HANDOVER, RESTART, SETTLING})
SOMETHING = "Waits for something"


@dataclass(frozen=True)
class Wait:
    """One thing a Work waits for. ``what`` completes "Waiting for …", or says how it is set
    aside when it waits for nobody; "" when nobody knows.
    ``until`` is when it stops counting, None for no limit."""

    who: str
    kind: str
    what: str = ""
    since: datetime | None = None
    until: datetime | None = None

    @property
    def line(self) -> str:
        """The wait as a sentence under a headline that says Waiting."""
        if not self.what:
            return f"{SOMETHING}."
        if self.kind == NOT_TOLD:
            return f"{self.what}."
        what = self.what.rstrip(".")
        if self.kind == REMINDER and self.until is not None:
            return f"{work_date.waiting_text(self.until, datetime.now(UTC))}: {what}."
        return f"{what}." if self.who == NOBODY else f"For {what}."

    @property
    def full_line(self) -> str:
        """The same where nothing beside it says Waiting."""
        return f"Waiting f{self.line[1:]}" if self.line.startswith("For ") else self.line

    @property
    def end(self) -> str:
        """Its limit in words, "" without one or when ``line`` says it."""
        if self.until is None or self.kind == REMINDER:
            return ""
        until = work_date.waiting_text(self.until, datetime.now(UTC)).removeprefix("Waiting until ")
        return f"Until {until} at the latest."


def unknown(until: datetime | None = None) -> Wait:
    """Something is waited for, and it could not be read or named."""
    return Wait("", UNKNOWN, until=until)


def not_told() -> Wait:
    return Wait("", NOT_TOLD, "What its chat is doing is not known")


def of_wake_on(wait: Any) -> Wait:
    """A chat's wake-on (``wake_on.WakeRequest``)."""
    until = datetime.fromtimestamp(wait.deadline, UTC)
    if wait.kind == KIND_TIME:
        return Wait(PROGRAM, REMINDER, wait.target, until=until)
    return Wait(PROGRAM, EVENT, wait.target, until=until)


def ordered(waits: Iterable[Wait]) -> tuple[Wait, ...]:
    """The waits, the one to name first; the same whatever order they came in."""

    def place(wait: Wait) -> tuple:
        rank = _ORDER.index(wait.kind) if wait.kind in _ORDER else len(_ORDER)
        until = wait.until.timestamp() if wait.until is not None else float("inf")
        # Said before why the core cannot tell: that is the same fact in the deck's own words.
        untold = not wait.who and wait.kind != NOT_TOLD
        return wait.who == AGENT, not wait.what, rank, until, untold, wait.kind, wait.what

    return tuple(sorted(waits, key=place))
