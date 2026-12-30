"""What a Work is called and what it decided, owned by the Work itself (#2328).

Two pieces of Work metadata live in the control DB's ``work_metadata`` table, one row per Work,
so they survive a restart and are queryable from SQL rather than rebuilt from chat history:

- **A custom title.** The operator may rename a Work on its page. The name is this deck's own:
  the GitHub issue keeps its title. With none set, the Work is called what ``work_title`` has
  always derived (the issue's cached title, then a chat's), and clearing the name restores that.
- **The resolution**, the Work's summary in five parts: the background (what the thing the
  issue is about is), the problem and its root cause, the solution, why this solution rather
  than the alternatives, and why it is believed correct. The Work's agent writes the
  background and the problem after its first look at the issue (#3928), leaving the parts it
  does not know yet empty, and the whole record before review and when a result or a fix
  changes it. Only the problem is required; the page leaves an empty part out. Every
  write replaces the whole record, so a retried write or a later round never leaves a stale
  or duplicate summary behind; the Run and chat that wrote it last are kept as provenance.
  The page shows each part in full, broken into its paragraphs and bullet lists (#2459).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

# Long enough for a real issue title, short enough to stay one line on a phone.
MAX_TITLE = 200
# Each part of the resolution is a few paragraphs at most; this bounds a runaway write.
MAX_PART = 8000

# The four parts, in the order the Work page shows them: (field, heading).
PARTS = (
    ("background", "Background"),
    ("problem", "Problem"),
    ("solution", "Solution"),
    ("rationale", "Why this solution"),
    ("correctness", "Why we believe it is correct"),
)


@dataclass(frozen=True)
class WorkResolution:
    work_id: str
    problem: str
    solution: str
    rationale: str
    correctness: str
    updated_at: datetime | None = None
    run_id: str = ""
    session_key: str = ""
    # Last, with a default, so the four-part constructions keep their positions (#3928).
    background: str = ""
    # How many writes that changed a part this record has had (#4726).
    writes: int = 0

    def texts(self) -> tuple[str, ...]:
        """Every part's text, in page order: what two writes are compared by."""
        return tuple(getattr(self, name) for name, _heading in PARTS)

    def parts(self) -> tuple[tuple[str, str, str], ...]:
        """(field, heading, text) for every part, in page order."""
        return tuple((name, heading, getattr(self, name)) for name, heading in PARTS)

    def display_parts(self) -> tuple[tuple[str, str, tuple[Block, ...]], ...]:
        """(field, heading, blocks) for every written part, in page order, as the page shows it.

        A part left empty is not known yet (#3928), so it has no heading either.
        """
        return tuple(
            (name, heading, resolution_blocks(text))
            for name, heading, text in self.parts()
            if text.strip()
        )


# One displayed block of a resolution part: ("p", text) or ("ul", (item, ...)).
Block = tuple[str, "str | tuple[str, ...]"]

_BLANK_LINE = re.compile(r"\n[ \t]*\n")
_BULLET = re.compile(r"^[ \t]*[-*][ \t]+")


def resolution_blocks(text: str) -> tuple[Block, ...]:
    """Split one part into paragraphs and bullet lists (#2459), and nothing more.

    A blank line ends a paragraph, and a run of lines starting with ``- `` or ``* `` is a
    list. An indented line right after a bullet continues that bullet. No other markup is
    read, so the text stays plain and the template still escapes all of it.
    """
    blocks: list[Block] = []
    for chunk in _BLANK_LINE.split(str(text or "").replace("\r\n", "\n").strip()):
        lines: list[str] = []
        items: list[str] = []
        for line in chunk.split("\n"):
            bullet = _BULLET.match(line)
            if bullet and line[bullet.end():].strip():
                if lines:
                    blocks.append(("p", "\n".join(lines)))
                    lines = []
                items.append(line[bullet.end():].strip())
            elif items and line[:1] in (" ", "\t") and line.strip():
                items[-1] = f"{items[-1]} {line.strip()}"
            elif line.strip():
                if items:
                    blocks.append(("ul", tuple(items)))
                    items = []
                lines.append(line.strip())
        if lines:
            blocks.append(("p", "\n".join(lines)))
        if items:
            blocks.append(("ul", tuple(items)))
    return tuple(blocks)


class ResolutionError(ValueError):
    """A resolution write that cannot be stored as asked."""


# The two writes a Work's agent is asked for: one after its first look, one whole before review.
# Each later one re-reads nothing new but costs a tool call and its echo (#4726).
AGENT_WRITES = 2


class ResolutionRefused(ResolutionError):
    """A write past ``AGENT_WRITES`` that leaves the ``solution`` part as it is (#4726)."""

    def __init__(self, writes: int) -> None:
        self.writes = writes
        super().__init__(
            f"This Work's summary was already written {writes} times, and this write leaves"
            " its solution part as it is, so it was not stored. Write it again only when the"
            " solution itself changed; the deck adds test and review results to the"
            " correctness part by itself."
        )


