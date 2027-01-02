"""Works as a tree of GitHub parent issues and sub-issues (#3622).

GitHub's own sub-issues are the link, read from fields every issue read already carries: a
child's record holds ``parent`` (the payload's ``parent_issue_url``) and a parent's holds
``subIssues`` (its ``sub_issues_summary``). Nothing here calls GitHub.

The front page lists a parent issue's Work as one row with its sub-issues' Works folded in
(``fold``): the row stands in the most urgent section of itself and its children, shows the
child that needs the owner when one does, and says how far along the children are. Each
child stays a whole Work with its own page, chats and notifications; only the front page's
rows are grouped. A Work folds into its top-most ancestor the front page has a row for.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from . import wayfinder_map, work_timeline
from .models import IssueRef
from .work import WorkRef
from .work_facts import MERGED, stage
from .work_story import (
    FINISHED,
    IN_PROGRESS,
    NEEDS_YOU,
    NOT_STARTED,
    PARKED_WAIT,
    PART_DONE,
    PART_WAITING,
    PART_WORKING,
    PART_YOU,
    QUIET,
    YOUR_TURN,
    FrontRow,
    asking,
    finish_only,
    part_kind,
    working_now,
)

# GitHub nests sub-issues at most eight levels deep; a walk stops there, and at a cycle.
MAX_DEPTH = 8

_API_ISSUE = re.compile(r"^https://api\.github\.com/repos/([^/\s]+)/([^/\s]+)/issues/(\d+)$")


def parent_ref(record: Any) -> WorkRef | None:
    """The parent issue a cached issue record names, or None for none or any other shape."""
    url = record.get("parent") if isinstance(record, Mapping) else None
    match = _API_ISSUE.match(url) if isinstance(url, str) else None
    if match is None:
        return None
    issue = IssueRef.parse(f"{match.group(1)}/{match.group(2)}#{match.group(3)}")
    return WorkRef.from_issue(issue) if issue is not None else None


def sub_issue_counts(record: Any) -> tuple[int, int] | None:
    """``(completed, total)`` of an issue's direct sub-issues, or None when it has none."""
    value = record.get("subIssues") if isinstance(record, Mapping) else None
    if not isinstance(value, Mapping):
        return None
    total, completed = value.get("total"), value.get("completed")
    if not all(isinstance(item, int) and not isinstance(item, bool) for item in (total, completed)):
        return None
    if total <= 0:
        return None
    return (max(0, min(completed, total)), total)


def parents_of(records: Mapping[str, Any]) -> dict[str, str]:
    """Each Work's direct parent Work id, from its issue record; an issue is never its own."""
    found = {}
    for work_id, record in records.items():
        parent = parent_ref(record)
        if parent is not None and parent.work_id != work_id:
            found[work_id] = parent.work_id
    return found


def _walk(work_id: str, parents: Mapping[str, str]) -> tuple[tuple[str, ...], bool]:
    """The Work's ancestors, nearest first, at most ``MAX_DEPTH``; and whether they loop."""
    chain: list[str] = []
    seen = {work_id}
    current = work_id
    while len(chain) < MAX_DEPTH:
        parent = parents.get(current)
        if parent is None:
            return tuple(chain), False
        if parent in seen:
            return tuple(chain), True
        chain.append(parent)
        seen.add(parent)
        current = parent
    return tuple(chain), False


def ancestors(work_id: str, parents: Mapping[str, str]) -> tuple[str, ...]:
    """The Work's parent, its parent's parent and so on: at most ``MAX_DEPTH``, no cycle."""
    return _walk(work_id, parents)[0]


def root_of(
    work_id: str,
    parents: Mapping[str, str],
    present: Collection[str],
) -> str:
    """The top-most ancestor among ``present``, or the Work itself when none is.

    Issues that name each other as parents have no top: every one of them takes the smallest
    id among them, so one of them is still the row the others fold into."""
    chain, cyclic = _walk(work_id, parents)
    if cyclic:
        return min(item for item in (work_id, *chain) if item == work_id or item in present)
    root = work_id
    for ancestor in chain:
        if ancestor in present:
            root = ancestor
    return root


