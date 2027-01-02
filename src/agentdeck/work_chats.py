"""The front page as chats (#5763): one list of Works, newest first, each row read like a
messenger's: a face, the last thing said, a time.

Built from the same ``FrontSections`` as the status page, so the two can never disagree about
what a Work is doing; this module only says it another way. A row carries what it shows and
nothing more, so its ``revision`` moves only when the reader would see a change: a working
chat moves every few seconds, and its row is neither sent again nor moved for that.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from functools import cached_property

from .work_actions import ActionButton
from .work_attention import ISSUE_CLOSED, NEEDS_ANSWER, START, UNSTARTED
from .work_facts import INTO_EPIC, MERGED, PR_OPEN
from .work_overview import WorkCard
from .work_story import (
    FINISHED,
    IN_PROGRESS,
    NEEDS_YOU,
    PARKED_WAIT,
    FrontRow,
    FrontSections,
    named_wait,
    part_kind,
)
from .work_waits import NOBODY, PARTS, REMINDER, Wait

# What a row is, which draws its face, its line and the chip that lists it.
ASK = "ask"  # asks a question
STUCK = "stuck"  # waits on the person for anything else: a review, a merge, a retry
TIDY = "tidy"  # a quick clean-up: its issue closed, or no agent works on it
RUN = "run"
WAIT = "wait"  # waits on something automatic, or has nothing current
DONE = "done"
PARK = "park"
# The states that fold once nothing has moved for ``work_story.IDLE_AFTER`` (#6047): the ones
# that neither work nor wait for the person.
FOLDS = frozenset({WAIT, DONE, PARK})

_FLOOR = datetime.min.replace(tzinfo=UTC)
_NEVER = datetime.max.replace(tzinfo=UTC)
# ``<kind> until 14:20`` or ``until Dec 18 09:00`` (``clock``): the next look.
_UNTIL = re.compile(r",? until ((?:[A-Z][a-z]{2} \d{1,2} )?\d{1,2}:\d{2})")
_LEAD = re.compile(r"^[\w.-]*#\d+: ")  # a child's ``#12: `` or ``repo#12: ``
_SHA = re.compile(r"\b([0-9a-f]{7})[0-9a-f]{5,33}\b")  # a commit: its first seven are enough
# The day in "until Tue 5 Jan 2027 23:12", as short as a phone's row needs it (#6944).
_DAY = re.compile(r"\buntil [A-Z][a-z]{2} (\d{1,2} [A-Z][a-z]{2})(?: \d{4})?(?= \d{1,2}:\d{2})")
_ASKED = re.compile(r"^answer in the chat: ")
# How a chat ended without a next step (the retired Work status line, #5826), after what is known of
# the live check: the reader wants the agent's own words, else that note.
_ENDED = re.compile(
    r"^(?:no live check recorded · |(?P<note>.+) · )?the agent ended without a next step"
    r'(?: · last said "(?P<said>.+)")?(?: · [^"]*)?$'
)


# An epic's open sub-issues, in the order its folder lists them (#6122): the kinds are the Work
# page's own (``work_tree.TreeLine.kind``), the colours this page's.
OPEN_KINDS = ("you", "working", "waiting")
MAX_PARTS = 8  # how many a folder lists; its last line counts the rest


@dataclass(frozen=True)
class ChatPart:
    """One open sub-issue in an epic's folder (#6122)."""

    work_id: str
    label: str  # "#n", or "repo#n" in another repository
    title: str
    line: str
    kind: str
    href: str
    chat_href: str
    stage: str = ""  # on a waiting one: its dot's colour and tooltip

    @property
    def ring(self) -> str:
        return ring_of(self.stage)