def with_evidence(resolution: WorkResolution, sentence: str) -> WorkResolution:
    """``resolution`` with ``sentence`` added to its ``correctness`` part (#4253), by
    ``evidence_added``; the same ``resolution`` back when nothing changes."""
    from dataclasses import replace

    correctness = evidence_added(resolution.correctness, sentence)
    if correctness == resolution.correctness:
        return resolution
    return replace(resolution, correctness=correctness)


def evidence_added(correctness: str, sentence: str) -> str:
    """``correctness`` with ``sentence`` added as a paragraph of its own at the end (#4253).

    The deck's own evidence, once a Work waits only for Merge, in place of asking its agent to
    rewrite the part. ``correctness`` back unchanged when the sentence is empty or already
    there; ``ResolutionError`` when it would take the part past ``MAX_PART``, so the caller
    asks the agent instead (#4253 review).
    """
    sentence = " ".join(str(sentence or "").split())
    current = correctness.rstrip()
    if not sentence or sentence in current:
        return correctness
    added = f"{current}\n\n{sentence}" if current else sentence
    if len(added) > MAX_PART:
        raise ResolutionError(f"correctness would pass {MAX_PART} characters")
    return added


def normalize_title(value: object) -> str:
    """One line of at most ``MAX_TITLE`` characters; empty means "no custom title"."""
    text = " ".join(str(value or "").split())
    return text[:MAX_TITLE].rstrip()


def normalize_part(name: str, value: object, *, required: bool = True) -> str:
    """One part, trimmed and bounded; empty is refused only for a ``required`` part."""
    text = str(value or "").replace("\r\n", "\n").strip()
    if not text and required:
        raise ResolutionError(f"{name} must not be empty")
    if len(text) > MAX_PART:
        raise ResolutionError(
            f"{name} is longer than {MAX_PART} characters (it has {len(text)})"
        )
    return text


# What the Work's agent found when it checked its merged change live (#3141).
LIVE_VERIFIED = "verified"
LIVE_FAILED = "failed"
LIVE_NOTHING = "nothing_to_check"
# Merged, but some of it is not running yet, such as a repository this deck does not deploy
# (#3220): the Work stays open rather than reading as verified.
LIVE_NOT_LIVE = "not_live"
# Retired (#6257): it held the Work until a person tried the change. Old rows still have it.
LIVE_NEEDS_PERSON = "needs_person"
# [Help] An agent waiting to retry or needing access still owns the test.
LIVE_WAITING = "waiting"
LIVE_NEEDS_ACTION = "needs_action"
LIVE_RESULTS = (
    LIVE_VERIFIED,
    LIVE_FAILED,
    LIVE_NOTHING,
    LIVE_NOT_LIVE,
    LIVE_WAITING,
    LIVE_NEEDS_ACTION,
)
# One line on a card; the details go on the issue.
MAX_LIVE_NOTE = 500


@dataclass(frozen=True)
class LiveCheck:
    """The agent's live check of a merged Work (#3141): its result, one line, and when."""

    work_id: str
    result: str
    note: str = ""
    checked_at: datetime | None = None
    session_key: str = ""

    @property
    def line(self) -> str:
        """The result as a card shows it: ``checked live: <note>``."""
        if self.result == LIVE_NOTHING:
            return "nothing to check live" + (f": {self.note}" if self.note else "")
        if self.result == LIVE_FAILED:
            return "live check failed" + (f": {self.note}" if self.note else "")
        if self.result == LIVE_NOT_LIVE:
            return "not live yet" + (f": {self.note}" if self.note else "")
        if self.result == LIVE_WAITING:
            return f"waiting to check live: {self.note}"
        if self.result == LIVE_NEEDS_ACTION:
            return f"action needed before live check: {self.note}"
        if self.result == LIVE_NEEDS_PERSON:
            return "left for a person to try" + (f": {self.note}" if self.note else "")
        return "checked live" + (f": {self.note}" if self.note else "")


def normalize_live_check(result: object, note: object) -> tuple[str, str]:
    """A known result and a one-line note, or ``ResolutionError``."""
    value = str(result or "").strip().casefold()
    if value == LIVE_NEEDS_PERSON:
        raise ResolutionError(
            f"{LIVE_NEEDS_PERSON} is no longer a result: check what you can, record"
            f" {LIVE_VERIFIED} and say in the note what only a person can judge"
        )
    if value not in LIVE_RESULTS:
        raise ResolutionError(f"result must be one of {', '.join(LIVE_RESULTS)}")
    text = " ".join(str(note or "").split())
    if value in (LIVE_WAITING, LIVE_NEEDS_ACTION) and not text:
        raise ResolutionError(f"{value} needs a note explaining the wait or action")
    if len(text) > MAX_LIVE_NOTE:
        raise ResolutionError(
            f"note is longer than {MAX_LIVE_NOTE} characters (it has {len(text)})"
        )
    return value, text