def waiting_parts(needs_you: Sequence[FrontRow], work_id: str) -> tuple[FrontRow, ...]:
    """The Works that wait for the person on ``work_id``'s Needs you row (#6113), which are what
    its Later puts off (``work_story.asking``). A folded sub-issue has no row: it answers none."""
    row = next((item for item in needs_you if item.card.work_id == work_id), None)
    return asking(row) if row is not None else ()


def _issues_closed(counts: tuple[int, int] | None) -> str:
    if counts is None:
        return ""
    closed, total = counts
    return f"{closed}/{total} {'issue' if total == 1 else 'issues'} closed"


def progress(
    counts: tuple[int, int] | None,
    children: Sequence[FrontRow],
    held: Collection[str] = frozenset(),
) -> str:
    """The parent row's progress line: "3/7 issues closed · 1 waits for you · 2 working".

    How many are done is GitHub's own count of the direct sub-issues, so a child the deck no
    longer lists still counts; the rest counts the children the row shows."""
    parts = []
    if counts is not None:
        parts.append(_issues_closed(counts))
    kinds = Counter(part_kind(child, held) for child in children)
    waits, working, waiting = kinds[PART_YOU], kinds[PART_WORKING], kinds[PART_WAITING]
    if waits:
        parts.append(f"{waits} {'waits' if waits == 1 else 'wait'} for you")
    if working:
        parts.append(f"{working} working")
    if waiting:
        parts.append(f"{waiting} waiting")
    if not parts and children:
        parts.append(f"{len(children)} {'sub-issue' if len(children) == 1 else 'sub-issues'}")
    return " · ".join(parts)


def map_progress(
    own: FrontRow,
    children: Sequence[FrontRow],
    counts: tuple[int, int] | None,
    held: Collection[str] = frozenset(),
) -> wayfinder_map.Progress | None:
    """A wayfinder map's progress from its row and its tickets' rows (#3696), or None when
    ``own`` is not a map.

    Asking counts only real questions, the map's own included. Blocked counts the listed
    tickets in ``held`` — no agent started them and they wait on another (``_held_tickets``)
    — and every open ticket the front page lists no Work for: a map files a blocked ticket
    with no agent, and the deck adds one when its last blocker closes (#3764)."""
    if not wayfinder_map.is_map(own.card.labels):
        return None
    asking = sorted(
        ((row, found) for row in (own, *children) if (found := wayfinder_map.question(row))),
        key=lambda pair: _needs_order(pair[0]),
    )
    questions = tuple(found for _, found in asking)
    open_rows = [
        row for row in children if row.section != FINISHED and not row.card.awaiting_finish
    ]
    blocked = [row for row in open_rows if row.card.work_id in held]
    unlisted = max(0, counts[1] - counts[0] - len(open_rows)) if counts else 0
    working = sum(1 for row in open_rows if working_now(row))
    return wayfinder_map.Progress(
        work_id=own.card.work_id,
        title=own.card.issue_title or own.card.title,
        href=own.card.href,
        counts=counts,
        working=working,
        blocked=len(blocked) + unlisted,
        questions=questions,
        tickets=tuple(row.card.work_id for row in children),
    )


def _stamp(row: FrontRow) -> float:
    when = row.card.last_activity
    return when.timestamp() if when is not None else 0.0


def _needs_order(row: FrontRow) -> tuple[int, int, float]:
    """Needs you's own order: the category first, then strongest rank, then newest."""
    from .work_attention import FRONT_ORDER

    category = row.attention.category if row.attention is not None else ""
    place = FRONT_ORDER.index(category) if category in FRONT_ORDER else len(FRONT_ORDER)
    return (place, row.rank, -_stamp(row))


# D5: where a parent row stands, by the most urgent of itself and its children after Needs you.
_PLACE = {"active": 0, "waiting": 1, "parked": 2, FINISHED: 3}