@dataclass(frozen=True)
class ChatRow:
    work_id: str
    href: str
    chat_href: str
    project: str
    source: str  # owner/repo#number, the row's tooltip
    emoji: str
    title: str
    state: str
    label: str  # the bold start of the line: the question, what it waits for (its own line)
    line: str
    foot: str
    at: datetime | None  # the row's place in the list and the time it shows
    unread: bool = False
    stage: str = ""  # on a waiting one: its face's colour and tooltip
    # The newest thing that makes it unread: "Mark all read" reads up to this, no further.
    newest: datetime | None = None
    # Needs you only: what the stop sound tells a new stop by (``work_stop_sound.js``).
    category: str = ""
    stopped_at: datetime | None = None
    unseen: bool = False
    # The group it is in, when a link can ask for that group alone (``_groups``).
    group: str = ""
    # Quiet for two days with nothing new to read and no step left for the person: under
    # "Show quiet chats" (#6047).
    quiet: bool = False
    # The Work a swipe to the left finishes: only when nothing but Finish is left to do.
    finish: str = ""
    # When a child leads the row, Start acts on that child, not its parent.
    start_href: str = ""
    start: ActionButton | None = None
    # An epic (#6122): how many sub-issues are of each kind, which draws the bar and is empty
    # for every other Work, and the open ones its folder lists.
    tally: tuple[tuple[str, int], ...] = ()
    parts: tuple[ChatPart, ...] = ()
    # When its state was read, while the Work Controller does not answer (#6699).
    old_since: datetime | None = None

    @property
    def ring(self) -> str:
        return ring_of(self.stage)

    @property
    def open_parts(self) -> int:
        return sum(count for kind, count in self.tally if kind != "done")

    @property
    def rest(self) -> str:
        """The folder's last line: what it does not list."""
        more, done = self.open_parts - len(self.parts), dict(self.tally).get("done", 0)
        words = (f"{more} more open" if more else "", f"{done} done" if done else "")
        return " · ".join(word for word in words if word)

    @cached_property
    def revision(self) -> str:
        return self._revision([item.name for item in fields(self)])

    @cached_property
    def star_revision(self) -> str:
        """Its face in the strip above the list, which shows less: a reply does not redraw it."""
        return "s-" + self._revision(
            ["work_id", "project", "href", "chat_href", "title", "emoji", "state", "stage"]
        )

    def _revision(self, names: list[str]) -> str:
        shown = repr([getattr(self, name) for name in names])
        return hashlib.sha1(shown.encode(), usedforsecurity=False).hexdigest()[:12]


def state_of(row: FrontRow) -> str:
    if row.section == NEEDS_YOU:
        category = getattr(row.attention, "category", "")
        if category == NEEDS_ANSWER:
            return ASK
        return TIDY if category in {ISSUE_CLOSED, UNSTARTED} else STUCK
    if row.section == FINISHED:
        return RUN if row.continued and row.card.working_count else DONE
    if row.section == IN_PROGRESS:
        if row.parked:
            return PARK
        return WAIT if row.waits else RUN
    return WAIT


def ring_of(stage: str) -> str:
    """The colour that tells two waiting Works apart (#7063): ``merged``, or ``open`` while any
    of its pull requests still is. "" for the rest, which wait with nothing to merge."""
    if stage in {MERGED, INTO_EPIC}:
        return "merged"
    return "open" if stage == PR_OPEN or stage.endswith(" merged") else ""


