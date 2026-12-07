"""Every review finding a Work received and what became of it (#5049), for its Work page.

Read only from what the deck holds: each pull request's review history (``review_events``,
and ``review_events_kept`` once it merged or closed) and the design verdicts
(``design_review.Verdicts``). No GitHub read.

A round is one head's findings or escalation; its text is split into its numbered items, and
each item takes the round's outcome, since the deck knows only what became of a round:

- ``accepted``: the owner accepted it at that commit (``review-accepted``), with their note;
- ``fixed``: a newer commit was reviewed and passed, which is named;
- ``reworked``: a newer commit was reviewed and has findings of its own (its own round);
- ``declined``: the agent asked for a review again at that commit with a note, its evidence,
  and no newer commit was reviewed (the deck's own asks, a no-verdict retry or a Re-run
  press, carry no evidence and do not count);
- ``waiting``: an escalation nobody answered yet: the owner's call;
- ``shipped``: Ship now merged it with the findings left to fix later, or ``left`` when the
  owner left them as shipped;
- ``open``: none of these yet.

A design gap round is answered by the next design comment's verdict (``design_outcome``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from . import review_history
from .review_history import ReviewEvent

ACCEPTED = "accepted"
DECLINED = "declined"
FIXED = "fixed"
WAITING = "waiting"
SHIPPED = "shipped"
OPEN = "open"
#: Design rounds only: the design passed with these gaps left to the code review, the owner
#: let the code go ahead without a review, or the design was withdrawn for a narrow fix.
NOTES = "notes"
OWNER = "owner"
WITHDRAWN = "withdrawn"
#: Design rounds only: a new design answered it, and that design's review found gaps too,
#: which its own round lists.
ANSWERED = "answered"
#: Code rounds only: a newer commit was reviewed and found wanting too; and a shipped head
#: whose findings the owner left as they are (``review_history.FIX_DECLINED``).
REWORKED = "reworked"
LEFT = "left"

#: An outcome in words, for the page.
LABELS = {
    ACCEPTED: "accepted by the owner",
    DECLINED: "declined by the agent",
    FIXED: "fixed",
    WAITING: "waiting for the owner's answer",
    SHIPPED: "shipped, fix left for later",
    OPEN: "being fixed",
    NOTES: "left to the code review as a note",
    OWNER: "owner let the code go ahead",
    WITHDRAWN: "design withdrawn",
    ANSWERED: "answered by a new design",
    REWORKED: "answered in a newer commit",
    LEFT: "shipped, left as it is",
}

_ROUNDS = frozenset({review_history.FINDINGS, review_history.ESCALATED})
_ITEM_RE = re.compile(r"^ {0,3}\d{1,3}[.)]\s+")
_BULLET_RE = re.compile(r"^ {0,3}[-*]\s+")
_MARKER_RE = re.compile(r"^\s*<!--.*-->\s*$")
_FIXED_BY = frozenset({review_history.PASS, review_history.NO_CODE, review_history.CHANGES})
#: Notes of the asks the deck makes by itself (``WorkRouter`` on a Re-run press, the wake-on
#: retry), which a row from before the ``no_verdict`` flag carries only in its words.
_DECK_ASKS = ("pressed Re-run on the check on GitHub", "The deck asked again by itself")
_HEADING_RE = re.compile(r"^\s*#*\s*Review findings\b", re.IGNORECASE)
_DESIGN_KIND_RE = re.compile(r":\s*(gap|notes)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Finding:
    """One finding: ``pull`` (``owner/repo#n``) or, for a design gap, the issue; ``round``
    counts from 1 per pull request or design series; ``commit`` is the fixing head or the
    answering design comment; ``note`` the owner's or the agent's words."""

    pull: str
    round: int
    head: str
    text: str
    first: str
    outcome: str
    commit: str = ""
    note: str = ""

    @property
    def label(self) -> str:
        return LABELS.get(self.outcome, self.outcome)


@dataclass(frozen=True)
class ReviewFindings:
    code: tuple[Finding, ...] = ()
    design: tuple[Finding, ...] = ()

    @property
    def count(self) -> int:
        return len(self.code) + len(self.design)


def merged(kept: Iterable[ReviewEvent], live: Iterable[ReviewEvent]) -> list[ReviewEvent]:
    """A pull request's kept and live rows as one history: a key taken once (the kept copy
    first), ordered by the row's own time, then arrival. A replay after the merge shows once,
    and a reopened pull request shows its old rounds and its new ones."""
    seen: set[str] = set()
    rows: list[tuple[float, int, int, ReviewEvent]] = []
    for place, events in enumerate((kept, live)):
        for event in events:
            if event.key in seen:
                continue
            seen.add(event.key)
            rows.append((event.at, place, event.seq, event))
    return [row[-1] for row in sorted(rows, key=lambda row: row[:3])]


def items(text: str, item_re: re.Pattern[str] = _ITEM_RE) -> list[str]:
    """``text``'s findings, one per numbered item (each with its following lines); the whole
    text as one when it numbers none. Round stamps and marker lines go; words before the
    first item stay with it, bar the review's own "Review findings for" heading."""
    return [whole for whole, _first_line in entries(text, item_re)]