def _place(row: FrontRow) -> str:
    """The front-page list a row would be in on its own (``front_sections``)."""
    if row.section == IN_PROGRESS:
        # Parked first: a parked row also ``waits``, but is listed under Parked (#4305).
        return "parked" if row.parked else "waiting" if row.waits else "active"
    return row.section


def _open_work(counts: tuple[int, int] | None, children: Sequence[FrontRow]) -> bool:
    """Whether any of a parent's sub-issues is still to do (owner's rule, #3622): GitHub's
    count when known, whatever the front page lists; else any listed child not finished."""
    if counts is not None:
        return counts[0] < counts[1]
    return any(child.section != FINISHED for child in children)


def _demoted(own: FrontRow, *, tree_only: bool, open_work: bool) -> FrontRow:
    """The parent's own row, without a Needs you it does not have as a parent.

    A parent the front page lists only for its children (``tree_only``) is never Needs you
    on its own. One no agent works on is not either while a sub-issue is still to do
    (``open_work``): they are the work (#3622). With all of them done it is an ordinary
    unstarted issue again. Nor is one whose own issue closed asking for Finish while a
    sub-issue is still to do (#5247): it asks once the last one is done."""
    from .work_attention import ISSUE_CLOSED, UNSTARTED

    if own.section != NEEDS_YOU:
        return own
    category = own.attention.category if own.attention is not None else ""
    if not (tree_only or (category in {UNSTARTED, ISSUE_CLOSED} and open_work)):
        return own
    return _quiet(own)


def _unstarted(row: FrontRow) -> bool:
    from .work_attention import UNSTARTED

    return row.attention is not None and row.attention.category == UNSTARTED


def _held_tickets(own: FrontRow, children: Sequence[FrontRow]) -> frozenset[str]:
    """A map's tickets no agent started, while another of its tickets is still open (#3736).

    A map files a blocked ticket with no agent and the deck adds one when its last blocker
    closes (#3764), so while any other ticket is open these wait on it, not on the owner:
    their rows on their own say Not started, which made the map lead with a ticket nobody
    can start yet. With every open ticket unstarted, nothing will start them: they lead."""
    if not wayfinder_map.is_map(own.card.labels):
        return frozenset()
    unstarted = {row.card.work_id for row in children if _unstarted(row)}
    others = any(
        row.card.work_id not in unstarted
        and row.section != FINISHED
        and not row.card.awaiting_finish
        for row in children
    )
    return frozenset(unstarted) if others else frozenset()


def _quiet(row: FrontRow) -> FrontRow:
    return replace(
        row, section=QUIET, attention=None, action="", rank=0, stopped_at=None, unseen=False
    )