def _placed(row: FrontRow, state: str, since: Mapping[str, datetime]) -> datetime | None:
    """When the row last had something to say. A working one keeps the moment it began: its
    chat moves all the time, and rows trading places under a thumb cannot be tapped."""
    card, actor = row.card, row.actor
    moved = max((c.last_activity for c in (card, actor) if c.last_activity), default=None)
    if row.section == FINISHED:
        moved = row.finished_order or moved
    if state != RUN:
        return moved
    # A finished Work whose chat carried on keeps its status, and a step listed only inside its
    # epic has none logged, so nothing says when these began: ten-minute steps, so the place
    # does not move with every step of the agent either.
    began = since.get(actor.work_id) if row.section != FINISHED else None
    if began or moved is None:
        return began
    return moved.replace(minute=moved.minute // 10 * 10, second=0, microsecond=0)


def _known_wait(row: FrontRow) -> Wait | None:
    """What an idle row waits for, when that has words and an actor (without one they
    say why nobody can tell); not on a Work held until a date."""
    idle = row.status.headline == "Waiting" and row.status.kind != PARKED_WAIT
    wait = named_wait(row.card) if idle else None
    return wait if wait is not None and wait.who and wait.what else None


def _waits_for(row: FrontRow) -> str:
    """What a waiting row waits for (#6944), "" when nobody can say: from its waits, never from
    its live check's note, which can be days old. An epic names the wait that ends first, its
    own or an open part's, unless it is set aside itself."""
    own = _known_wait(row.own or row)
    found = [("", own)] if own is not None and own.kind != PARTS else []
    if own is None or own.who != NOBODY:
        home = row.card.source_label.rpartition("#")[0]
        for part in row.children:
            wait = _known_wait(part)
            if wait is None or wait.who == NOBODY or part_kind(part, row.held) != "waiting":
                continue  # one parked until the person writes is not what the epic waits for
            repository, _, number = part.card.source_label.rpartition("#")
            name = "" if repository == home else repository.rpartition("/")[2]
            found.append((f"{name}#{number}", wait))
    if not found:
        return own.full_line.rstrip(".") if own is not None else ""
    # A nested epic's "its open sub-issues" says least.
    ref, wait = min(found, key=lambda item: (item[1].kind == PARTS, item[1].until or _NEVER))
    text = _SHA.sub(r"\1", wait.full_line.rstrip("."))
    if not ref:
        return text
    if wait.kind == REMINDER:
        return text.replace(": ", f" for {ref}: ", 1)
    return text.replace("Waiting for ", f"Waiting for {ref}: ", 1)


def _says(row: FrontRow, state: str) -> tuple[str, str]:
    """(the bold start, the rest) of what the row says under its name."""
    line = _UNTIL.sub("", row.line)
    said = row.actor.said
    if state == RUN:
        rest = _LEAD.sub("", line)
        return "", "" if rest == "Working" else rest
    if state in {ASK, STUCK}:
        asked = row.asked
        bare = _ASKED.sub("", _LEAD.sub("", asked.line if asked else line))
        if ended := _ENDED.match(bare):
            bare = ended["said"] or ended["note"] or "Stopped without a next step"
        bare = bare.strip('"')
        if state == ASK:
            return bare or row.status.headline, ""
        return getattr(row.attention, "label", "") or row.status.headline, bare
    if state == TIDY:
        return getattr(row.attention, "label", ""), said
    if state == DONE and not said:
        # The deck lets a finished Work's chat go from memory (#2841), its words with it.
        merged = [f"#{output.number}" for output in row.card.outputs if output.state == MERGED]
        said = f"Merged {', '.join(merged)}" if merged else ""
    if state in {WAIT, PARK}:
        # No ring or badge says which of these it is, so the words do; a date (#5766) says when.
        dated = line if line.startswith("Waiting until ") else ""
        found = "" if dated and row.status.kind == PARKED_WAIT else _waits_for(row)
        if found:  # beside it the row's own line would say it again, or be an old note
            return _DAY.sub(r"until \1", found, count=1), said
        label = _DAY.sub(r"until \1", dated, count=1) or row.status.headline
        return label, said or ("" if line in {dated, label} else line)
    return "", said or line or row.status.headline


def _foot(row: FrontRow, state: str) -> str:
    until = _UNTIL.search(row.line) if state not in {ASK, RUN} else None
    steps = row.card.for_person
    look = f"next look {until[1]}" if until else ""
    asks = f"✋ {steps} for you" if steps else ""
    found = (row.card.project, look, asks)
    if row.progress:  # beside the bar the line is short: what matters most is cut last (#6122)
        found = (row.progress, asks, look, row.card.project)
    return " · ".join(part for part in found if part)


def _folder(row: FrontRow) -> tuple[tuple[tuple[str, int], ...], list[ChatPart]]:
    """An epic's tally and the open sub-issues it lists (#6122).

    GitHub counts the direct sub-issues only, and those with no Work too, while the row folds in
    nested ones: whichever says more are open is right, and what no Work tells of waits."""
    if row.counts is None and not row.children:
        return (), []
    kinds = [(part_kind(part, row.held), part) for part in row.children]
    count = Counter(kind for kind, _ in kinds)
    listed = sum(count[kind] for kind in OPEN_KINDS)
    done, total = row.counts or (count["done"], len(kinds))
    count["done"] = done
    count["waiting"] += max(0, total - done - listed)
    home = row.card.source_label.rpartition("#")[0]

    def part_of(kind: str, part: FrontRow) -> ChatPart:
        repository, _, number = part.card.source_label.rpartition("#")
        state = state_of(part)
        label, line = _says(part, state)
        if part.card.work_id in row.held:
            label = "Waits for another ticket"
        return ChatPart(
            work_id=part.card.work_id,
            label=f"{'' if repository == home else repository.rpartition('/')[2]}#{number}",
            title=part.card.title,
            line="Working" if kind == "working" else label or line,
            stage=part.stage if kind == "waiting" else "",
            kind=kind,
            href=part.card.href,
            chat_href=part.card.chat_href,
        )

    parts = [part_of(kind, part) for kind in OPEN_KINDS for own, part in kinds if own == kind]
    tally = tuple((kind, count[kind]) for kind in ("done", *OPEN_KINDS) if count[kind])
    return tally, parts


def _speakers(row: FrontRow) -> tuple[WorkCard, ...]:
    """The Works whose replies make the row unread: its own and the sub-issue whose words it
    shows. Opening the row, which opens its own Work (#6230), reads both."""
    return (row.card, row.actor)


def _said(row: FrontRow) -> list[datetime]:
    return [card.said_at for card in _speakers(row) if card.said_at is not None]


def _read(opened: Mapping[str, datetime], *cards: WorkCard) -> datetime | None:
    return max((opened[c.work_id] for c in cards if c.work_id in opened), default=None)


def replied(row: FrontRow, opened: Mapping[str, datetime]) -> bool:
    """Its agent answered after a person last opened it, and is not working on. A sub-issue's
    reply is read by opening either its own Work or the row's."""
    said = any(
        card.said_at is not None
        and (read := _read(opened, row.card, card)) is not None
        and card.said_at > read
        for card in _speakers(row)
    )
    return said and state_of(row) != RUN


def chat_row(
    row: FrontRow,
    *,
    since: Mapping[str, datetime] | None = None,
    opened: Mapping[str, datetime] | None = None,
    group: str = "",
) -> ChatRow:
    """One Work as a chat. ``since`` is when each Work began what it does now and ``opened``
    when a person last opened it: its agent's reply after that makes the row unread. A Work
    never opened is unread only when it needs the person, or a new deck would be all unread."""
    card = row.card
    state = state_of(row)
    label, line = _says(row, state)
    opened = opened or {}
    read = _read(opened, card, row.actor)
    # The stop is as the last pass saw it; the opening may be newer.
    new = row.unseen and (read is None or row.stopped_at is None or row.stopped_at > read)
    unread = new or replied(row, opened)
    stopped = [row.stopped_at] if new and row.stopped_at is not None else []
    start = None
    if row.section == NEEDS_YOU and row.attention and START in row.attention.actions:
        start = next(button for button in row.buttons if button.action == START)
    tally, parts = _folder(row)
    if row.lead and row.section == NEEDS_YOU:
        # Keep the named child reachable even when the folder cuts off its list.
        parts.sort(key=lambda part: part.work_id != row.actor.work_id)
        line = f"{row.lead_ref}: {label}" if state == ASK and label else row.line
        label = row.headline
    return ChatRow(
        tally=tally,
        parts=tuple(parts[:MAX_PARTS]),
        old_since=row.old_since,
        start=start,
        start_href=row.actor.href if start else "",
        work_id=card.work_id,
        href=card.href,
        chat_href=card.chat_href,
        project=card.project,
        source=card.source_label,
        emoji=card.emoji,
        title=row.map.title if row.map is not None else card.title,
        state=state,
        stage=row.stage if state in {WAIT, PARK} else "",
        label=label,
        line=line,
        foot=_foot(row, state),
        at=_placed(row, state, since or {}),
        unread=unread,
        newest=max([*_said(row), *stopped], default=None) if unread else None,
        category=getattr(row.attention, "category", "") if row.section == NEEDS_YOU else "",
        stopped_at=row.stopped_at,
        unseen=new,
        group=group,
        quiet=bool(row.idle_days) and state in FOLDS and not unread and not card.for_person_count,
        finish=row.finish_all_id if row.section == NEEDS_YOU else "",
    )


def _groups(front: FrontSections) -> dict[str, str]:
    """The groups a link can land on that have no chip of their own (#5349), by
    Work. ``state`` is not enough: a quiet starred Work also says it waits, and one finished
    long ago, listed for its star, is not in Finished."""
    return {
        row.card.work_id: group
        for group, rows in (
            (WAIT, front.waiting),
            (PARK, front.parked),
            (DONE, front.recent),
        )
        for row in rows
    }


def chat_rows(
    front: FrontSections,
    *,
    since: Mapping[str, datetime] | None = None,
    opened: Mapping[str, datetime] | None = None,
) -> tuple[ChatRow, ...]:
    """Every Work the front page lists, once each, the newest first."""
    groups = _groups(front)
    return _newest_first(
        chat_row(row, since=since, opened=opened, group=groups.get(row.card.work_id, ""))
        for row in front.rows
    )


def star_rows(
    front: FrontSections, *, since: Mapping[str, datetime] | None = None
) -> tuple[ChatRow, ...]:
    """The faces above the list: every starred Work, a sub-issue as its own (#6055)."""
    return _newest_first(chat_row(row, since=since) for row in front.starred)


def _newest_first(rows: Iterable[ChatRow]) -> tuple[ChatRow, ...]:
    found = sorted(rows, key=lambda row: row.work_id)
    found.sort(key=lambda row: row.at or _FLOOR, reverse=True)
    return tuple(found)