def entries(text: str, item_re: re.Pattern[str] = _ITEM_RE) -> list[tuple[str, str]]:
    """``items`` with each one's first line, taken from the item itself, never its lead."""
    lines = [
        line
        for line in review_history.strip_round_stamps(text or "").splitlines()
        if not _MARKER_RE.match(line)
    ]
    found: list[list[str]] = []
    intro: list[str] = []
    for line in lines:
        if item_re.match(line):
            found.append([line.strip()])
        elif found:
            found[-1].append(line)
        else:
            intro.append(line)
    if not found:
        whole = "\n".join(lines).strip()
        return [(whole, _first(whole))] if whole else []
    texts = ["\n".join(item).strip() for item in found]
    out = [(item, _first(item)) for item in texts]
    lead = "\n".join(line for line in intro if not _HEADING_RE.match(line)).strip()
    if lead:
        out[0] = (f"{lead}\n\n{texts[0]}", out[0][1])
    return out


def _first(text: str) -> str:
    first = _BULLET_RE.sub("", review_history.first_finding(text), count=1)
    return first or (text.strip().splitlines() or [""])[0][:160]


def code_findings(
    pull: str,
    events: Iterable[ReviewEvent],
    shipped: Iterable[str] = (),
    left: Iterable[str] = (),
) -> list[Finding]:
    """Every finding in ``pull``'s history (``merged``), each with its round's outcome;
    ``shipped`` are the heads Ship now merged with findings left to fix, ``left`` those whose
    findings the owner left as shipped."""
    history = list(events)
    shipped_heads = {head.lower() for head in shipped}
    left_heads = {head.lower() for head in left}
    rounds: dict[str, tuple[int, ReviewEvent, list[str]]] = {}
    for place, event in enumerate(history):
        text = str((event.data or {}).get("text") or "")
        if event.kind in _ROUNDS and text.strip():
            # One round per head, taking its outcome from the newest message; every distinct
            # message is kept (a second findings text, an escalation after them), a resend of
            # the same words once.
            texts = rounds[event.head][2] if event.head in rounds else []
            texts.append(text)
            rounds[event.head] = (place, event, texts)
    found: list[Finding] = []
    ordered = sorted(rounds.values(), key=lambda item: item[0])
    for number, (place, event, texts) in enumerate(ordered, start=1):
        outcome, commit, note = _code_outcome(
            history[place + 1 :], event, shipped_heads, left_heads
        )
        seen: set[str] = set()
        for text in texts:
            for item, first in entries(text):
                same = " ".join(_ITEM_RE.sub("", item, count=1).split()).lower()
                if same in seen:
                    continue
                seen.add(same)
                found.append(Finding(pull, number, event.head, item, first, outcome, commit, note))
    return found