def _folded(
    own: FrontRow,
    children: Sequence[FrontRow],
    counts: tuple[int, int] | None,
    *,
    tree_only: bool,
) -> FrontRow:
    own = _demoted(own, tree_only=tree_only, open_work=_open_work(counts, children))
    held = _held_tickets(own, children)
    # Only for where the row stands and what it leads with: each child keeps its own row.
    # A closed part still folded here has work under it still to do (``fold``): it asks for
    # Finish only once that is done, so it neither leads nor counts as waiting for you.
    standing = [
        _quiet(row) if row.section == NEEDS_YOU and part_kind(row, held) != PART_YOU else row
        for row in children
    ]
    waiting = [row for row in (own, *standing) if row.section == NEEDS_YOU]
    if waiting:
        from .work_attention import READY_FOR_MERGE

        # A stopped agent still counts, but its last sentence must not hide a Merge
        # press. Real questions and approval requests keep their usual priority.
        if any(row.attention and row.attention.category == READY_FOR_MERGE for row in waiting):
            waiting = [row for row in waiting if row.status.kind != YOUR_TURN]
        # ``min`` keeps the first of equals, so the parent's own question leads a tie.
        lead = min(waiting, key=_needs_order)
    else:
        # D5's order; the parent first among equals, then the newest child. A finished child
        # never leads (#5247): a parent is finished only by its own Work.
        lead = min(
            (
                own,
                *sorted(
                    (row for row in standing if row.section != FINISHED),
                    key=_stamp,
                    reverse=True,
                ),
            ),
            key=lambda row: (not working_now(row), _PLACE.get(_place(row), len(_PLACE))),
        )
    activity = [row.card.last_activity for row in (own, *children) if row.card.last_activity]
    # Steps left for a person in a folded child show on the row too (#5039).
    # Several lists add up to one count; the label says "items", since it no longer knows
    # whether they are steps or questions.
    asking = [row.card for row in (own, *children) if row.card.for_person_count]
    count = sum(card.for_person_count for card in asking)
    for_person = asking[0].for_person if len(asking) == 1 else f"{count} items" if asking else ""
    card = replace(
        own.card,
        for_person=for_person,
        for_person_count=count,
        last_activity=max(activity) if activity else None,
    )
    found = map_progress(own, children, counts, held)
    status = lead.status
    if (
        lead.section != NEEDS_YOU
        and working_now(lead)
        and not status.headline.startswith("Working")
    ):
        # One of it works, nothing asks (#5247): the parent says Working, whatever step that
        # one is at (In review, say); the line under it names the step.
        status = replace(status, headline="Working")
    return replace(
        lead,
        status=status,
        card=card,
        children=tuple(children),
        own=own,
        lead=None if lead is own else lead,
        progress=found.line if found is not None else progress(counts, children, held),
        counts=counts,
        map=found,
        held=held,
    )


def fold(
    rows: Sequence[FrontRow],
    *,
    parents: Mapping[str, str],
    counts: Mapping[str, tuple[int, int]] | None = None,
    tree_only: Collection[str] = frozenset(),
) -> list[FrontRow]:
    """The rows with every sub-issue's Work folded into its top-most listed ancestor's row.

    ``parents`` maps a Work id to its direct parent's (``parents_of``), ``counts`` a parent's
    Work id to its ``sub_issue_counts``. A child that only asks Finish (#5247) is left out of
    its parent's row and kept as its own.
    ``tree_only`` are parents listed only because a child is: one left with no child to show
    is dropped. A row with no listed ancestor and no child is returned as it was.
    """
    counts = counts or {}
    tree_only = frozenset(tree_only)
    present = {row.card.work_id for row in rows}
    # A part that only asks Finish keeps its own row (#5247): an epic row never says "finish
    # it?" for a part, and the part stays in the Issue closed group for Finish all. What hangs
    # under it still folds into the epic. A closed part that is itself a parent with work still
    # to do (``_open_work``: its count, else its listed descendants) asks nothing yet: it folds
    # in, quiet (``_folded``).
    under: dict[str, list[FrontRow]] = {}
    for row in rows:
        for ancestor in ancestors(row.card.work_id, parents):
            if ancestor in present:
                under.setdefault(ancestor, []).append(row)
    alone = {
        row.card.work_id
        for row in rows
        if finish_only(row)
        and not _open_work(counts.get(row.card.work_id), under.get(row.card.work_id, ()))
    }
    roots = {
        row.card.work_id: (
            row.card.work_id
            if row.card.work_id in alone
            else root_of(row.card.work_id, parents, present)
        )
        for row in rows
    }
    children: dict[str, list[FrontRow]] = {}
    for row in rows:
        root = roots[row.card.work_id]
        if root != row.card.work_id:
            children.setdefault(root, []).append(row)
    found = []
    for row in rows:
        work_id = row.card.work_id
        if roots[work_id] != work_id:
            continue
        kids = children.get(work_id, ())
        if not kids:
            if work_id in tree_only:
                continue
            count = counts.get(work_id)
            if not count:
                found.append(row)
                continue
            # GitHub's own count stands even when no sub-issue's Work is listed (D6): an old
            # never-started one, or one in another repository. While any is
            # open, they are the work, so no agent on the parent is not a Needs you (D3).
            own = _demoted(row, tree_only=False, open_work=_open_work(count, ()))
            plan = map_progress(own, (), count)
            line = plan.line if plan is not None else progress(count, ())
            found.append(replace(own, progress=line, counts=count, map=plan))
            continue
        found.append(
            _folded(
                row,
                kids,
                counts.get(work_id),
                tree_only=work_id in tree_only,
            )
        )
    return found


# --- the Work page's tree -------------------------------------------------------------------


@dataclass(frozen=True)
class TreeLine:
    """One issue on a Work page's tree: its parent, or one of its sub-issues (#3622)."""

    work_id: str
    href: str
    label: str  # "#n", or "repo#n" in another repository
    title: str
    status: str  # the Work's front-page line, else the issue's own state
    needs_you: bool = False
    closed: bool = False
    # Its Work stands in the front page's Finished section, else (no row) its issue closed:
    # folded shut under the open ones on the Work page (#4990).
    finished: bool = False
    # A child that needs the owner: its own strongest control, acting on its own Work (D9).
    card: Any = None
    button: Any = None
    # An epic's part (#5958): which colour its dot is ("done", "you", "working", "waiting"),
    # when its chat last moved, and the size of every pull request it linked, merged or open:
    # (additions, deletions, files), None while any of them is not in the cache.
    kind: str = "waiting"
    # Its group in the lists of parts (#7054): an index into ``_PLACES``.
    place: int = 0
    last: datetime | None = None
    size: tuple[int, int, int] | None = None
    pulls: int = 0
    # How far its change has got (``work_facts.stage``, #7063), as its front-page row says it;
    # None without a row, until ``with_parts`` reads it from the records.
    stage: str | None = None
    # Its Work's chat, as its front-page row names it, for opening both in place (#6187).
    chat_href: str = ""
    # When its state was read, while the Work Controller does not answer (#6699).
    old_since: datetime | None = None


@dataclass(frozen=True)
class EpicLine:
    """The line on top of an epic's Work and of each of its parts' (#6187): the epic, and its
    parts. ``epic`` is None on the epic's own page; ``parts`` is empty while its list is not
    known."""

    epic: TreeLine | None
    parts: tuple[TreeLine, ...]
    counts: tuple[int, int] | None

    @property
    def done(self) -> str:
        return _issues_closed(self.counts)

    @property
    def listed(self) -> tuple[TreeLine, ...]:
        """The parts by ``_PLACES`` (owner, #6881, #7054), in each group the one whose chat
        moved last on top (owner, #5958) and those with no time known last."""
        return tuple(sorted(self.parts, key=lambda part: (part.place, _newest_first(part))))

    @property
    def asks(self) -> str:
        """How many parts need the owner, in words; "" for none."""
        count = sum(part.needs_you for part in self.parts)
        return f"{count} need{'s' if count == 1 else ''} you" if count else ""


@dataclass(frozen=True)
class WorkTree:
    """What a Work page shows of its issue's place in a tree (#3622)."""

    parent: TreeLine | None = None
    children: tuple[TreeLine, ...] = ()
    counts: tuple[int, int] | None = None
    # The sub-issues could not be read from GitHub this time: said, never an empty list.
    unreadable: bool = False
    # A wayfinder map's diagram of its sub-issues (#3627, ``wayfinder_map``), drawn in place of
    # the list; None for any other parent issue.
    diagram: Any = None
    # The parts' starts, merges and completions, for the epic's timeline (#5958).
    events: tuple[work_timeline.Event, ...] = ()
    # The parent's parts, this one among them, and its count, on a page with no parts itself.
    siblings: tuple[TreeLine, ...] = ()
    parent_counts: tuple[int, int] | None = None

    @property
    def line(self) -> EpicLine | None:
        if self.children:
            return EpicLine(None, self.children, self.counts)
        if self.parent is None or self.counts:
            return None
        return EpicLine(self.parent, self.siblings, self.parent_counts)

    @property
    def epic(self) -> bool:
        """An epic's page (#5958): sub-issues listed, not drawn as a map."""
        return bool(self.children) and self.diagram is None

    @property
    def done(self) -> str:
        return _issues_closed(self.counts)

    @property
    def tally(self) -> dict[str, int]:
        """How many parts are of each kind, for the epic's status card (#5958)."""
        found = dict.fromkeys(("you", "working", "waiting", "done"), 0)
        for child in self.children:
            found[child.kind] = found.get(child.kind, 0) + 1
        return found

    @property
    def size(self) -> tuple[int, int, int, int] | None:
        """The parts' sizes summed, with how many pull requests: (additions, deletions,
        files, pulls); None when no part has a known size."""
        sized = [child for child in self.children if child.size is not None and child.pulls]
        if not sized:
            return None
        return (
            sum(c.size[0] for c in sized),
            sum(c.size[1] for c in sized),
            sum(c.size[2] for c in sized),
            sum(c.pulls for c in sized),
        )