def _agent_note(event: ReviewEvent) -> str:
    """The agent's evidence on an ask, "" for an ask the deck made by itself."""
    data = event.data or {}
    note = str(data.get("note") or "").strip()
    if data.get("no_verdict") or any(mark in note for mark in _DECK_ASKS):
        return ""
    return note


def _code_outcome(
    after: list[ReviewEvent], round_event: ReviewEvent, shipped: set[str], left: set[str]
) -> tuple[str, str, str]:
    """The round's outcome: a newer commit's review wins over a decline at this one, since
    the agent changed the code after all; the owner's acceptance at either is theirs."""
    head = round_event.head
    declined = ""
    for event in after:
        if event.kind == review_history.ACCEPTED:
            return ACCEPTED, "" if event.head == head else event.head, _note(event)
        if event.head == head:
            if event.kind == review_history.ASKED and _agent_note(event):
                declined = _agent_note(event)
            continue
        if event.kind in _FIXED_BY:
            return FIXED, event.head, ""
        if event.kind in _ROUNDS:
            return REWORKED, event.head, ""
    if declined:
        return DECLINED, "", declined
    if head.lower() in left:
        return LEFT, "", ""
    if head.lower() in shipped:
        return SHIPPED, "", ""
    if round_event.kind == review_history.ESCALATED:
        return WAITING, "", ""
    return OPEN, "", ""


def _note(event: ReviewEvent) -> str:
    return str((event.data or {}).get("note") or "").strip()


def design_findings(
    issue: str, verdicts: Mapping[str, str], texts: Mapping[str, str]
) -> list[Finding]:
    """Every gap the design reviews of ``issue`` found, each answered by the next design
    comment's verdict. ``verdicts``/``texts``: ``Verdicts.of`` and ``Verdicts.texts``."""
    ordered = sorted(
        (int(comment), comment, verdict)
        for comment, verdict in verdicts.items()
        if comment.isdigit()
    )
    found: list[Finding] = []
    series = 0
    for index, (_n, comment, verdict) in enumerate(ordered):
        series += 1
        text = texts.get(comment, "").strip()
        if verdict == _WITHDRAWN and _DESIGN_KIND_RE.search((text.splitlines() or [""])[0]):
            # Withdrawn after its review found gaps: those gaps were never answered.
            for item, first in _design_gaps(text):
                found.append(Finding(issue, series, comment, item, first, WITHDRAWN))
        if verdict in (_GAP, _NOTES):
            outcome, commit = _design_outcome(verdict, ordered[index + 1 :])
            gaps = _design_gaps(text) or [(f"The design review found a {verdict}.",) * 2]
            for item, first in gaps:
                found.append(Finding(issue, series, comment, item, first, outcome, commit))
        if verdict != _GAP:
            series = 0
    return found


_GAP = "gap"
_NOTES = "notes"
_WITHDRAWN = "withdrawn"


def _design_gaps(text: str) -> list[tuple[str, str]]:
    """A design verdict's gaps: its bulleted items, else each line after the first (the
    reviewer's rules write one gap a line, no bullet)."""
    body = "\n".join(text.strip().splitlines()[1:])
    if any(_BULLET_RE.match(line) for line in body.splitlines()):
        return entries(body, _BULLET_RE)
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    return [(line, _first(line)) for line in lines if not _MARKER_RE.match(line)]


def _design_outcome(verdict: str, later: list[tuple[int, str, str]]) -> tuple[str, str]:
    if verdict == _NOTES:
        return NOTES, ""
    if not later:
        return OPEN, ""
    _n, comment, answer = later[0]
    if answer == "pass":
        return FIXED, comment
    if answer in (_GAP, _NOTES):
        return ANSWERED, comment
    if answer == "owner":
        return OWNER, comment
    if answer == "withdrawn":
        return WITHDRAWN, comment
    return OPEN, ""