_PLACES = (PART_YOU, PART_WORKING, PART_WAITING, NOT_STARTED, PARKED_WAIT, PART_DONE)


def _newest_first(child: TreeLine) -> float:
    return -child.last.timestamp() if child.last is not None else 0.0


def label_in(ref: WorkRef, home: WorkRef) -> str:
    """``#n`` in the same repository as ``home``, else ``repo#n``."""
    if ref.repository == home.repository:
        return f"#{ref.number}"
    return f"{ref.repository.rsplit('/', 1)[-1]}#{ref.number}"


def tree_line(
    ref: WorkRef,
    home: WorkRef,
    *,
    title: str,
    state: str,
    row: FrontRow | None,
    href: str,
    held: Collection[str] = frozenset(),
) -> TreeLine:
    """One line of the tree: the Work's own front-page state when the front page has a row
    for it, else whether its issue is open or closed. ``held`` are the tickets that wait on
    another one (``FrontRow.held``)."""
    closed = state.lower() == "closed"
    button = None
    last = None
    if row is not None:
        status = row.line or row.status.headline
        if row.old_since:
            status = f"Last known: {status}"  # the Work Controller does not answer (#6699)
        kind = part_kind(row, held)
        # One that only asks Finish needs nobody, and keeps its button.
        asks = row.section == NEEDS_YOU and ref.work_id not in held
        controls = row.buttons if asks else ()
        button = controls[0] if controls else None
        finished = row.section == FINISHED
        last = row.card.last_activity
        outputs = tuple(row.card.outputs) + tuple(getattr(row.card, "earlier_outputs", ()))
        sizes = [(o.additions, o.deletions, o.files) for o in outputs]
        pulls = len(outputs)
        size = (
            tuple(sum(column) for column in zip(*sizes, strict=True))
            if sizes and all(None not in item for item in sizes)
            else None
        )
    else:
        status = "Closed" if closed else "Open"
        finished = closed
        kind = PART_DONE if closed else PART_WAITING
        pulls, size = 0, None
    place = kind
    if kind == PART_WAITING:
        if row is None or row.status.kind == NOT_STARTED:
            place = NOT_STARTED
        elif row.parked or row.card.parked_label:  # put off to a day, or by the label
            place = PARKED_WAIT
    return TreeLine(
        work_id=ref.work_id,
        href=href,
        label=label_in(ref, home),
        title=title or label_in(ref, home),
        status=status,
        needs_you=kind == PART_YOU,
        closed=closed,
        finished=finished,
        card=row.card if button is not None else None,
        button=button,
        kind=kind,
        place=_PLACES.index(place),
        last=last,
        size=size,
        pulls=pulls,
        stage=row.stage if row is not None else None,
        chat_href=row.card.chat_href if row is not None else "",
        old_since=row.old_since if row is not None else None,
    )


def with_parts(
    children: Sequence[TreeLine],
    refs: Sequence[WorkRef],
    rows: Mapping[str, Sequence[tuple]] | None,
    sizes: Mapping[str, tuple[int, int, int] | None],
    states: Mapping[str, tuple[str, str]],
) -> tuple[tuple[TreeLine, ...], tuple[work_timeline.Event, ...]]:
    """An epic's parts with their newest activity, size and timeline events (#5958).

    ``rows`` is ``Db.epic_part_rows`` (None when it could not be read: the parts stay as
    they are); ``sizes`` and ``states`` map a lowercased ``owner/repo#n`` to its cached source
    size and ``(state, base)``. A part keeps its front-page row's last activity and stage; one
    without a row takes them from its records."""
    if rows is None:
        return tuple(children), ()
    when = work_timeline._when
    newest: dict[str, list[datetime]] = {}
    pulls: dict[str, list[str]] = {}
    events: list[work_timeline.Event] = []
    by_id = {ref.work_id: ref for ref in refs}
    titles = {child.work_id: child for child in children}

    def label(work_id: str) -> str:
        child = titles.get(work_id)
        return child.label if child is not None else work_id

    merged: set[tuple[str, str]] = set()
    # The Controller's merges, then the older record's (its time is the merge's too).
    merges = [*rows.get("merges", ())]
    for work_id, pull, at, was_merged in rows.get("pulls", ()):
        pulls.setdefault(work_id, []).append(str(pull))
        if (moment := when(at)) is not None:
            newest.setdefault(work_id, []).append(moment)
        if was_merged:
            merges.append((work_id, pull, at))
    for work_id, pull, at in merges:
        moment = when(at)
        if moment is None or not pull or (work_id, str(pull).lower()) in merged:
            continue
        merged.add((work_id, str(pull).lower()))
        newest.setdefault(work_id, []).append(moment)
        size = sizes.get(str(pull).lower())
        said = f" · +{size[0]}/−{size[1]}" if size else ""
        events.append(work_timeline.Event(
            moment, "merge", f"{label(work_id)} merged {work_timeline._short(str(pull))}{said}",
            "deck", _title_of(titles.get(work_id)), work_timeline._pull_url(str(pull)), tone="ok",
        ))  # fmt: skip
    for work_id, event, at in rows.get("lifecycle", ()):
        if (moment := when(at)) is None:
            continue
        newest.setdefault(work_id, []).append(moment)
        if event == "completed":
            events.append(work_timeline.Event(
                moment, "done", f"{label(work_id)} done", "deck",
                _title_of(titles.get(work_id)), tone="ok",
            ))  # fmt: skip
        elif event == "started":
            events.append(work_timeline.Event(
                moment, "start", f"{label(work_id)} started", "deck", _title_of(titles.get(work_id))
            ))  # fmt: skip
    for repository, number, at in rows.get("notes", ()):
        moment = when(at)
        if moment is None or not repository or number is None:
            continue
        for work_id, ref in by_id.items():
            if ref.repository.casefold() == str(repository).casefold() and ref.number == number:
                newest.setdefault(work_id, []).append(moment)
    found = []
    for child in children:
        last = child.last or max(newest.get(child.work_id, ()), default=None)
        named = pulls.get(child.work_id, [])
        if not named:
            # None on record: what its front-page row knows stands.
            found.append(replace(child, last=last))
            continue
        known = [sizes.get(pull.lower()) for pull in named]
        size = (
            tuple(sum(column) for column in zip(*known, strict=True))
            if all(item is not None for item in known)
            else None
        )
        said = child.stage
        if said is None:
            known_pulls = [states.get(pull.lower(), ("", "")) for pull in named]
            # The deck's own record of a merge outranks an older copy of GitHub's state.
            said = stage(
                (MERGED if (child.work_id, pull.lower()) in merged else state, base)
                for pull, (state, base) in zip(named, known_pulls, strict=True)
            )
        found.append(replace(child, last=last, size=size, pulls=len(named), stage=said))
    return tuple(found), tuple(events)


def _title_of(child: TreeLine | None) -> str:
    return child.title if child is not None else ""
