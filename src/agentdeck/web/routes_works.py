"""The canonical Work routes (#2147).

``/works/{work_id}`` is a Work's page. The id is the canonical ``github_issue:<owner/repo>#<n>``
(#2140); its ``/`` and ``#`` travel escaped. A plain issue spelling (``owner/repo#n``, an issue
URL, ``owner/repo/n``) is accepted only as a lookup and redirected to the canonical id, so
there is exactly one Work URL. ``/works`` lists the Active and Recent Works. The rest are
paged and searched under the front page's Recently finished (``/works/finished``, #4289),
which replaced the Archived Works view (#2201); its old address lands there. Archiving is
presentation only: an Archived Work keeps its page and all its history.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import logging
import math
import re
import shutil
import sqlite3
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from markupsafe import Markup, escape
from pydantic import BaseModel, Field

from .. import activity as activity_report
from .. import meta_chat, wayfinder_map, work_actions, work_counter, work_finder
from ..board_watch import BOARD_TOPIC
from ..chat_owners import controller_chat_link
from ..chat_start import release_closed_work_worktrees, release_work_worktrees, start_action_id
from ..models import IssueRef
from ..note_text import with_notes
from ..state import REVIEWS_TOPIC
from ..voice_mode import split_page_lines
from ..work import WorkRef
from ..work_actions import STAR, UNSTAR, WorkActionPress, finish_question
from ..work_attention import FINISH, ISSUE_CLOSED
from ..work_chats import chat_row
from ..work_claims import own_assignee, run_gh_write, start_issue
from ..work_date import WorkDate, parse_time
from ..work_facts import _stamp as stamp_at
from ..work_hidden import LATER, asked_now
from ..work_overview import (
    WorkCandidate,
    archived_works,
    bucket_works,
    continued_at,
    in_inventory,
    work_chats,
    work_href,
    work_inventory,
    work_project,
    work_title,
)
from ..work_resolution import MAX_TITLE, normalize_title
from ..work_search import DEFAULT_LIMIT, MAX_LIMIT, SearchText
from ..work_search import rank as rank_works
from ..work_search import words as search_words
from ..work_status_log import flaps
from ..work_story import waiting_attention
from ..work_tree import waiting_parts
from ..work_wording import plain_words
from ..work_workspace import parse_work_id
from . import routes_presentations
from .background_view import work_background
from .deps import (
    get_accounts,
    get_config,
    get_control_db,
    get_db,
    get_state,
    get_templates,
    require_access,
    resolve_current_leg,
)
from .front_choice import CHATS
from .work_unavailable import WORK_AUTOMATION_UNAVAILABLE
from .work_view import (
    POPULATION_SECTIONS,
    SECTION_INPUTS,
    WORK_INPUTS_TOPIC,
    WORK_SECTIONS,
    WORKS_TOPIC,
    RowRenders,
    StepTimes,
    WorkOverview,
    WorkOverviewService,
    _cached_issues,
    _work_candidates,
    envelope_rows,
    forget_unsent,
    front_row_html,
    gather_pass_off_loop,
    load_held_detail,
    load_work_card,
    load_work_detail,
    mark_sent,
    needs_you_rows,
    note_work_opened,
    note_work_read,
    note_work_visited,
    note_works_read,
    other_deck_work,
    population_rows,
    render_changed_sections,
    render_work_sections,
    row_renders,
    row_stub,
    run_evidence_mark,
    runtime_queue,
    sessions_scanned,
    start_chat_title,
    tree_revision,
    work_checkouts,
    work_screenshots,
)

#: Worktree releases in flight after a Finish, held so none is collected before it ends.
_RELEASING: set[asyncio.Task] = set()


def _release_worktrees(request: Request, *work_ids: str) -> None:
    """Give the finished Works' worktrees back, off the press (#3274), one Work at a time."""

    async def release() -> None:
        for work_id in work_ids:
            await release_work_worktrees(request.app, work_id)

    task = asyncio.create_task(release())
    _RELEASING.add(task)
    task.add_done_callback(_RELEASING.discard)


router = APIRouter(dependencies=[Depends(require_access)])
router.include_router(routes_presentations.router)
# A Work page slower than this logs where its time went (#2654).
SLOW_WORK_PAGE_MS = 1000.0
logger = logging.getLogger(__name__)

# Older finished Works per Show older press (#4289): only these rows are built, so a press
# stays cheap however long the history is.
OLDER_PAGE_SIZE = 10
# Recently created (#5064) loads this many rows a press: the owner asked for twenty.
CREATED_PAGE_SIZE = 20


def _resolve(work_id: str) -> tuple[WorkRef | None, bool]:
    """(the Work, whether the spelling was already canonical)."""
    ref = parse_work_id(work_id)
    if ref is not None:
        return ref, work_id == ref.work_id
    text = work_id.strip().strip("/")
    parts = text.split("/")
    if len(parts) == 3 and parts[2].isdigit():
        text = f"{parts[0]}/{parts[1]}#{parts[2]}"
    issue = IssueRef.parse(text)
    return (WorkRef.from_issue(issue), False) if issue is not None else (None, False)


@dataclass(frozen=True)
class WorkIndexRow:
    work_id: str
    href: str
    title: str
    source_label: str
    repository: str
    work_state: str
    chat_count: int
    last_activity: datetime | None

    @property
    def revision(self) -> str:
        """Changes exactly when anything the row shows does, so ``keyed-works`` keeps the rest."""
        return hashlib.sha1(repr(self).encode(), usedforsecurity=False).hexdigest()[:12]


def _row_gate(app, snapshot, item: WorkCandidate, record: dict | None) -> tuple:
    """What one ``/works`` row reads, cheaply: its candidate, its chats' change numbers, its
    titles and issue record (#3228). A row whose gate is unchanged is reused."""
    state = snapshot.state
    revision = getattr(state, "session_revision", None)
    memberships = item.work.memberships if item.work is not None else ()
    keys = tuple(
        leg
        for membership in memberships
        for leg in (snapshot.legs.get(membership.chat_id, ()) or (membership.chat_id,))
    )
    return (
        item,
        keys,
        tuple(revision(key) for key in keys) if revision is not None else object(),
        tuple(len(snapshot.projection.works_for_chat(m.chat_id)) for m in memberships),
        snapshot.titles.get(item.ref.work_id, ""),
        snapshot.agent_titles.get(item.ref.work_id, ""),
        start_chat_title(snapshot, item.ref.work_id),
        snapshot.backlog.issue(item.ref.repository, item.ref.number) if snapshot.backlog else None,
        repr(record),
    )


def _index_rows(
    snapshot, candidates: tuple[WorkCandidate, ...], *, app=None, records=None
) -> list[WorkIndexRow]:
    """One plain row per Work: no Run, Runtime or git read, so any number stays cheap.

    ``records`` are the Works' cached issue records, by Work id: a closed issue is in no
    open-issue list, so without its record the row fell back to a chat id for a title (#3257).

    With ``app``, a Work whose ``_row_gate`` is as it was keeps its last row, so a chat
    change rebuilds the rows of its own Works only (#3228).
    """
    memo = getattr(app.state, "works_index_rows", None) if app is not None else None
    if app is not None and memo is None:
        memo = app.state.works_index_rows = {}
    records = records or {}
    rows = []
    for item in candidates:
        record = records.get(item.ref.work_id)
        gate = None
        if memo is not None:
            gate = _row_gate(app, snapshot, item, record)
            hit = memo.get(item.ref.work_id)
            if hit is not None and hit[0] == gate:
                rows.append(hit[1])
                continue
        members = work_chats(
            snapshot.state,
            item.work,
            snapshot.projection,
            chats=snapshot.chats,
            legs_by_chat=snapshot.legs,
            presentation=snapshot.presentation,
        )
        title, issue_state = work_title(
            item.ref,
            backlog=snapshot.backlog,
            chats=members,
            record=record,
            custom=snapshot.titles.get(item.ref.work_id, ""),
            agent=snapshot.agent_titles.get(item.ref.work_id, ""),
            chat=start_chat_title(snapshot, item.ref.work_id),
        )
        if item.work is not None:
            source = f"{item.work.issue.repository}#{item.work.issue.number}"
        else:  # only the durable inventory still names it
            source = item.ref.source_key
        row = WorkIndexRow(
            work_id=item.ref.work_id,
            href=work_href(item.ref.work_id),
            title=title or source,
            source_label=source,
            repository=source.rpartition("#")[0],
            work_state=issue_state,
            chat_count=len(members),
            last_activity=item.last_activity,
        )
        if gate is not None:
            memo[item.ref.work_id] = (gate, row)
        rows.append(row)
    if memo is not None and len(memo) > 4 * max(len(candidates), 250):
        memo.clear()  # bounded: Works that left the list are not kept for ever
    return rows


def _matches(row: WorkIndexRow, query: str, board) -> bool:
    """Every word of the search appears in the title, the source, the project or the Work id."""
    project = work_project(row.repository, board)
    text = f"{row.title} {row.source_label} {project} {row.work_id}".casefold()
    return all(word in text for word in query.casefold().split())


# What the default ``/works`` list follows: the overview, every chat and the board.
WORKS_INDEX_TOPICS = ("works", "sessions", BOARD_TOPIC)


async def works_index_context(
    app, repo: str = "", *, project: str = "", fresh: bool = False
) -> dict:
    """The default ``/works`` list: its Active and Recent rows, filtered to ``repo``, and to
    ``project`` (#3873), the front page's project tab: one Poller instance can span several
    repositories, so the front page's All Works link names the project, not a repository.

    Shared by the page and its stream (#3228): the stream asks once per ``works`` change for
    every tab showing the same filter, and renders only the rows whose revision moved. A page
    load reads afresh (``fresh``), as it always did: a chat moving a Work the overview does
    not list changes the row without a ``works`` change. A stream connecting right after its
    page load takes that read only while nothing it follows has moved since; otherwise it
    reads again, and ``_index_rows`` rebuilds only the rows whose Works moved.
    """
    bus = app.state.app_state.bus
    cache = getattr(app.state, "works_index_cache", None)
    if cache is None:
        cache = app.state.works_index_cache = {}
    slot = (repo.strip().casefold(), project.strip().casefold())
    # Its rows read chats and the board beyond what the overview lists, so a change to
    # either moves it too, not only a ``works`` publication (#3228).
    revision = bus.revision(*WORKS_INDEX_TOPICS)
    hit = cache.get(slot)
    if hit is not None and not fresh and hit[0] == revision:
        return hit[1]
    # Its file and database reads in threads, by ``_pass_reads``' rule (#4845); the rows are
    # built on the loop from what they read.
    snapshot = await gather_pass_off_loop(app)
    # The front page's own candidates, so a recently finished Work whose chats the live
    # window let go stays under Recent here too (#3229).
    candidates = await _work_candidates(app, snapshot, await runtime_queue(app))
    buckets = bucket_works(candidates, now=datetime.now(UTC))
    records = await asyncio.to_thread(_cached_issues, app, buckets.active + buckets.recent)
    active = _index_rows(snapshot, buckets.active, app=app, records=records)
    recent = _index_rows(snapshot, buckets.recent, app=app, records=records)
    # The project filter (#2467): one link per repository with an Active or Recent Work.
    # A chosen repository stays offered even when nothing of it is left, so it can be seen
    # and cleared.
    chosen = repo.strip()
    wanted = chosen.casefold()
    named = {row.repository.casefold(): row.repository for row in active + recent}
    if wanted:
        chosen = named.setdefault(wanted, chosen)
    group = project.strip()

    def kept(row: WorkIndexRow) -> bool:
        if wanted and row.repository.casefold() != wanted:
            return False
        return not group or (
            work_project(row.repository, snapshot.board).casefold() == group.casefold()
        )

    context = {
        "active": [row for row in active if kept(row)],
        "recent": [row for row in recent if kept(row)],
        "repo": chosen,
        "project": group,
        "repositories": sorted(named.values(), key=str.casefold),
    }
    # One entry per filter, replaced at the next change: a filter is a query parameter, so
    # the slots are bounded like ``SharedFragments``' per-client keys.
    cache[slot] = (revision, context)
    while len(cache) > 16:
        cache.pop(next(iter(cache)))
    return context


WORKS_INDEX_PARTS = ("active", "recent")


def index_row_html(renders: RowRenders | None, part: str, sent: dict | None):
    """``row_html`` for ``works_index.html``: as ``work_view.front_row_html``, for the plain
    ``/works`` rows."""

    shown: set[str] = set()

    def row_html(macro, row: WorkIndexRow) -> Markup:
        revision = row.revision
        if sent is not None and mark_sent(sent, shown, f"index-{part}", row.work_id, revision):
            return row_stub(row.work_id, revision, tag="li")
        if renders is None:
            return Markup(macro(row))
        return renders.get(("index", row), lambda: macro(row))

    return row_html


def render_works_index(
    templates, context: dict, renders: RowRenders, sent: dict
) -> list[tuple[str, str]]:
    """The ``/works`` list's stream events, ``(event, html)``: each bucket's rows, keyed, and
    its count."""
    template = templates.get_template("partials/works_index.html")
    events = []
    for part in WORKS_INDEX_PARTS:
        html = template.render(
            part=part, rows=context[part], row_html=index_row_html(renders, part, sent)
        )
        forget_unsent(sent, f"index-{part}", html)
        events.append((f"works-index-{part}", html))
        events.append((f"works-index-{part}-count", str(len(context[part]))))
    return events


@router.get("/inbox", response_class=HTMLResponse)
async def inbox_page(request: Request) -> HTMLResponse:
    """The Inbox (#5349): Needs you as cards, each opened in place to answer, put off with
    Later or pressed (Merge, Finish...), and the rest of the deck as counts. The front page's
    own overview and rows; its stream (``works-inbox``) keeps it current card by card."""
    from .routes_pages import FRESH_WAIT_S

    service = getattr(request.app.state, "work_overview", None)
    # The front page's short wait for a stale overview, so a reload just after a Later or an
    # answer does not draw that card again until the push lands.
    overview = await service.current(wait=FRESH_WAIT_S) if service is not None else None
    overview = overview or WorkOverview()
    response = get_templates(request).TemplateResponse(
        request,
        "inbox.html",
        {
            "work_overview": overview,
            "row_html": front_row_html(overview, renders=row_renders(request.app.state)),
        },
    )
    response.headers["Cache-Control"] = "no-cache"
    return response


@router.get("/works", response_class=HTMLResponse)
async def works_index(
    request: Request, view: str = "", repo: str = "", project: str = ""
) -> HTMLResponse:
    if view == "hidden":
        # Hiding a Work is gone (#5766): an old link lands on the front page, which lists it.
        return RedirectResponse("/", status_code=302)
    if view == "archived":
        # The Archived Works view became Recently finished's Show older (#4289): an old link
        # or bookmark lands on that section.
        return RedirectResponse("/#front-finished", status_code=302)
    # The default list, which its stream keeps current row by row (#3228).
    context = {
        "view": view,
        **await works_index_context(request.app, repo, project=project, fresh=True),
    }
    response = get_templates(request).TemplateResponse(request, "works.html", context)
    response.headers["Cache-Control"] = "no-cache"
    return response


def _older_key(
    closed: datetime | None, active: datetime | None, work_id: str, *, done: bool = False
):
    """A Work's place in the older list, sorted descending: every closed Work first by its
    close time (one whose close time is not known yet by its last activity), then the rest by
    their last activity, then by id. The cursor carries all three, so a later page goes on in
    the same order."""
    when = closed or active
    stamp = when.timestamp() if when is not None else float("-inf")
    return (int(closed is not None or done), stamp, work_id)


def _older_cursor(key: tuple[int, float, str]) -> str:
    stamp = "" if key[1] == float("-inf") else repr(key[1])
    return f"{key[0]}:{stamp}|{key[2]}"


def _parse_older_cursor(text: str) -> tuple[int, float, str] | None:
    head, sep, work_id = text.partition("|")
    rank, colon, stamp = head.partition(":")
    if not sep or not colon or rank not in ("0", "1"):
        return None
    try:
        return (int(rank), float(stamp) if stamp else float("-inf"), work_id)
    except ValueError:
        return None


@dataclass(frozen=True)
class OlderPage:
    rows: tuple  # FrontRow, newest first
    next_href: str  # the next page's address, "" at the end
    # The Works whose cached record says the issue is open. A Work with no record is not
    # known to be open, so it gets no "issue open" note.
    open_ids: frozenset = frozenset()
    # A search's current Works the front page does not draw (#5885): the Active section shows
    # only its newest few, so the rows on the page alone miss the rest. Most recent first,
    # at most ``FOUND_CURRENT_LIMIT``; ``current_more`` counts the matches past it.
    current: tuple = ()
    current_more: int = 0


# A search's current Works past the front page's limit, built per answer (#5885).
FOUND_CURRENT_LIMIT = 20


def _page_rows(app, snapshot, queue, items: Sequence) -> tuple:
    """One page's rows through the front page's own card and row path, so they look exactly
    like the live ones: Show older's (#4289) and Recently created's (#5064). In a thread,
    after the caller read the items' Controller views: one never read says "No status"."""
    from ..jobs import WorkRows
    from ..work_story import front_row
    from .work_view import _card, _settled, gather_facts

    facts = gather_facts(app, snapshot, items)
    queue_rows = WorkRows(queue)
    built = []
    for item in items:
        card, _ = _card(
            app,
            snapshot,
            item.ref,
            item.work,
            jobs=queue_rows.for_work(item.ref.work_id),
            claims=(),
            facts=facts[item.ref.work_id],
        )
        card = _settled(app, card)
        built.append(front_row(card, current=item.live))
    return tuple(built)


async def older_finished(
    app, *, before: str = "", project: str = "", q: str = "", limit: int | None = None
) -> OlderPage:
    """One page of the Works under Recently finished's Show older (#4289).

    Every Work the Archived Works view held (nothing current and no activity for a week, the
    durable inventory's included), plus every finished Work the front page does not draw: the
    live list keeps those finished within a day. Closed Works first, newest close first; then the
    rest by last activity; a Work with neither time goes last. ``before`` is the cursor the
    last page handed out, a time and a Work id rather than a position, so a Work finishing between
    presses neither skips nor repeats a row. A search puts closed and open ones together,
    newest first. ``project`` is the front page's project tab and
    ``q`` the section's search. Only the page's own rows are built, through the front page's
    own card and row path, so they look exactly like the live ones.
    """
    from ..work_facts import work_finished_at

    limit = OLDER_PAGE_SIZE if limit is None else limit
    snapshot = await gather_pass_off_loop(app)  # its reads in a thread (#4845)
    queue = await runtime_queue(app)
    candidates = await _work_candidates(app, snapshot, queue)
    buckets = bucket_works(candidates, now=datetime.now(UTC))
    # The overview already built, never a build of its own: a press is a read, and the rows
    # it leaves out are the ones the live list draws.
    overview = getattr(getattr(app.state, "work_overview", None), "overview", None)
    front = overview.front if overview is not None else None
    drawn: set[str] = set()
    if front is not None:
        for row in front.rows:
            drawn.update(one.card.work_id for one in (row, *row.children))

    def read() -> tuple:
        # The ``works`` inventory and the issue records, in one thread hop (#4845).
        archived = archived_works(buckets, work_inventory(snapshot.state.db))
        # Active Works too: a Work just closed can still count as Active (its chat ran on),
        # and the live list draws no finished one whose finish time is unknown.
        pool = [
            item
            for item in (*buckets.active, *buckets.recent, *archived)
            if item.ref.work_id not in drawn
        ]
        return archived, pool, _cached_issues(app, pool)

    archived, pool, records = await asyncio.to_thread(read)
    archived_ids = {item.ref.work_id for item in archived}
    wanted = project.strip().casefold()
    timed = []
    current = []  # current Works the page does not draw, found only by a search (#5885)
    for item in pool:
        work_id = item.ref.work_id
        record = records.get(work_id)
        finished = work_finished_at(record)
        # One rule: every finished Work the live list does not draw. A closed issue counts
        # even before its record carries `closedAt`; the live list counts it finished too,
        # but cannot place it in time, so it never draws it (``front_sections``).
        closed = (
            bool(record)
            and not record.get("is_pr")
            and str(record.get("state") or "").casefold() == "closed"
        )
        # The front page's tab names the project; a repository's own name is taken too.
        if wanted and wanted not in {
            work_project(item.ref.repository, snapshot.board).casefold(),
            item.ref.repository.casefold(),
        }:
            continue
        if not closed and work_id not in archived_ids:
            # Current, past the Active section's limit or a quiet recent one: only a search
            # lists it here, beside the current rows (#5885).
            current.append(item)
            continue
        # A search is newest first by the time each row shows (#6079), closed or not.
        searching = bool(q.strip())
        when = (continued_at(finished, item.last_activity) if searching else None) or finished
        key = _older_key(when, item.last_activity, work_id, done=closed or searching)
        timed.append((key, item))
    found: list = []
    if q.strip():
        # Only the first answer lists the current matches: a later page is finished Works only.
        searched = (*(item for _, item in timed), *(current if not before else ()))
        rows = _index_rows(snapshot, searched, records=records)
        matched = {row.work_id for row in rows if _matches(row, q, snapshot.board)}
        timed = [entry for entry in timed if entry[1].ref.work_id in matched]
        if not before:
            found = sorted(
                (item for item in current if item.ref.work_id in matched),
                key=lambda item: (
                    -(item.last_activity.timestamp() if item.last_activity else 0.0),
                    item.ref.work_id,
                ),
            )
    timed.sort(key=lambda entry: entry[0], reverse=True)
    cursor = _parse_older_cursor(before) if before else None
    if cursor is not None:
        timed = [entry for entry in timed if entry[0] < cursor]
    page = timed[:limit]
    shown = found[:FOUND_CURRENT_LIMIT]
    if not page and not shown:
        return OlderPage((), "", current_more=len(found) - len(shown))

    from ..work_controller import view as controller_view

    listed = [item for _, item in page] + shown
    await controller_view.read_views(app, [item.ref.work_id for item in listed])
    rows = await asyncio.to_thread(_page_rows, app, snapshot, queue, listed)
    rows, current_rows = rows[: len(page)], rows[len(page) :]
    open_ids = frozenset(
        row.card.work_id
        for row, (_, item) in zip(rows, page, strict=True)
        if str((records.get(item.ref.work_id) or {}).get("state", "")).lower() == "open"
    )
    next_href = ""
    if len(timed) > limit:
        params = {"before": _older_cursor(page[-1][0]), "project": project.strip(), "q": q.strip()}
        next_href = "/works/finished?" + urlencode({k: v for k, v in params.items() if v})
    return OlderPage(
        rows, next_href, open_ids, current=current_rows, current_more=len(found) - len(shown)
    )


@router.get("/works/finished", response_class=HTMLResponse)
async def works_finished(
    request: Request,
    before: str = "",
    project: str = "",
    q: str = "",
    search: str = "",
    look: str = "",
) -> HTMLResponse:
    """Recently finished's Show older and search (#4289): a fragment of rows to append, and
    the button for the next page. A search (``search=1``) replaces the loaded rows; an
    emptied search box brings the section back to its live rows and a fresh button."""
    searching = bool(search)
    if searching and not q.strip():
        # The button starts over; `front_filters.js` adds the project tab to its request.
        older = OlderPage((), "/works/finished")
        cleared = True
    else:
        older = await older_finished(request.app, before=before, project=project, q=q)
        cleared = False
    overview = getattr(getattr(request.app.state, "work_overview", None), "overview", None)
    # In the look of the front page that asks (#5763), which may not be the one last picked.
    chats = look == CHATS
    response = get_templates(request).TemplateResponse(
        request,
        "partials/work_front.html",
        {
            "part": "older",
            "older_chats": tuple(chat_row(row) for row in older.rows) if chats else None,
            "work_overview": overview or WorkOverview(),
            "older": older.rows,
            "older_open": older.open_ids,
            "older_next": older.next_href,
            "older_cleared": cleared,
            "older_first": not before,
            "older_query": q.strip(),
            "found": older.current,
            "found_chats": tuple(chat_row(row) for row in older.current) if chats else None,
            "found_more": older.current_more,
        },
    )
    response.headers["Cache-Control"] = "no-cache"
    return response


def _created_key(created_at: str, ref: WorkRef) -> tuple[float, str, int]:
    """A Work's place in Recently created, sorted descending: when the ``works`` table first
    recorded it, then its repository and issue number as a number, so one batch's Works
    (one chat's issues, or the backfill) go #10 before #9. A time that does not parse goes
    last."""
    when = stamp_at(created_at)
    stamp = when.timestamp() if when is not None else float("-inf")
    return (stamp, ref.repository.casefold(), ref.number)


def _created_cursor(key: tuple[float, str, int], ref: WorkRef) -> str:
    stamp = "" if key[0] == float("-inf") else repr(key[0])
    return f"{stamp}|{ref.work_id}"


def _parse_created_cursor(text: str) -> tuple[float, str, int] | None:
    stamp, sep, work_id = text.partition("|")
    ref = parse_work_id(work_id) if sep else None
    if ref is None:
        return None
    try:
        when = float(stamp) if stamp else float("-inf")
    except ValueError:
        return None
    return (when, ref.repository.casefold(), ref.number)


@dataclass(frozen=True)
class CreatedPage:
    rows: tuple  # FrontRow, newest first
    next_href: str  # the next page's address, "" at the end


async def recently_created(
    app, *, before: str = "", project: str = "", shown: int = 0, limit: int | None = None
) -> CreatedPage:
    """One page of Recently created (#5064): every Work the ``works`` table records, newest
    first by when the deck first recorded it, which is when its chat or start made it. Rows
    written in one batch share its time and go by repository and issue number. ``before`` is the
    last page's cursor, a time and an id, so a Work created between presses neither skips nor
    repeats a row; ``project`` is the front page's project tab; ``shown`` is how many rows
    the page already holds, carried on so the header can count them all.
    """
    limit = CREATED_PAGE_SIZE if limit is None else limit
    snapshot = await gather_pass_off_loop(app)  # its reads in a thread (#4845)
    queue = await runtime_queue(app)
    candidates = await _work_candidates(app, snapshot, queue)
    by_id = {item.ref.work_id: item for item in candidates}

    def read() -> dict:
        load = getattr(snapshot.state.db, "load_works", None)
        try:
            return load() if load is not None else {}
        except Exception:  # noqa: BLE001 -- an unreadable inventory shows an empty group
            logger.debug("Recently created could not read the works table", exc_info=True)
            return {}

    inventory = await asyncio.to_thread(read)
    wanted = project.strip().casefold()
    cursor = _parse_created_cursor(before) if before else None
    timed = []
    for work_id, (_kind, _key, created_at) in inventory.items():
        ref = parse_work_id(work_id)
        if ref is None:
            continue
        if wanted and wanted not in {
            work_project(ref.repository, snapshot.board).casefold(),
            ref.repository.casefold(),
        }:
            continue
        key = _created_key(created_at, ref)
        if cursor is not None and not key < cursor:
            continue
        timed.append((key, ref))
    timed.sort(key=lambda entry: entry[0], reverse=True)
    page = timed[:limit]
    if not page:
        return CreatedPage((), "")
    items = [by_id.get(ref.work_id) or WorkCandidate(ref, None, None, False) for _, ref in page]
    from ..work_controller import view as controller_view

    await controller_view.read_views(app, [item.ref.work_id for item in items])
    rows = await asyncio.to_thread(_page_rows, app, snapshot, queue, items)
    next_href = ""
    if len(timed) > limit:
        params = {
            "before": _created_cursor(*page[-1]),
            "project": project.strip(),
            "shown": str(max(shown, 0) + len(rows)),
        }
        next_href = "/works/created?" + urlencode({k: v for k, v in params.items() if v})
    return CreatedPage(rows, next_href)


@router.get("/works/created", response_class=HTMLResponse)
async def works_created(
    request: Request, before: str = "", project: str = "", shown: int = 0
) -> HTMLResponse:
    """Recently created's next twenty rows (#5064): a fragment to append, the header's count
    and the button for the next page, both put back in their places out of band."""
    page = await recently_created(request.app, before=before, project=project, shown=shown)
    overview = getattr(getattr(request.app.state, "work_overview", None), "overview", None)
    response = get_templates(request).TemplateResponse(
        request,
        "partials/work_front.html",
        {
            "part": "created",
            "work_overview": overview or WorkOverview(),
            "created": page.rows,
            "created_next": page.next_href,
            "created_count": max(shown, 0) + len(page.rows),
            "created_first": not before,
        },
    )
    response.headers["Cache-Control"] = "no-cache"
    return response


@router.get("/api/works/population")
async def works_population(request: Request) -> JSONResponse:
    """Every Work in the front page's overview, one row each (#2250): read-only, for
    ``scripts/staging.sh works save``. The overview the page already built, and no new read.

    ``ready`` is whether every account has been scanned once since the deck started: before
    that, Works known only through their chats are still missing, so a save waits for it.
    ``revision`` is the commit this web process started from, so a save made right after a
    deploy can refuse a population the replaced worker served (#2628).
    """
    service = getattr(request.app.state, "work_overview", None)
    overview = await service.current() if service is not None else None
    collector = getattr(request.app.state, "collector", None)
    return JSONResponse(
        {
            "generated_at": datetime.now(UTC).isoformat(),
            "ready": collector.initial_scans_finished() if collector is not None else True,
            "works": population_rows(overview or WorkOverview()),
            "revision": getattr(request.app.state, "revision", None),
        },
        headers={"Cache-Control": "no-cache"},
    )


def _stored(read, default):
    """One stored read for the Work search, or ``default`` when it cannot answer: a search
    that cannot read summaries or bodies still searches titles."""
    try:
        return read()
    except Exception:  # noqa: BLE001 -- a part that cannot be read is searched as empty
        logger.debug("Work search read failed", exc_info=True)
        return default


def _search_works(
    app, cards: tuple, shown: dict, q: str, limit: int, rank=rank_works
) -> tuple[list, int, int]:
    """The Work search's stored reads and ranking, in a worker thread (#4839 review).

    Only plain stored data is read here, never live in-memory chat state: ``cards`` and
    ``shown`` are the built overview's cards and population rows, taken on the loop. The
    pool is those cards, every Work the inventory remembers and every open issue a Poller
    deck would list as an unstarted Work, which may have no chat or inventory row yet.
    A Work's cached issue record and the deck's own names give its title and state, so a
    GitHub rename or close the overview has not caught up with still shows. Returns the
    answer rows, how many Works had a body held and how many were searched. ``rank`` orders
    them: the words as typed, or ``work_finder.candidates`` for a model's words (#6179).
    """
    from ..work_overview import unstarted_issues, work_title
    from .work_view import _agent_titles, _board_and_backlog, _chat_titles, _custom_titles

    db = app.state.app_state.db
    _, backlog = _stored(lambda: _board_and_backlog(app), (None, None))
    by_card = {card.work_id: card for card in cards}
    pool: dict[str, WorkRef] = {}
    for card in cards:
        ref = parse_work_id(card.work_id)
        if ref is not None:
            pool[ref.work_id] = ref
    for ref in work_inventory(db):
        pool.setdefault(ref.work_id, ref)
    unstarted = _stored(
        lambda: unstarted_issues(
            backlog,
            now=datetime.now(UTC),
            mine=getattr(app.state, "deck_claims", None),
            dated=_dates(app),
        ),
        {},
    )
    for ref in unstarted:
        pool.setdefault(ref.work_id, ref)
    refs = list(pool.values())
    records = _cached_issues(app, [WorkCandidate(ref, None, None, False) for ref in refs])
    custom, agent, started = _custom_titles(app), _agent_titles(app), _chat_titles(app)
    summaries = _stored(db.work_resolution_texts, {})
    held = getattr(getattr(app.state, "issues", None), "held_issue_texts", None)
    bodies = (
        _stored(lambda: held([(ref.repository, ref.number) for ref in refs]), {}) if held else {}
    )
    titles: dict[str, str] = {}
    states: dict[str, str] = {}
    texts = []
    recency: dict[str, float] = {}
    opened = {ref.work_id: when for ref, when in unstarted.items()}
    for ref in refs:
        work_id = ref.work_id
        record = records.get(work_id)
        card = by_card.get(work_id)
        fresh, state = work_title(
            ref,
            backlog=backlog,
            record=record,
            custom=custom.get(work_id, ""),
            agent=agent.get(work_id, ""),
            # The stored name of the chat the deck started for it: no live chat is read.
            chat=(started.get(work_id) or ("", ""))[0],
        )
        old = card.title if card is not None else ""
        if old in (ref.source_key, f"{ref.repository.rpartition('/')[2]}#{ref.number}"):
            old = ""  # a card with no known title shows its ref, which is no topic
        # The stored title is the newer one; the card's may be its chat's own name.
        titles[work_id] = fresh or old
        states[work_id] = state
        texts.append(
            SearchText(
                work_id,
                " ".join(dict.fromkeys(part for part in (fresh, old) if part)),
                summaries.get(work_id, ""),
                bodies.get((ref.repository, ref.number), ""),
            )
        )
        stamps = [
            when.timestamp()
            for when in (
                card.last_activity if card is not None else None,
                card.finished_at if card is not None else None,
                opened.get(work_id),
                stamp_at((record or {}).get("closedAt")),
                stamp_at((record or {}).get("updatedAt")),
            )
            if when is not None
        ]
        if stamps:
            recency[work_id] = max(stamps)
    found = rank(texts, q, recency=recency)[:limit]
    works = []
    for match in found:
        ref, front = pool[match.work_id], shown.get(match.work_id)
        state = states.get(match.work_id, "")
        closed = state in ("closed", "done")
        card = by_card.get(match.work_id)
        # The stored record says open or closed and the built card says the other: GitHub
        # closed or reopened it since the overview was built, so its headline is stale.
        moved = (
            front is not None
            and card is not None
            and state in ("open", "closed", "done")
            and closed != (card.work_state in ("closed", "done"))
        )
        if moved:
            headline = "Issue closed" if closed else "Reopened"
        elif front is not None:
            headline = front["headline"] or front["bucket"]
        elif closed:
            headline = "Finished"
        elif match.work_id in opened:
            headline = "Not started"
        else:
            headline = POPULATION_SECTIONS["unlisted"]
        works.append(
            {
                "ref": ref.source_key,
                "title": titles[match.work_id],
                "headline": headline,
                "matched": list(match.matched),
                "words": match.hits,
            }
        )
    return works, len(bodies), len(refs)


@router.get("/api/works/search")
async def works_search(request: Request, q: str = "", limit: int = DEFAULT_LIMIT) -> JSONResponse:
    """The Works best matching ``q``'s words (#4828), best first: from the deck's own Works,
    by their titles, Work summaries and the issue bodies the deck holds. No GitHub call.

    A Work matches on any of the words; one with more of them ranks first. Each row is its
    ref, title, front-page headline (``Finished``, ``Not started`` or ``Not listed`` for a
    Work the front page does not hold) and where the words were found. ``ready`` is false
    until the population and the overview are built; ``bodies`` says how many of the Works
    searched had an issue body held: one no webhook delivery has carried since the search
    began, and that is no wayfinder map, is searched by its title and summary only.

    Builds nothing of its own (#4839 review): the overview is read as already built, never
    refreshed, and every stored read runs in a worker thread, so a search never holds the
    loop on SQLite or a file, never writes and never starts a Work action.
    """
    wanted = search_words(q)
    if not wanted:
        raise HTTPException(status_code=400, detail="q needs at least one word")
    app = request.app
    overview = getattr(getattr(app.state, "work_overview", None), "overview", None)
    cards = overview.cards if overview is not None else ()
    shown = (
        {row["work_id"]: row for row in population_rows(overview)} if overview is not None else {}
    )
    limit = max(1, min(limit, MAX_LIMIT))
    works, held, searched = await asyncio.to_thread(_search_works, app, cards, shown, q, limit)
    collector = getattr(app.state, "collector", None)
    scanned = collector.initial_scans_finished() if collector is not None else True
    return JSONResponse(
        {
            "query": " ".join(wanted),
            "works": works,
            "bodies": {"held": held, "searched": searched},
            "ready": bool(scanned and overview is not None),
        },
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/works/find", response_class=HTMLResponse)
async def works_find(request: Request) -> HTMLResponse:
    """The Works a description may mean (#6179), as rows under the front page's search: a model
    turns it into search words, the deck ranks its Works by them, the model picks
    (``work_finder``). With no answer from the model, the typed words alone rank them and the
    fragment says so. A POST, as it spends quota; it changes nothing. The page asks at every
    pause in the typing, so a request it has dropped stops, its model process too."""
    from . import routes_actions

    routes_actions._require_same_origin(request)
    app = request.app
    q = " ".join(str((await request.form()).get("q") or "").split())[: work_finder.MAX_QUERY_CHARS]
    # A secret is never shown to the model (#4610), nor searched for.
    refused = routes_actions._reserved_secret_refusal(q) is not None
    if refused or not search_words(q):
        return HTMLResponse("", headers={"Cache-Control": "no-cache"})
    finding = asyncio.create_task(_find_works(app, q))
    # The body is read, so the next message is the page leaving. `is_disconnected` never sees
    # it here: it gives the app's middleware no time to pass it on.
    gone = asyncio.create_task(request.receive())
    try:
        await asyncio.wait({finding, gone}, return_when=asyncio.FIRST_COMPLETED)
        if not finding.done():
            return HTMLResponse("")
        context = finding.result()
    finally:
        finding.cancel()
        gone.cancel()
    return get_templates(request).TemplateResponse(
        request,
        "partials/smart_find_rows.html",
        context,
        headers={"Cache-Control": "no-cache"},
    )


async def _find_works(app, q: str) -> dict:
    """What ``works_find`` draws for ``q``."""
    from .. import guess

    overview = getattr(getattr(app.state, "work_overview", None), "overview", None)
    cards = overview.cards if overview is not None else ()
    shown = (
        {row["work_id"]: row for row in population_rows(overview)} if overview is not None else {}
    )
    use_model = guess.guessing_enabled(app)

    async def ask(prompt: str) -> str | None:
        if not use_model:
            return None
        return await guess.ask(app, prompt, model=work_finder.MODEL, thinking=False)

    projects = dict.fromkeys(card.work_id.rpartition("#")[0].rpartition("/")[2] for card in cards)
    words = await ask(work_finder.words_prompt(q, projects))
    rows, _, _ = await asyncio.to_thread(
        _search_works,
        app,
        cards,
        shown,
        f"{q} {words or ''}",
        work_finder.POOL,
        work_finder.candidates,
    )
    reply = await ask(work_finder.pick_prompt(q, rows)) if words and rows else None
    return {
        "rows": [
            {**row, "href": work_href(f"github_issue:{row['ref']}")}
            for row in work_finder.picked(reply, rows)
        ],
        "model_off": not use_model,
        "model_failed": use_model and (not words or (bool(rows) and reply is None)),
    }


@router.get("/api/works/needs-you")
async def works_needs_you(
    request: Request,
    repo: str | None = None,
    finish: bool = True,
    max_age_hours: float | None = None,
) -> JSONResponse:
    """What needs the owner right now, short enough to speak from (#3773): the front page's
    Needs you section, ``?repo=owner/repo`` for one repository, ``?finish=0`` without the
    Works that wait only for Finish (#4832). From the overview already built, like
    ``/api/works/population``; ``ready`` is that read's flag too.

    ``?max_age_hours=24`` keeps only the Works that started waiting in that many hours
    (#4996) and adds ``older``, how many it left out; without it every Work is listed.
    """
    # Not above ten years: a larger one cannot be subtracted from now.
    if max_age_hours is not None and not 0 < max_age_hours <= 87600:
        raise HTTPException(status_code=400, detail="max_age_hours must be in (0, 87600]")
    service = getattr(request.app.state, "work_overview", None)
    overview = await service.current() if service is not None else None
    collector = getattr(request.app.state, "collector", None)
    since = None
    if max_age_hours is not None:
        since = datetime.now(UTC) - timedelta(hours=max_age_hours)
    rows, older = needs_you_rows(overview or WorkOverview(), repo, finish=finish, since=since)
    body: dict[str, Any] = {"count": len(rows), "works": rows}
    if since is not None:
        body["older"] = older
    body["ready"] = collector.initial_scans_finished() if collector is not None else True
    return JSONResponse(body, headers={"Cache-Control": "no-cache"})


async def _envelope(request: Request) -> list[dict[str, Any]]:
    """The envelope's rows (#4928), from the overview the top bar was last drawn from, so a
    read agrees with the owner's screen (built once when none is yet), less what the live
    opened record says was marked read since."""
    service = getattr(request.app.state, "work_overview", None)
    overview = None
    if service is not None:
        overview = service.overview if service.overview is not None else await service.current()
    control = getattr(request.app.state, "control_db", None)
    opened = await asyncio.to_thread(control.works_opened) if control is not None else {}
    return envelope_rows(overview, opened)


#: An envelope row's keys for marking it read, never in a reply (#4928).
_ENVELOPE_INTERNAL = frozenset({"work_id", "stopped"})


@router.get("/api/works/envelope")
async def works_envelope(request: Request) -> JSONResponse:
    """What the owner's envelope shows (#4928): the new Needs you Works not opened since
    they stopped, newest first, for the deck chat. Read-only: nothing is marked seen."""
    rows = [
        {key: value for key, value in row.items() if key not in _ENVELOPE_INTERNAL}
        for row in await _envelope(request)
    ]
    collector = getattr(request.app.state, "collector", None)
    return JSONResponse(
        {
            "count": len(rows),
            "works": rows,
            "ready": collector.initial_scans_finished() if collector is not None else True,
        },
        headers={"Cache-Control": "no-cache"},
    )


class EnvelopeSeen(BaseModel):
    # The Works to mark read, each as ``owner/repo#n`` (an envelope row's ``ref``).
    works: list[str] = Field(default_factory=list)
    # Every Work in the envelope instead, as its "Mark all read".
    all: bool = False
    # The deck chat's own session token. Never its key, which every chat can read.
    source: str = Field(alias="from")


@router.post("/api/works/envelope/seen")
async def works_envelope_seen(request: Request, body: EnvelopeSeen) -> JSONResponse:
    """Mark envelope Works read for the owner, who asked the deck chat to (#4928).

    The same record the envelope's own "Mark read" and opening a Work write, dated at the
    stop the envelope read showed rather than now: a Work that stopped again since stays
    new. Only the deck chat may ask, by its own session token, so no other chat can clear
    the owner's envelope. Only a Work the envelope holds is marked; any other named Work
    comes back in ``not_in_envelope``, and one whose record could not be written in
    ``failed``.
    """
    from . import routes_actions

    routes_actions._require_same_origin(request)
    state = get_state(request)
    key = state.session_key_for_token(body.source.strip())
    if key is None or not meta_chat.is_deck_chat(state, get_db(request), key):
        return JSONResponse(
            {"state": "refused", "detail": "Only the deck chat marks the envelope read."},
            status_code=403,
        )
    if not body.all and not body.works:
        raise HTTPException(status_code=400, detail="name works, or all: true")
    rows = await _envelope(request)
    held = {row["ref"].lower(): row for row in rows}
    wanted: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for text in [row["ref"] for row in rows] if body.all else body.works:
        ref, _ = _resolve(str(text))
        key = ref.source_key.lower() if ref is not None else str(text).strip().lower()
        if key not in held:
            missing.append(str(text))
        else:
            wanted.setdefault(held[key]["ref"], held[key])
    marked: list[str] = []
    failed: list[str] = []
    for ref_text, row in wanted.items():
        written = note_work_opened(request.app, row["work_id"], row["stopped"])
        (marked if written else failed).append(ref_text)
    return JSONResponse(
        {
            "marked": marked,
            "not_in_envelope": missing,
            "failed": failed,
            "left": len(rows) - len(marked),
        }
    )


# The status log's reads (#2751): a page of rows, and how far back the flap report looks.
STATUS_LOG_LIMIT = 500
STATUS_LOG_MAX = 5000
FLAP_WINDOW_S = 300
FLAP_LOOKBACK = timedelta(hours=24)
FLAP_ROWS = 50000


def _status_log_since(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="since is not an ISO time") from None
    # Stored stamps are UTC text, compared as text: another zone must be moved to UTC first.
    return when.astimezone(UTC) if when.tzinfo is not None else when.replace(tzinfo=UTC)


def _status_log_work(value: str | None) -> str | None:
    if not value:
        return None
    ref, _ = _resolve(value)
    if ref is None:
        raise HTTPException(status_code=400, detail="not a Work id")
    return ref.work_id


@router.get("/api/works/status-log")
async def works_status_log(
    request: Request,
    work: str | None = None,
    since: str | None = None,
    limit: int = STATUS_LOG_LIMIT,
) -> JSONResponse:
    """Every logged change of a Work's front-page status (#2751), oldest first: the newest
    ``limit`` rows, of one Work (``work``: a Work id or ``owner/repo#n``) and after ``since``
    when given. Read-only, from this deck's control DB."""
    control = get_control_db(request)
    work_id = _status_log_work(work)
    rows = await asyncio.to_thread(
        control.work_status_log,
        work_id=work_id,
        since=_status_log_since(since),
        limit=max(1, min(limit, STATUS_LOG_MAX)),
    )
    return JSONResponse(
        {"work_id": work_id, "rows": [row.as_dict() for row in rows]},
        headers={"Cache-Control": "no-cache"},
    )


#: The status-log rows one activity read keeps, the newest.
ACTIVITY_ROWS = 5000


@router.get("/api/activity")
async def activity(
    request: Request, since: str, repo: str | None = None, merged_since: str | None = None
) -> JSONResponse:
    """What happened after ``since`` (#4829): merged pull requests, closed issues, new Works
    and Works that started needing the owner, each with its title. Read from the webhook
    streams and the Work status log only, never GitHub; ``repo`` keeps one repository.
    A reader that goes on from its last read passes that as ``since`` and its first as
    ``merged_since``: then a merge whose notice came late is not missed (#5767)."""
    start = _status_log_since(since)
    now = datetime.now(UTC)
    if start is None:
        raise HTTPException(status_code=400, detail="since is required")
    if start < now - activity_report.MAX_LOOKBACK:
        raise HTTPException(status_code=400, detail="since is more than 7 days ago")
    webhooks = get_config(request).github_webhook
    control = get_control_db(request)

    def status_rows() -> tuple[list, str]:
        try:
            rows = control.work_status_activity(
                since=start, limit=ACTIVITY_ROWS + 1, repo=repo or ""
            )
        except sqlite3.Error as exc:
            logger.warning("activity: status log unreadable: %s", exc)
            return [], "unreadable"
        if len(rows) > ACTIVITY_ROWS:
            return rows[1:], "partial"
        return rows, ""

    github, (points, status_log) = await asyncio.gather(
        asyncio.to_thread(
            activity_report.read_github,
            webhooks.path,
            start,
            repo or "",
            _status_log_since(merged_since) if merged_since else None,
        ),
        asyncio.to_thread(status_rows),
    )
    # ``current()``, not ``.overview``: before the first pass that is None, and every title
    # and ``still_needs_you`` would be missing (#4840 helpers).
    service = getattr(request.app.state, "work_overview", None)
    current = await service.current() if service is not None else None
    collector = getattr(request.app.state, "collector", None)
    # Before every account's first scan the overview is empty or short: an empty Needs you
    # then is not knowledge that nothing needs the owner (#4840 review).
    ready = current is not None and (
        collector.initial_scans_finished() if collector is not None else True
    )
    overview = current or WorkOverview()
    titles: dict[str, str] = {card.work_id: card.title for card in overview.cards}
    needing: set[str] = set()
    for item in overview.front.needs_you:
        # The log keys a folded parent's row on the parent, its row's actor is the child.
        for card in (item.card, item.actor):
            needing.add(card.work_id)
            titles.setdefault(card.work_id, card.title)
    body = activity_report.report(
        start,
        now,
        github,
        points,
        titles=titles,
        needs_you_now=needing if ready else None,
        repo=repo or "",
    )
    return JSONResponse(
        activity_report.with_caveats(
            body, status_log=status_log, streams_off=not webhooks.enabled, ready=ready
        ),
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/api/works/status-log/flaps")
async def works_status_flaps(
    request: Request,
    work: str | None = None,
    since: str | None = None,
    within: int = FLAP_WINDOW_S,
) -> JSONResponse:
    """Each short trip a Work made within ``within`` seconds (#2751, ``flaps``): a visit
    into Needs you, an absence from it, or a bounce somewhere and back. Looks at the last 24
    hours unless ``since`` says otherwise."""
    control = get_control_db(request)
    start = _status_log_since(since) or datetime.now(UTC) - FLAP_LOOKBACK
    rows = await asyncio.to_thread(
        control.work_status_log, work_id=_status_log_work(work), since=start, limit=FLAP_ROWS
    )
    found = flaps(rows, within=timedelta(seconds=max(0, within)))
    return JSONResponse(
        {"since": start.isoformat(), "within": within, "count": len(found), "flaps": found},
        headers={"Cache-Control": "no-cache"},
    )


#: How long ``/works/<id>/chat`` waits for a starting Work's chat before the Work page (#3590).
WORK_CHAT_WAIT_S = 15.0
WORK_CHAT_POLL_S = 0.5


@router.get("/works/{work_id:path}/chat")
async def work_chat(request: Request, work_id: str) -> RedirectResponse:
    """The Work's deck-started chat, as soon as it exists; else the Work page (#3590).

    The New work receipt links here because the chat does not exist when it is drawn. A
    Work the Work Controller started opens the chat its start recorded, on its current leg
    (#5886). Else, for a Work started before the cutover, the chat is found by its session
    token: the one its start recorded under the Work's start id (an early start's), else the
    start id itself. A start under way is waited for a little, reading only this process's
    own state; one refused, or none, is the Work page.
    """
    ref, _canonical = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    state = get_state(request)
    db = get_control_db(request)
    start_id = start_action_id(ref.work_id)

    def chat_path() -> str:
        if main := controller_chat_link(state, ref.repository, ref.number):
            return main[1]
        # The early start's token, then the start id: a usual start after a refused early
        # one runs under the start id.
        claimed = db.start_spare_claim(start_id)
        for token in (claimed[0] if claimed else "", start_id):
            key = state.session_key_for_token(token) if token else None
            if key and key in state.sessions:
                return state.chat_path_for_session(key)
        return ""

    loop = asyncio.get_running_loop()
    deadline = loop.time() + WORK_CHAT_WAIT_S
    while True:
        found = chat_path()
        if found:
            break
        press = db.work_action(start_id)
        if press is None or loop.time() >= deadline:
            break
        if press is not None and press.state == "failed":
            break
        await asyncio.sleep(WORK_CHAT_POLL_S)
    response = RedirectResponse(found or work_href(ref.work_id), status_code=303)
    response.headers["Cache-Control"] = "no-store"
    return response


# How much of the agent's last message an opened row shows (#5341); the chat has the rest.
INBOX_LAST_TEXT_CHARS = 280


@router.get("/works/{work_id:path}/questions", response_class=HTMLResponse)
async def work_questions(request: Request, work_id: str) -> HTMLResponse:
    """The Work page's open question boxes (#5400), as its front-page row draws them."""
    from .. import step_questions

    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    state = get_state(request)
    db = getattr(request.app.state, "db", None)
    # The card only says which chats ask; each box is read live. So the last pass will do
    # when it finds every chat the page named (#5785), and a whole build when it does not.
    detail = await load_held_detail(request.app, ref)
    asks = _open_asks(request, ref, detail.card) if detail is not None else []
    shown = {key for key, _title, _question, interaction in asks if interaction is not None}
    if not shown or not shown.issuperset(request.query_params.getlist("chat")):
        detail = await load_work_detail(request.app, ref, wait_for_issue=False)
        asks = _open_asks(request, ref, detail.card if detail is not None else None)
    boxes = []
    for key, _title, _question, interaction in asks:
        if interaction is not None:
            chat_id = state.chat_identity_key(key)
            advice = step_questions.advice_for(db, chat_id, interaction, leg=key) if db else {}
            boxes.append({"session_key": key, "interaction": interaction, "advice": advice})
    response = get_templates(request).TemplateResponse(
        request, "partials/work_questions.html", {"boxes": boxes}
    )
    response.headers["Cache-Control"] = "no-cache"
    return response


def _row_parts(app: Any, ref: WorkRef) -> tuple:
    """The Works waiting for the person on this Work's row, as the last pass has them."""
    overview = getattr(getattr(app.state, "work_overview", None), "overview", None)
    return waiting_parts(overview.front.needs_you, ref.work_id) if overview is not None else ()


@router.get("/works/{work_id:path}/later", response_class=HTMLResponse)
async def work_later_panel(request: Request, work_id: str) -> HTMLResponse:
    """What Later on an Inbox card opens (#6113): the times to put the Work off to, and on an
    epic's or a map's card the parts that wait for the person, all put off together. Reads
    only."""
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    rows = _row_parts(request.app, ref)
    response = get_templates(request).TemplateResponse(
        request,
        "partials/work_later_panel.html",
        {
            "rows": rows,
            "href": work_href(ref.work_id),
            "later": _later_parts(request.app, [row.card for row in rows]),
        },
    )
    response.headers["Cache-Control"] = "no-cache"
    return response


@router.get("/works/{work_id:path}/inbox", response_class=HTMLResponse)
async def work_inbox_panel(request: Request, work_id: str) -> HTMLResponse:
    """A Needs you row opened in place on the front page (#5341): fetched when it opens.

    What the Work is (its summary), the agent's last message cut short, the question in full,
    and its answer: each open question box as the chat page draws it, sent to the same
    ``/sessions/<key>/interaction``, and for a question asked in the chat a reply bound to that
    chat and question, sent to ``/works/<id>/message``. Reads only; nothing here sends.
    """
    from .. import step_questions

    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    if other_deck_work(request.app, ref) is not None:
        # Another deck's Work is read only (#3834): its page says so and offers Take over.
        raise HTTPException(status_code=409, detail="another deck runs this Work")
    detail = await load_work_detail(request.app, ref, wait_for_issue=False)
    if detail is None:
        raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
    # Opening the row is reading the Work: it is no longer new, as when this tap opened its
    # chat (#2512). Not a visit for Recently opened: that would draw the Work again above the
    # row being read, and the page would move under it.
    note_work_opened(request.app, ref.work_id)
    state = get_state(request)
    db = getattr(request.app.state, "db", None)
    boxes = []
    asked = []
    for key, title, question, interaction in _open_asks(request, ref, detail.card):
        if interaction is None:
            asked.append((key, title, question))
            continue
        chat_id = state.chat_identity_key(key)
        advice = (
            step_questions.advice_for(db, chat_id, interaction, leg=key) if db is not None else {}
        )
        boxes.append({"session_key": key, "interaction": interaction, "advice": advice})
    target = detail.message_target
    reply = _row_question(detail)
    question = reply.question if reply is not None and reply.question else ""
    if not question:
        question = next((q for key, _title, q in asked if reply and key == reply.session_key), "")
    if not question and asked:
        question = asked[0][2]
    # The chat the row speaks of: the one answered, else the first asking, else the one a
    # message would go to, else the one the row itself opens on a phone.
    speaking = (
        reply.session_key
        if reply
        else (boxes[0]["session_key"] if boxes else (target.session_key if target else ""))
    )
    if not speaking and detail.open_chat is not None:
        speaking = detail.open_chat[0]
    chat = next(
        (c for c in detail.chats if speaking and _same_chat(detail, c.session_key, speaking)),
        None,
    )
    # Plain words, as a one-line row shows a chat's text: no markdown marks (#5341).
    last_text = plain_words(chat.last_text or "", INBOX_LAST_TEXT_CHARS) if chat else ""
    resolution = detail.resolution
    summary = ""
    if resolution is not None:
        summary = next((text for _name, _heading, text in resolution.parts() if text.strip()), "")
    # An epic that leads with its own question still waits on its parts too (#6113).
    parts = [row.card for row in _row_parts(request.app, ref) if row.card.work_id != ref.work_id]
    response = get_templates(request).TemplateResponse(
        request,
        "partials/work_inbox_panel.html",
        {
            "detail": detail,
            "attention": detail.attention,
            "summary": summary,
            "last_text": last_text,
            "chat": chat,
            "question": question,
            "boxes": boxes,
            "reply": reply,
            "unanswerable": bool(asked) and reply is None,
            "later": _later_parts(request.app, [detail.card, *parts]),
        },
    )
    response.headers["Cache-Control"] = "no-cache"
    return response


async def work_page_view(
    request: Request, ref: WorkRef, *, times: StepTimes | None = None
) -> dict[str, Any] | None:
    """What ``partials/work_body.html`` draws a Work from, for its own page and for its chat's
    page (#6187), or None when nothing on this deck names it."""
    # Read before the build, so a change landing during it moves the key past it (#3228).
    before = work_page_key(request.app, ref, ())
    revisions = _revision_reader(request.app.state.app_state)
    # Drawn at once from the last front-page pass where one holds the Work (#5785); the stream
    # then builds it afresh and sends what moved. A whole build of a busy deck takes seconds.
    detail = await load_held_detail(request.app, ref, times=times)
    held = detail is not None
    if detail is None:
        detail = await load_work_detail(request.app, ref, times=times, wait_for_issue=False)
    if detail is None:
        return None
    if times:
        times.begin("held.sections" if held else "sections")
    sections = render_work_sections(get_templates(request), detail)
    # A whole build is the stream's first one (#3228): stored for every tab, so a stream
    # connecting while nothing moved builds nothing. One drawn from the last pass is not
    # stored, so the stream makes its own. Either way the stream is told each section's
    # digest, so it sends only the sections that changed.
    if not held:
        if times:
            times.begin("store")
        line = detail.line
        work_page_builds(request.app).store(
            ref,
            before,
            revisions,
            detail,
            {name: (SECTION_INPUTS[name](detail, line), html) for name, html in sections},
        )
    signature = _section_signature(sections)
    return {
        "detail": detail,
        "sections": sections,
        "signature": signature,
        "stream_url": "/events/works/"
        + quote(ref.work_id, safe=":")
        + "?"
        + urlencode({"sig": signature, **({"chat": "1"} if held else {})}),
        "rename_url": work_href(ref.work_id) + "/title",
        "title_max": MAX_TITLE,
        # Always offered (#5785): whether the Work has a checkout here is asked of git only
        # when the fold opens, and it says so when there is none.
        "diff_url": _diff_url(ref),
        "background_url": _background_url(ref),
    }


# A Work the last front-page pass does not hold is built whole, which can take seconds on a
# busy deck: past this the chat opens without it.
CHAT_PAGE_WORK_S = 2.0


async def chat_page_work(request: Request, work_id: str, page: StepTimes) -> dict[str, Any] | None:
    """The Work its chat's page carries (#6187), or None: another deck's Work is read only and
    has its own page. A Work that cannot be drawn never keeps its chat from opening."""
    ref, _ = _resolve(work_id)
    if ref is None or other_deck_work(request.app, ref) is not None:
        page.embedded = "invalid" if ref is None else "other_deck"
        return None
    times = StepTimes()
    times.begin("lookup")
    deadline = asyncio.timeout(CHAT_PAGE_WORK_S)
    try:
        async with deadline:
            view = await work_page_view(request, ref, times=times)
        times.begin("absent" if view is None else "body")
        if view is None:
            return None
        card = view["detail"].card
        return {
            "html": get_templates(request).get_template("partials/work_body.html").render(view),
            "stream_url": view["stream_url"],
            "title": f"{card.source_label} · {card.title} · agentdeck",
        }
    except Exception:
        outcome = "deadline" if deadline.expired() else "error"
        page.embedded = times.trace(interrupted=True) + f" outcome={outcome}"
        logger.exception(
            "chat page opened without its Work %s elapsed=%.0fms %s",
            work_id,
            times.total_ms,
            page.summary(),
        )
        return None
    finally:
        if not page.embedded:
            page.embedded = times.trace()


async def chat_work_events(
    request: Request, work_id: str, sig: str, *, name_chat: bool = False, retry_s: float = 30.0
) -> AsyncIterator[str]:
    """The Work's sections on its chat's own stream (#6187). A build that fails is logged and
    tried again after ``retry_s``; the chat's events go on meanwhile."""
    ref, _ = _resolve(work_id)
    sent = _parse_section_signature(sig)
    while ref is not None:
        try:
            async for event in _work_stream(request, ref, sent, name_chat=name_chat):
                yield event
            return
        except Exception:
            logger.exception("Work %s stopped updating on its chat's page", work_id)
        await asyncio.sleep(retry_s)


@router.get("/works/{work_id:path}", response_class=HTMLResponse)
async def work_page(request: Request, work_id: str) -> HTMLResponse:
    ref, canonical = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    if not canonical:
        return RedirectResponse(work_href(ref.work_id), status_code=307)
    times = StepTimes(getattr(request.state, "received_at", None))
    # Another deck's Work, read only, with Take over (#3834): also one this deck ran before
    # the issue went to the other deck, whose stopped chats stay in the chat list.
    other = other_deck_work(request.app, ref)
    if other is not None:
        response = get_templates(request).TemplateResponse(
            request, "work_other_deck.html", {"other_deck": other}
        )
        response.headers["Cache-Control"] = "no-cache"
        return response
    view = await work_page_view(request, ref, times=times)
    if view is None:
        raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
    times.begin("render")
    note_work_opened(request.app, ref.work_id)
    note_work_visited(request.app, ref.work_id)
    response = get_templates(request).TemplateResponse(
        request,
        "work.html",
        # Opened just now: the top bar's list leaves it out before the rebuild has (#3289).
        {**view, "seen_now": (ref.work_id,)},
    )
    times.lap("render")
    response.headers["Cache-Control"] = "no-cache"
    response.headers["Server-Timing"] = times.server_timing()
    if times.total_ms > SLOW_WORK_PAGE_MS:
        logger.warning(
            "slow work page %s total=%.0fms %s", ref.work_id, times.total_ms, times.summary()
        )
    return response


# A Work page's live sections (#3228). At most one build of the Work per this many seconds
# per page.
WORK_PAGE_MIN_INTERVAL_S = 3.0
LIVE_SECTIONS = frozenset(WORK_SECTIONS)


def _digest(html: str) -> str:
    return hashlib.sha1(html.encode(), usedforsecurity=False).hexdigest()[:12]


def _section_signature(sections: list[tuple[str, str]]) -> str:
    return ".".join(f"{name}-{_digest(html)}" for name, html in sections if name in LIVE_SECTIONS)


def _parse_section_signature(value: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for item in value.split(".")[: len(LIVE_SECTIONS)]:
        name, _, digest = item.partition("-")
        if name in LIVE_SECTIONS and len(digest) == 12:
            found[name] = digest
    return found


def _dates(app) -> dict[str, WorkDate]:
    """Every Work's date (#5766) as the last pass read them, so a page agrees with the list."""
    return (getattr(app.state, "work_dates_read", None) or ({}, None))[0]


def _own_records(app, ref: WorkRef, card: Any = None) -> tuple:
    """What only this Work's page shows from the control database: its resolution, live check,
    last action press, date, screenshots and timeline. Each a small read, so a key read stays
    cheap."""
    control = getattr(app.state, "control_db", None)
    if control is None:
        return ()
    presses = control.load_work_actions(ref.work_id, limit=1)
    return (
        control.work_resolution(ref.work_id),
        control.work_live_check(ref.work_id),
        presses[0] if presses else None,
        _dates(app).get(ref.work_id),
        # Where a person moved a wayfinder map's boxes (#3627), so every open page redraws,
        # and a map's GitHub reads a webhook dropped, so its arrows and fog follow.
        tuple(sorted(control.wayfinder_layout(ref.work_id).items())),
        wayfinder_map.generation(),
        # The strip itself (#4992), so it follows an edit, a delete or a late rendering of
        # whichever comment it comes from (#4993 helpers).
        work_screenshots(app, ref),
        # The newest row of each record the timeline tells (#5948), so it follows them.
        control.work_timeline_mark(ref.work_id, ref.repository, ref.number),
        # And its finished test runs, kept in a file beside the job queue (#5950).
        run_evidence_mark(app, ref.work_id),
    )


def work_page_key(app, ref: WorkRef, chat_keys: tuple[str, ...]) -> tuple:
    """A cheap key that moves whenever this Work's page may need building again (#3228).

    The Work's card on the overview (``WorkCard.revision``: its board card, review, release
    record, Runs and jobs, which the overview rebuilds only for the Works whose inputs moved),
    its own chats' change numbers, and the records only its page shows (``_own_records``). A
    change to another Work moves none of them. A Work the overview does not list has no card,
    so for it every ``work_inputs`` and ``reviews`` change counts instead. A parent issue's
    Work also moves with any sub-issue's Work folded into its front-page row (#3622).
    """
    service = getattr(app.state, "work_overview", None)
    overview = getattr(service, "overview", None)
    card = None
    if overview is not None:
        card = next((card for card in overview.cards if card.work_id == ref.work_id), None)
    state = app.state.app_state
    revision = getattr(state, "session_revision", None)
    # Three parts, read by place (``WorkPageBuilds.store``): the tree's revision goes with the
    # card's, in the first.
    return (
        (
            card.revision
            if card is not None
            else ("unlisted", state.bus.revision(WORK_INPUTS_TOPIC, REVIEWS_TOPIC)),
            tree_revision(overview, ref.work_id),
        ),
        tuple(revision(key) for key in chat_keys) if revision is not None else (),
        _own_records(app, ref, card),
    )


def _revision_reader(state) -> Any:
    """``state.session_revision`` as it is now, for chats named only later."""
    revision = getattr(state, "session_revision", None)
    revisions = getattr(state, "_session_revisions", None)
    if revision is None:
        return lambda key: None
    if revisions is None:
        return revision
    frozen, epoch = dict(revisions), getattr(state, "_sessions_epoch", 0)
    return lambda key: (epoch, frozen.get(key, 0))


def _chat_keys(detail) -> tuple[str, ...]:
    return tuple(
        sorted({leg for chat in detail.chats for leg in (chat.legs or (chat.session_key,))})
    )


@dataclass(frozen=True)
class WorkPageBuild:
    """One build of a Work page's live sections: the key it was built at, the chats that key
    follows, and each section's digest and markup."""

    key: tuple
    chat_keys: tuple[str, ...]
    sections: dict[str, tuple[str, str]]
    # ``render_changed_sections``' record: each section's inputs and markup, for the next build.
    inputs: dict[str, tuple[tuple, str]] = field(default_factory=dict, compare=False)
    # The Work's card, for its chat's page when the front page has dropped the Work (#5683).
    card: Any = field(default=None, compare=False)
    # The chat a desktop opens beside the page, ``(session key, path)``, or None.
    open_chat: tuple[str, str] | None = None


class WorkPageBuilds:
    """Each Work page built once per change for every tab and the page load (#3228).

    ``current`` hands back the last build while its key is still the Work's key now; otherwise
    one caller builds and the others wait for that build. Bounded: a Work nobody has opened in
    a while is the first to go.
    """

    MAXSIZE = 64

    def __init__(self) -> None:
        self._builds: OrderedDict[str, WorkPageBuild] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}

    def store(self, ref: WorkRef, before: tuple, revisions, detail, rendered) -> WorkPageBuild:
        """Keep a build, keyed by what was read *before* it (``before``, ``revisions``), so a
        change landing during the build moves the key past it. ``rendered`` is
        ``render_changed_sections``' ``name -> (inputs, html)``: the next build re-renders
        only the sections whose inputs moved."""
        chat_keys = _chat_keys(detail)
        build = WorkPageBuild(
            key=(before[0], tuple(map(revisions, chat_keys)), before[2]),
            chat_keys=chat_keys,
            sections={
                name: (_digest(html), html)
                for name, (_inputs, html) in rendered.items()
                if name in LIVE_SECTIONS
            },
            inputs=dict(rendered),
            card=detail.card,
            open_chat=detail.open_chat,
        )
        self._builds[ref.work_id] = build
        self._builds.move_to_end(ref.work_id)
        while len(self._builds) > self.MAXSIZE:
            old, _ = self._builds.popitem(last=False)
            self._locks.pop(old, None)
        return build

    async def current(self, app, ref: WorkRef, templates) -> WorkPageBuild | None:
        lock = self._locks.setdefault(ref.work_id, asyncio.Lock())
        async with lock:
            build = self._builds.get(ref.work_id)
            if build is not None and build.key == work_page_key(app, ref, build.chat_keys):
                self._builds.move_to_end(ref.work_id)
                return build
            before = work_page_key(app, ref, ())
            revisions = _revision_reader(app.state.app_state)
            detail = await load_work_detail(app, ref, wait_for_issue=False)
            if detail is None:
                return None
            work_counter.count(work_counter.WORK_PAGE_BUILD)
            rendered = render_changed_sections(
                templates,
                detail,
                names=sorted(LIVE_SECTIONS, key=WORK_SECTIONS.index),
                previous=build.inputs if build is not None else {},
            )
            return self.store(ref, before, revisions, detail, rendered)


def work_page_builds(app) -> WorkPageBuilds:
    builds = getattr(app.state, "work_page_builds", None)
    if builds is None:
        builds = app.state.work_page_builds = WorkPageBuilds()
    return builds


def _open_chat_event(chat: tuple[str, str] | None) -> str:
    """The chat a Work opens into, for the desktop to check its own choice by (#5785)."""
    if chat is None:
        return "<i></i>"
    return f'<i data-key="{escape(chat[0])}" data-href="{escape(chat[1])}"></i>'


async def _work_stream(
    request: Request, ref: WorkRef, sent: dict[str, str], *, name_chat: bool = False
) -> AsyncIterator[str]:
    """A Work page's sections, each sent only when it changed (#3228).

    Wakes on the topics a card reads (``WorkOverviewService.TOPICS``) and ``works``, at most
    every ``WORK_PAGE_MIN_INTERVAL_S``, and reads ``work_page_key``. Only when that moved does
    it ask ``WorkPageBuilds`` for the Work, which builds it once for every tab. A connect asks
    at once: the page load stored its own build, so a page nothing moved under costs no build,
    and a change that landed in between is sent. No timer: a quiet Work sends only the ping.

    ``name_chat``: the page was drawn from the last front-page pass (#5785), so its choice of
    chat is as old as that; the first build sends its own choice once, as ``work-chat``.
    """
    from .routes_sse import HEARTBEAT_S, format_sse

    state = get_state(request)
    templates = get_templates(request)
    loop = asyncio.get_running_loop()
    builds = work_page_builds(request.app)
    build: WorkPageBuild | None = None
    asked_at = 0.0
    # When the stream last sent its reader anything: a busy deck wakes it every few seconds,
    # so the ping goes by this, not only by a quiet ``HEARTBEAT_S``.
    sent_at = loop.time()
    topics = (*WorkOverviewService.TOPICS, WORKS_TOPIC)
    with state.bus.subscribe(*topics) as sub:
        while True:
            if await request.is_disconnected():
                break
            if build is None or work_page_key(request.app, ref, build.chat_keys) != build.key:
                build = await builds.current(request.app, ref, templates)
                asked_at = loop.time()
                for name, (digest, html) in (build.sections if build is not None else {}).items():
                    if sent.get(name) != digest:
                        sent[name] = digest
                        sent_at = loop.time()
                        yield format_sse(f"work-{name}", html)
                if name_chat and build is not None:
                    name_chat = False
                    sent_at = loop.time()
                    yield format_sse("work-chat", _open_chat_event(build.open_chat))
            if loop.time() - sent_at >= HEARTBEAT_S:
                sent_at = loop.time()
                yield ": ping\n\n"
            try:
                await asyncio.wait_for(sub.get(), timeout=HEARTBEAT_S)
            except TimeoutError:
                continue
            await asyncio.sleep(max(0.0, asked_at + WORK_PAGE_MIN_INTERVAL_S - loop.time()))
            while sub.get_nowait() is not None:
                pass
            sub.changed_topics()


@router.get("/events/works/{work_id:path}")
async def work_events(
    request: Request, work_id: str, sig: str = "", chat: bool = False
) -> StreamingResponse:
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    return StreamingResponse(
        _work_stream(request, ref, _parse_section_signature(sig), name_chat=chat),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _diff_url(ref: WorkRef) -> str:
    return "/partials" + work_href(ref.work_id) + "/diff"


def _background_url(ref: WorkRef) -> str:
    return "/partials" + work_href(ref.work_id) + "/background"


@router.get("/partials/works/{work_id:path}/background", response_class=HTMLResponse)
async def work_background_list(request: Request, work_id: str) -> HTMLResponse:
    """What the Work's chats have running or scheduled, read when its fold opens (#6137)."""
    ref, canonical = _resolve(work_id)
    if ref is None or not canonical:
        raise HTTPException(status_code=404, detail="not a canonical Work id")
    listed = await work_background(request.app, ref)
    if listed is None:
        raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
    return get_templates(request).TemplateResponse(
        request,
        "partials/background_list.html",
        {"listed": listed, "refresh_url": _background_url(ref), "owner": "this Work"},
    )


@router.get("/partials/works/{work_id:path}/diff", response_class=HTMLResponse)
async def work_diff(request: Request, work_id: str) -> HTMLResponse:
    """The Work's pending change, read when its Diff fold opens (#2379).

    The same fragment a chat's diff pane shows, over every checkout the Work's workspace
    knows about rather than one chat's: a person reading a Work should not have to open
    the right chat first. Like the chat's, it is never on a stream, because it runs git.
    """
    ref, canonical = _resolve(work_id)
    if ref is None or not canonical:
        raise HTTPException(status_code=404, detail="not a canonical Work id")
    detail = await load_work_detail(request.app, ref, workspace=True)
    if detail is None:
        raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
    reader = request.app.state.worktree_diff
    wait = request.query_params.get("refresh") == "wait"
    read = []
    checkouts = work_checkouts(detail.workspace)
    # A worktree a chat made for its branch without registering it is found through
    # git, by the pull request's head branch (#2993).
    pulls = [
        pull
        for repo in (detail.workspace.repositories if detail.workspace else ())
        for pull in repo.pull_requests
    ]
    # A pull request in a repository the Work has no checkout of, as when the issue is on
    # one repository and the code in another, is looked for from a local clone (#3129).
    covered = {
        repo.repository.lower()
        for repo in (detail.workspace.repositories if detail.workspace else ())
        if any(item.observation.exists for item in (*repo.worktrees, *repo.cwds))
    }
    from ..chat_start import pull_request_clones

    clones = await pull_request_clones(request.app, pulls, covered)
    found = await reader.pull_request_checkouts(
        [path for path, _pull in checkouts], pulls, clones=clones
    )
    for path, pull in (*checkouts, *found):
        diff = await reader.read(
            path,
            pull_request_base=pull.base_branch if pull else None,
            pull_request_repo=pull.repository if pull else None,
            await_refresh=wait,
        )
        read.append((diff, pull))
    shown = [item for item in read if not item[0].is_empty] or read[:1]
    return get_templates(request).TemplateResponse(
        request,
        "partials/session_diff.html",
        {
            "diffs": [diff for diff, _pull in shown],
            "pulls": [pull for _diff, pull in shown],
            "checkouts": len(read),
            "owner": "this Work",
            "refresh_url": _diff_url(ref) + "?refresh=wait",
            "refreshing": any(diff.refreshing for diff, _pull in read),
        },
    )


def _message_receipt(
    request: Request,
    *,
    text: str,
    target=None,
    state: str,
    status_code: int = 200,
    issue_post=None,
    finished: Sequence[str] = (),
) -> HTMLResponse:
    response = get_templates(request).TemplateResponse(
        request,
        "partials/work_message_receipt.html",
        {
            "text": text,
            "target": target,
            "state": state,
            "issue_post": issue_post,
            "finished": list(finished),
        },
    )
    response.status_code = status_code
    response.headers["X-AgentDeck-Action-State"] = state
    return response


@dataclass(frozen=True)
class _RowQuestion:
    """The chat question a front-page row's reply answers (#5341)."""

    session_key: str  # where the reply goes: the Work's message target
    question_key: str  # which question, as ``expect_question`` carries it
    question: str


def _same_chat(detail: Any, one: str, other: str) -> bool:
    """Whether two session keys are one chat: the same key, or legs of one of the Work's."""
    if one == other:
        return True
    return any({chat.session_key, *chat.legs} >= {one, other} for chat in detail.chats)


def _row_question(detail: Any) -> _RowQuestion | None:
    """The chat question a row's reply can answer, or None (#5341).

    A question Deckhand or the chat's open-question row raised
    (``WorkAttention.question_key``), only when the message target is that chat: a reply sent
    elsewhere would not answer it.
    """
    target = detail.message_target
    if target is None or not target.session_key:
        return None
    if target.answer and target.question_key:
        question = next(
            (
                item.question
                for item in detail.card.attention
                if item.question_key == target.question_key
            ),
            "",
        )
        return _RowQuestion(target.session_key, target.question_key, question)
    return None


#: How many row answers ``_answers_shown_question`` remembers passing, so a Retry of one whose
#: reply was lost reaches the send's own replay fence instead of being refused (#5341).
ROW_ANSWERS_KEPT = 500


def _passed_row_answers(app: Any) -> collections.OrderedDict[str, str]:
    """Row answers that passed, by action id, with the chat each was sent to."""
    passed = getattr(app.state, "row_answers_passed", None)
    if passed is None:
        passed = collections.OrderedDict()
        app.state.row_answers_passed = passed
    return passed


def _answers_shown_question(detail: Any, form: Any) -> bool:
    """Whether a row's answer still goes to the chat and question its panel showed (#5341).

    ``expect_chat`` is the chat the panel named, compared as a chat rather than a leg, so a
    chat that moved to a new leg is still the same one; ``expect_question`` is the question's
    identity (``_row_question``). An unknown identity on either side refuses: a guess could
    send the answer to another question.
    """
    expect_chat = str(form.get("expect_chat") or "").strip()
    expect_question = str(form.get("expect_question") or "").strip()
    shown = _row_question(detail)
    if not expect_chat or not expect_question or shown is None:
        return False
    if shown.question_key != expect_question:
        return False
    return _same_chat(detail, shown.session_key, expect_chat)


@router.post("/works/{work_id:path}/message", response_class=HTMLResponse)
async def work_message(request: Request, work_id: str) -> HTMLResponse:
    """Message this Work (#2218): the deck, not the operator, picks the chat it goes to.

    The target is chosen when the message is sent (``work_story.message_target``), then the
    send is the chat's own: the same route, the same refusals, the same queue behind a
    running turn. A refusal comes back in words and keeps what was typed.
    """
    from . import routes_actions

    routes_actions._require_same_origin(request)
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    detail = await load_work_detail(request.app, ref)
    if detail is None:
        raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
    target = detail.message_target
    if target is None:
        return _message_receipt(
            request,
            text="No chat in this Work can take a message right now.",
            state="refused",
            status_code=409,
        )
    form = await request.form()
    if "expect_chat" in form:
        # A front-page row's answer (#5341) is for the question it showed: one that changed,
        # was answered elsewhere or moved to another chat refuses, before anything is sent,
        # so a "Yes" never reaches a different question. A Retry of an answer the chat already
        # took goes on: the send's own fence by action id says it was taken, rather than
        # "changed" saying it was not. Only an answer the chat took counts (recorded below,
        # after the send), and only to the same chat: that fence is the chat's own.
        row_action = str(form.get("client_action_id") or "")
        passed = _passed_row_answers(request.app)
        first = passed.get(row_action, "") if row_action else ""
        if not (first and _same_chat(detail, first, target.session_key)):
            if not _answers_shown_question(detail, form):
                response = _message_receipt(
                    request,
                    text=(
                        "Not sent: the question changed. Tap the row to shut it, then open "
                        "it again to see the new one."
                    ),
                    target=target,
                    state="refused",
                    status_code=409,
                )
                # The row's field, and only it, may then shut without its text (#5341).
                response.headers["X-AgentDeck-Question-Changed"] = "1"
                return response
    if str(form.get("post_to_issue") or "").strip():
        # A ticked box here posts to this Work's issue, whichever chat takes the message; the
        # chat route checks that chat is still one of the Work's (#2416).
        request.state.issue_post_work = ref
    try:
        sent = await routes_actions.inject_message(request, target.session_key)
    except HTTPException as exc:
        return _message_receipt(
            request,
            text=f"Not sent: {exc.detail}",
            target=target,
            state="refused",
            status_code=exc.status_code if 400 <= exc.status_code < 500 else 409,
        )
    action = sent.headers.get("X-AgentDeck-Action-State", "")
    if sent.status_code != 202 or not action:
        # An answer that is not a send is never reported as one. A chat whose folder is
        # gone now resumes in its repository (#2524), so nothing answers this way today.
        return _message_receipt(
            request,
            text="Not sent.",
            target=target,
            state="refused",
            status_code=409,
        )
    if "expect_chat" in form and row_action:
        passed[row_action] = target.session_key
        while len(passed) > ROW_ANSWERS_KEPT:
            passed.popitem(last=False)
    text = "Queued behind the current turn" if action == "queued" else "Sent"
    return _message_receipt(
        request,
        text=text,
        target=target,
        state=action,
        status_code=202,
        issue_post=getattr(request.state, "issue_post_outcome", None),
    )


# A press's client action id: what the page's action timing generates (``action_timing.js``).
_ACTION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_GH_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class PressAnswer:
    """What became of one press, for the page's receipt or a chat's JSON (#4643)."""

    text: str
    state: str = "refused"
    status_code: int = 409


def _answer_receipt(request: Request, answer: PressAnswer) -> HTMLResponse:
    return _message_receipt(
        request, text=answer.text, state=answer.state, status_code=answer.status_code
    )


def _pressed_answer(press: WorkActionPress) -> PressAnswer:
    """The answer to a press whose action id was already used: what that press did."""
    if press.state == "sent":
        return PressAnswer(f"Already sent: {press.result or press.label}", "sent", 200)
    if press.state == "failed":
        return PressAnswer(f"{press.label} was not sent: {press.result}".rstrip(": "))
    return PressAnswer(
        f"{press.label} may already have been sent, so it was not sent again.", "uncertain", 202
    )


def _not_again(label: str, how: str, age: float) -> PressAnswer:
    """The refusal of a press that repeats one still standing."""
    when = "just now" if age < 60 else f"{round(age / 60)} min ago"
    return PressAnswer(f"{label} {how} {when}; it was not sent again.")


_DECK_REQUEST_TARGET_RE = re.compile(
    r"^(?P<repo>[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)#(?P<n>[1-9][0-9]*)$"
)


@router.post("/api/deck-request", dependencies=[Depends(require_access)])
async def deck_request_api(request: Request) -> JSONResponse:
    """The fallback reviewer's verdict, findings or plain comment, for ``agentdeck deck-request``
    (#2736).

    The deck's Work release recorded verdicts and findings here until the Work rewrite removed
    it (#5829): a well-formed request is now a 404, so the reviewer posts it on GitHub.
    """
    try:
        body = await request.json()
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    target = _DECK_REQUEST_TARGET_RE.match(str(body.get("issue") or "").strip())
    command = str(body.get("command") or "").strip()
    action_id = str(body.get("id") or "")
    if target is None:
        raise HTTPException(status_code=400, detail="issue must be owner/repo#123")
    if not command:
        raise HTTPException(status_code=400, detail="the request carried no command")
    if not _ACTION_ID_RE.match(action_id):
        raise HTTPException(status_code=400, detail="the request carried no usable id")
    repository, number = target.group("repo"), int(target.group("n"))
    token = str(body.get("session_token") or "")
    if token.startswith("wc-review:"):
        # A reviewer the Work Controller started (#5822): its token is its attempt id.
        from .routes_controller import controller_call

        answer = await controller_call(
            request,
            "review_message",
            token=token,
            issue=f"{repository}#{number}",
            command=command,
        )
        return JSONResponse(answer)
    # The Work release that took verdicts and findings here was removed (#5829).
    raise HTTPException(
        status_code=404,
        detail=f"the deck does not take this for {repository}#{number}: post it on GitHub",
    )


async def _write(
    request: Request, step: work_actions.Step, label: str, action_id: str
) -> tuple[str, str]:
    """Make the step's one write; ``(outcome, receipt)`` with outcome ``done``, ``failed``
    or ``uncertain`` (no proof either way, so the reservation stays unsettled)."""
    gh = shutil.which("gh")
    if gh is None:
        return "failed", "gh is not available on this host"
    if step.kind == "start":
        return await start_issue(gh, step.repository, step.number, step.body, timeout=_GH_TIMEOUT_S)
    if step.kind != "close":
        return "failed", "Unknown Work action"
    argv = [
        gh,
        "issue",
        "close",
        str(step.number),
        "--repo",
        step.repository,
        "--reason",
        step.body,
    ]
    done = f"Closed {step.issue}"
    outcome, text = await _run_gh(argv, step.repository, label)
    return (outcome, done) if outcome == "done" else (outcome, text)


async def _run_gh(argv: list[str], repository: str, label: str) -> tuple[str, str]:
    """One ``gh`` write of a Work action: ``("done", "")``, or its outcome and why."""
    return await run_gh_write(argv, repository, label, timeout=_GH_TIMEOUT_S)


@router.post("/works/{work_id:path}/action", response_class=HTMLResponse)
async def work_action(request: Request, work_id: str) -> HTMLResponse:
    """Perform one of the Work's current actions (#2237).

    The one write route for every Work action. The request names an action id and nothing
    else; the Work's operator attention is recomputed now and an action it does not offer is
    refused, so this can only do what the row or page offers at this moment. Each write is a
    fixed body (``work_actions``), reserved under the press's client action id before it is
    made: a replay of the same id answers with what that press did, a second press of the same
    action inside the window is refused unless the first is known to have failed, and a write
    that ended without proof either way is never made again by the deck.
    """
    from . import routes_actions

    routes_actions._require_same_origin(request)
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    form = await request.form()
    action = str(form.get("action") or "").strip()
    if action not in work_actions.WRITES:
        return _message_receipt(
            request, text="That is not a Work action.", state="refused", status_code=422
        )
    return _answer_receipt(
        request,
        await _press(
            request,
            ref,
            action,
            str(form.get("client_action_id") or ""),
            confirmed=str(form.get("confirmed") or ""),
        ),
    )


def _controller_runs(request: Request, ref: WorkRef) -> bool:
    """Whether the Work Controller started this Work (#5822)."""
    from .routes_controller import controller_store

    try:
        return bool(controller_store(request).lifecycle(ref.work_id))
    except Exception:  # noqa: BLE001 - unreadable: the press is refused as today
        logger.warning("controller lifecycle read of %s failed", ref.work_id, exc_info=True)
        return False


async def _controller_merge(request: Request, ref: WorkRef, confirmed: str) -> PressAnswer:
    """The owner's Merge press on a Controller Work (#5825): recorded by the Controller,
    which merges once every other gate holds. A repeat for the same Ready records nothing.

    The press names the Ready its page showed (``confirmed``, #5826): an older one is refused
    with "look again" and no receipt."""
    from .routes_controller import controller_call

    ready = confirmed.strip()
    if not (ready.isascii() and ready.isdigit()):
        return PressAnswer(
            "Merge was not recorded: the press names no Ready. Open the Work page again.",
            "refused",
            409,
        )
    try:
        answer = await controller_call(
            request, "press_merge", work_id=ref.work_id, ready_seq=int(ready)
        )
    except HTTPException as exc:
        if exc.status_code == 504:
            # The services process may have recorded it: reload rather than press again.
            return PressAnswer(
                f"Merge may have been recorded ({exc.detail}); open the Work page again.",
                "uncertain",
                202,
            )
        return PressAnswer(f"Merge was not recorded: {exc.detail}", "refused", exc.status_code)
    if answer.get("already"):
        return PressAnswer("Merge was already pressed for this Ready.", "sent", 200)
    return PressAnswer("Merge pressed: the deck merges once review and tests pass.", "sent", 200)


async def _controller_press(
    request: Request, ref: WorkRef, action: str, action_id: str, confirmed: str
) -> PressAnswer:
    """A Controller Work's Merge (#5826), under the press's own action id like
    every Work action: a replay answers with what that press did and writes nothing again."""
    db = get_control_db(request)
    earlier = db.work_action(action_id)
    if earlier is None:
        reserved = db.reserve_work_action(action_id, ref.work_id, action)
        if reserved is None:
            return PressAnswer("The deck could not record this action, so it was not sent.")
        earlier = None if reserved else db.work_action(action_id)
        if not reserved and earlier is None:
            return PressAnswer(f"{work_actions.LABELS[action]} was already pressed.")
    if earlier is not None:
        if earlier.work_id != ref.work_id or earlier.action != action:
            return PressAnswer(
                "That action ID was already used for something else; nothing was sent."
            )
        return _pressed_answer(earlier)
    answer = await _controller_merge(request, ref, confirmed)
    if answer.state != "uncertain":
        # Uncertain stays unsettled: it may have landed, so a replay says so (#2237).
        db.settle_work_action(
            action_id, "done" if answer.state == "sent" else "failed", answer.text
        )
    return answer


async def _press(
    request: Request,
    ref: WorkRef,
    action: str,
    action_id: str,
    *,
    confirmed: str = "",
    detail: Any = None,
    spoken_by: tuple[str, str] | None = None,
    unless: Callable[[], PressAnswer | None] | None = None,
) -> PressAnswer:
    """One press of a Work action, the page's or a spoken one (#4643), and what became of it.

    ``detail`` is the Work's page as the caller just read it, else it is read here. A spoken
    press names the words it was made for (``spoken_by``), and ``unless`` is its last check,
    made with the reservation: an answer from it means nothing is pressed.
    """
    label = work_actions.LABELS[action]
    # The press's own id is its identity: one the server made up would give a replay a new
    # one and walk past the reservation, so a press without a usable id writes nothing.
    if not _ACTION_ID_RE.fullmatch(action_id):
        return PressAnswer(
            f"{label} was not sent: the press carried no usable action ID.", "refused", 422
        )
    db = get_control_db(request)
    if action == work_actions.MERGE and spoken_by is None and _controller_runs(request, ref):
        return await _controller_press(request, ref, action, action_id, confirmed)
    if action in work_actions.RETIRED_ACTIONS:
        # Its executor was removed for the Work rewrite (#5829): refused before the reservation,
        # so a stale control or a replayed press records and sends nothing.
        return PressAnswer(WORK_AUTOMATION_UNAVAILABLE, "refused", 503)
    earlier = db.work_action(action_id)
    if earlier is not None:
        if earlier.work_id != ref.work_id or (earlier.action != action and spoken_by is None):
            return PressAnswer(
                "That action ID was already used for something else; nothing was sent."
            )
        return _pressed_answer(earlier)
    if detail is None:
        detail = await load_work_detail(request.app, ref)
    if detail is None:
        raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
    try:
        step = work_actions.plan(action, detail.card, detail.attention)
    except work_actions.Refused as refused:
        return PressAnswer(refused.text, "refused", refused.status)
    # The window check and the reservation are adjacent synchronous calls with no await
    # between them, so two presses landing together cannot both pass the check.
    recent = work_actions.recent_press(db.load_work_actions(ref.work_id), action)
    if recent is not None:
        how = "was sent" if recent.state == "sent" else "may have been sent"
        return _not_again(label, how, recent.age_s())
    stopped = unless() if unless is not None else None
    if stopped is not None:
        return stopped
    reserved = db.reserve_work_action(action_id, ref.work_id, action, spoken_by=spoken_by)
    if reserved is None:
        return PressAnswer("The deck could not record this action, so it was not sent.")
    if not reserved:
        pressed = db.work_action(action_id)
        if pressed is not None:
            return _pressed_answer(pressed)
        return PressAnswer(f"{label} was already pressed.")
    outcome, receipt = await _write(request, step, label, action_id)
    if outcome == "uncertain":
        logger.warning("work action %s on %s is uncertain: %s", action, ref.work_id, receipt)
        return PressAnswer(f"{receipt}, so it will not be sent again.", "uncertain", 202)
    db.settle_work_action(action_id, outcome, receipt)
    if outcome == "failed":
        return PressAnswer(f"{label} was not sent: {receipt}")
    if action == work_actions.CLOSE:
        # Closing it here is the person's sign-off too, so it needs no Finish after (#2510).
        if _finish(db, ref.work_id):
            _release_worktrees(request, ref.work_id)
        reread = getattr(getattr(request.app.state, "issues", None), "refresh_issue_records", None)
        if reread is not None:
            try:
                # Finished is read from the cached issue, which still says open (#4631).
                await reread([(ref.repository, ref.number)], limit=1)
            except Exception:  # noqa: BLE001 -- the issue is closed; its webhook brings it
                logger.warning("re-read of closed %s failed", ref.work_id, exc_info=True)
        service = getattr(request.app.state, "work_overview", None)
        if service is not None:
            try:
                # The row moves on this press, not the next pass.
                await service.refresh()
            except Exception:  # noqa: BLE001 -- the action is made; the next pass shows it
                logger.exception("work overview refresh after %s of %s failed", action, ref.work_id)
    logger.info("work action %s on %s: %s", action, ref.work_id, receipt)
    return PressAnswer(receipt, "sent", 200)


def _new_work_receipt(
    request: Request,
    *,
    text: str,
    state: str,
    url: str = "",
    status_code: int = 200,
    chat_url: str = "",
    retry: str = "",
) -> HTMLResponse:
    response = get_templates(request).TemplateResponse(
        request,
        "partials/new_work_receipt.html",
        {"text": text, "state": state, "url": url, "chat_url": chat_url, "retry": retry},
    )
    response.status_code = status_code
    if state == "sent" or chat_url:
        # An agent that started has the words, so a press again would start a second one.
        # What `new_work.js` clears the form on: only a filing known to have landed.
        response.headers["X-AgentDeck-New-Work"] = "filed"
    return response


def _new_work_targets(request: Request) -> tuple:
    """Every repository a new Work may be filed in, from the Poller boards this deck reads."""
    from .. import new_work

    read_board = getattr(getattr(request.app.state, "issues", None), "read_board", None)
    board = read_board() if read_board is not None else None
    return new_work.targets(board) if board is not None else ()


def new_work_form(
    request: Request, *, session_key: str = "", issues=(), repository: str | None = None
) -> dict | None:
    """What the New work form offers (#2415), or None when no Poller repository is known.

    A chat's own repository is its default when a Poller manages it (#3171), then the
    first of its registered issues that can take one.
    """
    from .. import guess, new_work
    from ..live_check_scope import DECK_REPOSITORY

    options = _new_work_targets(request)
    if not options:
        return None
    current = new_work.target_for(options, repository)
    home = new_work.target_for(options, DECK_REPOSITORY)
    since = datetime.now(UTC) - timedelta(days=new_work.SHORT_LIST_DAYS)
    counts = request.app.state.db.works_per_repository(since.isoformat())
    return {
        "targets": options,
        # The rest wait behind the picker's "Show all" (#6015).
        "short_list": new_work.short_list(options, counts),
        **_new_work_start_options(request, options),
        "default": current.repository if current else new_work.default_repository(options, issues),
        # Where a form with no default of its own starts (#6082).
        "home": home.repository if home else "",
        "session_key": session_key,
        "max_files": get_config(request).inject.max_images,
        # The front page's form guesses its project from what is typed (#3367).
        "guess_project": not session_key and guess.guessing_enabled(request.app),
    }


def _new_work_start_options(request: Request, targets) -> dict:
    """What the form's Edit advanced offers for the Work's agent (#4181): each account any
    target's Work may start on, with the repositories it serves and its provider, and each
    offered provider's models and efforts. Auto is the deck's own choice, a Claude account
    (``work_start.work_accounts``); a pick may also name a Codex account the project names.

    Only a repository whose Work the deck starts itself is offered: there the pick is read
    by every start, while a Poller worker never reads it."""
    from ..chat_start import AUTO_PROVIDERS, PICK_PROVIDERS, work_accounts
    from ..providers import PROVIDERS

    accounts: dict[str, dict] = {}
    repositories: list[str] = []
    # Only a Work the deck starts itself reads a pick, and since the Work rewrite (#5829) the
    # deck starts none: no account is offered until the replacement starts Works again.
    for target in ():
        for account in (
            work_accounts(request.app, target.repository, providers=PICK_PROVIDERS) or ()
        ):
            entry = accounts.setdefault(
                account.key,
                {
                    "key": account.key,
                    "label": account.label,
                    "provider_id": account.provider_id,
                    "repositories": [],
                },
            )
            entry["repositories"].append(target.repository.lower())
            if target.repository.lower() not in repositories:
                repositories.append(target.repository.lower())
    offered = list(AUTO_PROVIDERS) + sorted(
        {entry["provider_id"] for entry in accounts.values()} - set(AUTO_PROVIDERS)
    )
    return {
        "accounts": list(accounts.values()),
        "advanced_repositories": repositories,
        "auto_provider": AUTO_PROVIDERS[0],
        "models": [
            {"provider_id": provider_id, "value": choice.value, "label": choice.label}
            for provider_id in offered
            for choice in PROVIDERS[provider_id].selectable_models
        ],
        "efforts": [
            {"provider_id": provider_id, "value": choice.value, "label": choice.label}
            for provider_id in offered
            for choice in PROVIDERS[provider_id].selectable_efforts
        ],
    }


def _new_work_chat_url(request: Request, session_key: str) -> str:
    """The public link to the chat a new Work was filed from, or nothing."""
    from ..public_origin import public_url

    state = get_state(request)
    if not session_key or session_key not in state.sessions:
        return ""
    return public_url(state.chat_path_for_session(session_key))


@router.post("/works/new/warm", status_code=204)
async def warm_new_work(request: Request) -> None:
    """A New work form is open on this repository: keep a Work spare booted for it (#3590)."""
    from .. import new_work
    from . import routes_actions

    routes_actions._require_same_origin(request)
    form = await request.form()
    target = new_work.target_for(_new_work_targets(request), form.get("repository"))
    # Only the Work router's start used a Work spare; it was removed (#5829).
    del target


@router.post("/works/new/guess-project")
async def guess_new_work_project(request: Request) -> JSONResponse:
    """Haiku's pick of a New work's project from what was typed (#3367).

    The answer is always one of the form's own repositories, or nothing: the page moves
    the picker only to a repository it already offers, and only until it is picked by hand.
    """
    from .. import guess
    from . import routes_actions

    routes_actions._require_same_origin(request)
    form = await request.form()
    text = str(form.get("text") or "").strip()
    options = _new_work_targets(request)
    if routes_actions._reserved_secret_refusal(text) is not None:
        return JSONResponse({"repository": ""})  # Never shown to the model (#4610).
    if len(text) < guess.PROJECT_GUESS_MIN_CHARS or len(options) < 2:
        return JSONResponse({"repository": ""})
    if not guess.guessing_enabled(request.app):
        return JSONResponse({"repository": ""})
    reply = await guess.ask(
        request.app,
        guess.project_prompt(text, [(item.repository, item.project) for item in options]),
    )
    chosen = guess.chosen_repository(reply, (item.repository for item in options))
    return JSONResponse({"repository": chosen or ""})


@router.post("/works/new", response_class=HTMLResponse)
async def file_new_work(request: Request) -> HTMLResponse:
    """File a new Work's issue at once, from the front page or a chat (#2415).

    The press is reserved under its client action id before anything reaches GitHub, as a
    Work action is: a replay answers with what that press did, and a filing that ended
    without proof either way is never made again by the deck. Attachments are saved on this
    deck first, never on GitHub (#4135), so a failed save files nothing.
    """
    from .. import new_work
    from ..review_refs import first_line_title
    from . import new_work_start, routes_actions
    from .routes_controller import controller_store
    from .uploads import MAX_MULTIPART_OVERHEAD_BYTES

    routes_actions._require_same_origin(request)
    config = get_config(request).inject

    def refuse(text: str, status_code: int = 422) -> HTMLResponse:
        return _new_work_receipt(
            request, text=f"Not filed: {text}", state="refused", status_code=status_code
        )

    content_type = request.headers.get("content-type", "").lower()
    if not content_type.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
        return refuse("the form was not sent as a form.", 415)
    content_length = request.headers.get("content-length", "")
    if content_length.isdigit() and int(content_length) > (
        config.max_image_total_bytes + MAX_MULTIPART_OVERHEAD_BYTES
    ):
        return refuse("the attachments are too large.", 413)
    try:
        form = await request.form(
            max_files=config.max_images, max_fields=16, max_part_size=config.max_image_bytes
        )
    except Exception as exc:  # noqa: BLE001 - starlette raises its own for each limit
        return refuse(f"the form could not be read ({exc}).")
    action_id = str(form.get("client_action_id") or "")
    if not _ACTION_ID_RE.fullmatch(action_id):
        return refuse("the press carried no usable action ID.")
    target = new_work.target_for(_new_work_targets(request), form.get("repository"))
    if target is None:
        return refuse("choose a repository a Poller on this host manages.")
    raw = form.get("message")
    text = raw.strip() if isinstance(raw, str) else ""
    reserved_secret = routes_actions._reserved_secret_refusal(text)
    if reserved_secret is not None:
        # The text becomes a GitHub issue and the agent's brief (#4610).
        return refuse(f"{reserved_secret}.")
    title = first_line_title(text)
    if not title:
        return refuse("write what the Work is about.")
    limit = new_work.max_text_chars(config.max_message_chars)
    if len(text) > limit:
        return refuse(f"the text is longer than {limit} characters.")
    try:
        attachments = await new_work.read_attachments(
            form,
            max_files=config.max_images,
            max_bytes=config.max_image_bytes,
            max_total=config.max_image_total_bytes,
        )
    except new_work.Refused as exc:
        return refuse(f"{exc}.")
    work_id = f"new-work:{target.repository}"
    spec_only = form.get("spec_only") == "1"
    if any(str(form.get(name) or "").strip() for name in ("account_key", "model", "effort")):
        # Nothing reads a pick while no Work is started (#5829): refused, not dropped.
        return refuse(
            "no Work is started from this deck now, so its pick of account, model or effort"
            " would be dropped; file it without one."
        )
    # The deck's own start of a filed Work was removed with the Work router (#5829): the
    # filing is the whole press, and a Poller (or the replacement) picks the issue up.
    # Where the Work Controller runs the repository, the agent starts beside the create (#5868).
    early = new_work_start.controller_repo(get_config(request), target.repository)
    store = controller_store(request) if early is not None else None
    db = get_control_db(request)
    earlier = db.work_action(action_id)
    if earlier is not None:
        if earlier.work_id != work_id or earlier.action != work_actions.NEW_WORK:
            return refuse("that action ID was already used for something else.", 409)
        return _new_work_replay(request, earlier, store)
    reserved = db.reserve_work_action(action_id, work_id, work_actions.NEW_WORK)
    if reserved is None:
        return refuse("the deck could not record this press.", 409)
    if not reserved:
        pressed = db.work_action(action_id)
        if pressed is not None:
            return _new_work_replay(request, pressed, store)
        return refuse("that press was already made.", 409)
    # Filed to this deck's person where another deck takes unassigned issues (#3731).
    assignee = own_assignee(target.repository, getattr(request.app.state, "deck_claims", None))
    holder = ""

    def start_early(body: str) -> None:
        nonlocal holder
        fields = {
            "repository": target.repository,
            "title": title,
            "labels": new_work.labels_for(target, spec_only),
            "assignee": assignee,
        }
        holder = new_work_start.begin(
            request,
            store,
            *early,
            action_id,
            fields,
            body,
            spec_only=bool(spec_only and target.spec_only_label),
        )

    outcome = await new_work.file(
        target,
        title=title,
        text=text,
        spec_only=spec_only,
        folder=action_id,
        attachments=attachments,
        chat_url=_new_work_chat_url(request, request.query_params.get("from", "")),
        assignee=assignee,
        on_body=start_early if early is not None else None,
        draft_only=form.get("draft_only") == "1",
        show_first=form.get("show_first") == "1",
    )
    issues_url = f"https://github.com/{target.repository}/issues"
    if holder:
        return _early_receipt(request, store, action_id, holder, outcome, issues_url)
    # Where it was filed from (#5324), so a later look can tell how much each place is used.
    filed_from = "a chat" if request.query_params.get("from") else "the front page"
    if outcome.state == "uncertain":
        # Left unsettled, as a Work action's uncertain write is: the table holds only
        # `done` and `failed`, and an unsettled press answers every replay as maybe-sent.
        logger.warning(
            "new work in %s from %s is uncertain: %s", target.repository, filed_from, outcome.text
        )
        return _new_work_receipt(
            request,
            text=f"May have been filed ({outcome.text}) — check the issues before filing again",
            state="uncertain",
            url=issues_url,
            status_code=202,
        )
    db.settle_work_action(action_id, outcome.state, outcome.url or outcome.text)
    if outcome.state == "failed":
        return refuse(f"{outcome.text.rstrip('.')}.", 409)
    logger.info("new work filed from %s: %s", filed_from, outcome.url)
    return _new_work_receipt(
        request,
        # No Poller starts Works on the rewrite (#5829): only the Work Controller does, and
        # only in a repository it manages (#5822), so the receipt promises no pick-up.
        text=(
            f"{outcome.text} — a Work starts only where the Work Controller manages its repository"
        ),
        state="sent",
        url=outcome.url,
    )


def _early_receipt(request, store, press: str, holder: str, outcome, issues_url: str):
    """The receipt of a press whose agent started beside the create (#5868). The issue, once
    it exists, is linked to that agent's Work here, before anything else can start one."""
    from . import new_work_start
    from .routes_actions import starting_chat_path

    db = get_control_db(request)
    chat_url = starting_chat_path(new_work_start.token_of(press))
    try:
        if outcome.state == "done":
            why = new_work_start.link(store, press, outcome.url)
            db.settle_work_action(press, "done", outcome.url)
            logger.info("new work filed with its agent starting: %s", outcome.url)
            text = f"{outcome.text} — its agent is starting"
            if why:
                text += f"; it may run beside another agent ({why})"
            return _new_work_receipt(
                request, text=text, state="sent", url=outcome.url, chat_url=chat_url
            )
    finally:
        new_work_start.end_filing(store, press, holder)
    logger.warning("new work %s: agent starting, issue %s: %s", press, outcome.state, outcome.text)
    if outcome.state == "failed":
        db.settle_work_action(press, "failed", outcome.text)
        text = f"Its agent is starting, but the issue was not filed: {outcome.text.rstrip('.')}."
    else:
        text = (
            f"Its agent is starting, but the issue may not have been filed ({outcome.text});"
            " filing it again looks for it first"
        )
    return _new_work_receipt(
        request,
        text=text,
        state="refused" if outcome.state == "failed" else "uncertain",
        url=issues_url,
        status_code=202,
        chat_url=chat_url,
        retry=press,
    )


@router.post("/works/new/retry", response_class=HTMLResponse)
async def retry_new_work(request: Request) -> HTMLResponse:
    """File the issue of a press whose agent started but whose create failed or got no answer
    (#5868): one lookup by the issue's marker, then a create only if none carries it."""
    from . import new_work_start, routes_actions
    from .routes_actions import starting_chat_path
    from .routes_controller import controller_store

    routes_actions._require_same_origin(request)
    form = await request.form()
    press = str(form.get("press") or "")
    if not _ACTION_ID_RE.fullmatch(press):
        return _new_work_receipt(
            request, text="Not filed: no press named.", state="refused", status_code=422
        )
    store = controller_store(request)
    outcome, why = await new_work_start.retry(store, press)
    chat_url = starting_chat_path(new_work_start.token_of(press))
    if outcome.state == "done":
        get_control_db(request).settle_work_action(press, "done", outcome.url)
        # The Controller may have started its own agent for the issue meanwhile.
        told = f"it may run beside another agent ({why})" if why else "its agent is told"
        return _new_work_receipt(
            request,
            text=f"{outcome.text} — {told}",
            state="sent",
            url=outcome.url,
            chat_url=chat_url,
        )
    found = store.new_work(press)
    repository = str(found.result.get("repository") or "") if found else ""
    return _new_work_receipt(
        request,
        text=(
            f"Not filed: {outcome.text.rstrip('.')}."
            if outcome.state == "failed"
            else f"May have been filed ({outcome.text}) — filing it again looks for it first"
        ),
        state="refused" if outcome.state == "failed" else "uncertain",
        url=f"https://github.com/{repository}/issues" if repository else "",
        status_code=409 if outcome.state == "failed" else 202,
        chat_url=chat_url if found else "",
        retry=press if found else "",
    )


def _new_work_replay(request: Request, press: WorkActionPress, store=None) -> HTMLResponse:
    """The answer to a New work press whose action id was already used. A press whose agent
    started early (#5868) answers from its own record: a retry may have filed it since."""
    early = store.new_work(press.action_id) if store is not None else None
    if early is not None:
        from . import new_work_start
        from .routes_actions import starting_chat_path

        chat_url = starting_chat_path(new_work_start.token_of(press.action_id))
        issue = str(early.result.get("issue") or "")
        if early.outcome == "done" and issue:
            repository, _, number = issue.partition("#")
            url = f"https://github.com/{repository}/issues/{number}"
            return _new_work_receipt(
                request, text="Already filed", state="sent", url=url, chat_url=chat_url
            )
        repository = str(early.result.get("repository") or "")
        return _new_work_receipt(
            request,
            text="Its agent is starting, but the issue is not known to be filed",
            state="uncertain",
            url=f"https://github.com/{repository}/issues",
            status_code=202,
            chat_url=chat_url,
            retry=press.action_id,
        )
    if press.state == "sent":
        return _new_work_receipt(
            request,
            text="Already filed",
            state="sent",
            url=press.result,
        )
    if press.state == "failed":
        return _new_work_receipt(
            request,
            text=f"Not filed: {press.result}",
            state="refused",
            status_code=409,
        )
    return _new_work_receipt(
        request,
        text="New work may already have been filed, so it was not filed again",
        state="uncertain",
        status_code=202,
    )


def new_chat_accounts(request: Request) -> list:
    """The accounts a side chat may start on: exactly the ones the new-chat form offers."""
    from ..providers import PROVIDERS

    config = getattr(request.app.state.config, "inject", None)
    if config is None or not config.enabled:
        return []
    return [
        account
        for account in get_accounts(request)
        if PROVIDERS[account.provider_id].offers_new_session(account)
    ]


def _local_checkout_candidates(request: Request) -> list[str]:
    """Directories on this host that might be a checkout of some repository: the new-chat
    form's configured and remembered folders, then every folder a chat has run in."""
    from .deps import get_db

    state = get_state(request)
    found = [
        request.app.state.config.inject.new_chat_default_cwd or "",
        get_db(request).load_manual_new_chat_cwd() or "",
    ]
    found.extend(sorted({str(item.cwd) for item in state.all_sessions() if item.cwd}))
    return found


async def _new_chat_replay(request: Request, press: WorkActionPress) -> HTMLResponse:
    """A New chat press whose action id was already used: what that press did, never a
    second chat."""
    from .routes_actions import _render_start_accepted

    if press.state == "failed":
        return _message_receipt(
            request,
            text=f"That press did not start a chat: {press.result}. Press Start again to try."
            if press.result
            else "That press did not start a chat. Press Start again to try.",
            state="refused",
            status_code=409,
        )
    return _started(
        await _render_start_accepted(request, press.action_id, result_id=NEW_CHAT_RESULT_ID)
    )


def _started(response: HTMLResponse) -> HTMLResponse:
    """Mark an answer that names this press's chat, so the page closes the box."""
    response.headers["X-AgentDeck-New-Chat"] = "started"
    return response


# The slot a side chat's start is watched in; ``routes_actions._START_RESULT_IDS`` knows it.
NEW_CHAT_RESULT_ID = "work-new-chat-result"


@router.post("/works/{work_id:path}/new-chat", response_class=HTMLResponse)
async def work_new_chat(request: Request, work_id: str) -> HTMLResponse:
    """Start a side chat for this Work (#2388): a member of the Work that is never a Run.

    It runs in the Work's own checkout, else in a local checkout of its repository, and is
    refused when there is neither. The press's action id is reserved first and is also the
    new chat's session token, so a replay of the same id answers with the chat that press
    started and never spawns another. The Work, and the pull requests it shows now, are
    saved under that id before the spawn; the collector links the chat once it exists
    (``AppState.finalize_work_side_chats``).
    """
    from ..providers import PROVIDERS
    from ..work_side_chat import (
        first_message,
        local_repository_checkout,
        work_checkout,
        work_pull_requests,
    )
    from . import routes_actions
    from .account_settings import saved_new_session_defaults
    from .deps import get_injector

    routes_actions._require_same_origin(request)
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    form = await request.form()
    text = str(form.get("message") or "").strip()
    account_key = str(form.get("account_key") or "")
    action_id = str(form.get("client_action_id") or "")
    if not _ACTION_ID_RE.fullmatch(action_id):
        return _message_receipt(
            request,
            text="No chat was started: the press carried no usable action ID.",
            state="refused",
            status_code=422,
        )
    db = get_control_db(request)
    earlier = db.work_action(action_id)
    if earlier is not None:
        if earlier.work_id != ref.work_id or earlier.action != work_actions.NEW_CHAT:
            return _message_receipt(
                request,
                text="That action ID was already used for something else; no chat was started.",
                state="refused",
                status_code=409,
            )
        return await _new_chat_replay(request, earlier)
    if not text:
        return _message_receipt(
            request, text="Write what the new chat should do.", state="refused", status_code=422
        )
    reserved_secret = routes_actions._reserved_secret_refusal(text)
    if reserved_secret is not None:
        # The text opens the new chat's brief, so a secret's value would reach its agent (#4610).
        return _message_receipt(
            request, text=f"Not started: {reserved_secret}", state="refused", status_code=422
        )
    account = next((item for item in new_chat_accounts(request) if item.key == account_key), None)
    if account is None:
        return _message_receipt(
            request,
            text="That account cannot start a chat here; no chat was started.",
            state="refused",
            status_code=422,
        )
    provider = PROVIDERS[account.provider_id]
    if not provider.can_start_session(account):
        # Listed but not reachable this second, as while the runtime restarts (#2975):
        # refused before the press is recorded, so the same press works once it is back.
        return _message_receipt(
            request,
            text="That account's runtime is not reachable right now (it may be restarting); "
            "try again in a minute. No chat was started.",
            state="refused",
            status_code=409,
        )
    detail = await load_work_detail(request.app, ref, workspace=True)
    if detail is None:
        raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
    folder = work_checkout(detail.workspace, ref) or await asyncio.to_thread(
        local_repository_checkout, ref, _local_checkout_candidates(request)
    )
    if not folder:
        return _message_receipt(
            request,
            text=f"No checkout of {ref.repository} on this host, so no chat was started.",
            state="refused",
            status_code=409,
        )
    pulls = work_pull_requests(detail.workspace)
    issue = IssueRef.parse(detail.card.source_label) or IssueRef(ref.repository, ref.number)
    message = first_message(issue, pulls, text)
    refusal = provider.user_message_refusal(message)
    if refusal is not None:
        return _message_receipt(
            request, text=f"Not started: {refusal}", state="refused", status_code=422
        )
    defaults = saved_new_session_defaults(request, account, provider)
    # No "not again so soon" window, unlike the Work's actions: a new id is a deliberate new
    # chat, and the same id is always the same one.
    reserved = db.reserve_work_action(action_id, ref.work_id, work_actions.NEW_CHAT)
    if reserved is None:
        return _message_receipt(
            request,
            text="The deck could not record this press, so no chat was started.",
            state="refused",
            status_code=409,
        )
    if not reserved:
        pressed = db.work_action(action_id)
        if pressed is not None:
            return await _new_chat_replay(request, pressed)
        return _message_receipt(
            request, text="That press was already made.", state="refused", status_code=409
        )
    if not db.record_work_side_chat(action_id, ref.work_id, [pull.url for pull in pulls]):
        db.settle_work_action(action_id, "failed", "the deck could not save its Work link")
        return _message_receipt(
            request,
            text="The deck could not save this chat's Work link, so no chat was started.",
            state="refused",
            status_code=409,
        )
    try:
        result = await get_injector(request).start_new(
            account,
            provider,
            Path(folder),
            message,
            model=defaults.model,
            effort=defaults.effort,
            client_action_id=action_id,
            session_token=action_id,
            allow_over_budget=True,
            origin="work",
        )
    except Exception as exc:  # noqa: BLE001 - the spawn may have begun; never repeat it
        logger.exception("side chat for %s did not report its start", ref.work_id)
        return _message_receipt(
            request,
            text=f"The start did not answer ({exc}); it may have begun, so it was not repeated.",
            state="uncertain",
            status_code=202,
        )
    if not result.accepted:
        reason = result.reason or "the start was refused"
        db.settle_work_action(action_id, "failed", reason)
        db.delete_work_side_chat(action_id)
        return _message_receipt(
            request, text=f"Not started: {reason}", state="refused", status_code=409
        )
    db.settle_work_action(action_id, "done", f"Started a side chat in {folder}")
    logger.info("side chat for %s started in %s on %s", ref.work_id, folder, account.key)
    return _started(
        await routes_actions._render_start_accepted(
            request, action_id, result_id=NEW_CHAT_RESULT_ID
        )
    )


# The slot a Side chat press's start is watched in (#4199); ``routes_actions._START_RESULT_IDS``
# knows it.
SIDE_CHAT_RESULT_ID = "work-side-chat-result"
# A Side chat press whose chat has not been scanned yet is answered with that press's start
# for this long, unless its start already failed; after it a press makes a new one.
_SIDE_CHAT_PENDING = timedelta(minutes=2)
# Each Work's Side chat presses run one at a time in this web process (#4199).
_SIDE_CHAT_LOCKS: dict[str, asyncio.Lock] = {}


def _live_side_chat(request: Request, ref: WorkRef) -> tuple[str, str]:
    """The Work's side chat to carry on (#4199): ``(session key, "")`` when its newest one is
    still fresh, ``("", action id)`` while that one's start is not scanned yet, else
    ``("", "")``.

    Read from the Work's own presses: a side chat is never a member of the Work, so the
    Work's messages, comments and status never go to it.
    """
    from ..work_side_chat import side_chat_fresh

    press = get_control_db(request).newest_work_action(ref.work_id, work_actions.SIDE_CHAT, "done")
    if press is None:
        return "", ""
    state = get_state(request)
    key = state.session_key_for_token(press.action_id)
    session = state.sessions.get(key) if key else None
    if session is None:
        from .deps import get_injector

        start = get_injector(request).started_chat(press.action_id)
        if start is not None and (
            start.status.state == "failed"
            or (start.status.state == "complete" and not start.status.session_key)
        ):
            return "", ""  # its worker died or named no chat: a press starts a new one
        try:
            reserved = datetime.fromisoformat(press.reserved_at)
        except ValueError:
            return "", ""
        if reserved.tzinfo is None:
            reserved = reserved.replace(tzinfo=UTC)
        pending = datetime.now(UTC) - reserved < _SIDE_CHAT_PENDING
        return "", press.action_id if pending else ""
    return (session.key, "") if side_chat_fresh(session.last_activity) else ("", "")


@router.post("/works/{work_id:path}/side-chat", response_class=HTMLResponse)
async def work_side_chat(request: Request, work_id: str) -> HTMLResponse:
    """Open the Work's side chat (#4199): a chat to ask questions in beside its working chat.

    The Work keeps one while it is fresh (``work_side_chat.SIDE_CHAT_FRESH``): a press then
    opens that one. Otherwise a new chat starts on the same account, folder, model and effort,
    as a copy of the working chat cut at its newest reply (``provider.newest_fork``), as a chat
    page's side chat does (#2485); when that chat has no reply to cut at yet, as at a Work's
    start, it starts empty instead (#4314). Its first message says what it is for and, for an
    empty one, to read the agent's chat before answering. The press's action
    id is reserved first and is also the new chat's session token, so a replay of the same id
    answers with that start and never spawns another.
    """
    from . import routes_actions

    routes_actions._require_same_origin(request)
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    form = await request.form()
    action_id = str(form.get("client_action_id") or "")
    if not _ACTION_ID_RE.fullmatch(action_id):
        return _message_receipt(
            request,
            text="No side chat was opened: the press carried no usable action ID.",
            state="refused",
            status_code=422,
        )

    # One press per Work at a time: the check for a live or starting side chat and the start
    # it leads to are several awaits apart, so two presses at once would each start one.
    async with _SIDE_CHAT_LOCKS.setdefault(ref.work_id, asyncio.Lock()):
        return await _open_side_chat(request, ref, action_id)


async def _open_side_chat(request: Request, ref: WorkRef, action_id: str) -> Any:
    """The body of a Side chat press, run under the Work's lock."""
    from ..work_side_chat import side_chat_message, working_chat
    from . import routes_actions
    from .deps import get_injector, resolve_session

    def accepted(token: str) -> Any:
        return routes_actions._render_start_accepted(request, token, result_id=SIDE_CHAT_RESULT_ID)

    def opened(session_key: str) -> HTMLResponse:
        response = HTMLResponse("", status_code=200)
        response.headers["HX-Redirect"] = get_state(request).chat_path_for_session(session_key)
        return response

    db = get_control_db(request)
    earlier = db.work_action(action_id)
    if earlier is not None:
        if earlier.work_id != ref.work_id or earlier.action != work_actions.SIDE_CHAT:
            return _message_receipt(
                request,
                text="That action ID was already used for something else; no side chat opened.",
                state="refused",
                status_code=409,
            )
        # The same page pressed again; its button keeps the id. Below, it opens the side chat
        # that press started once it is up, or answers with its start while under way. A
        # press that left no side chat (refused, or its worker died) is spent, so the tap is
        # a new press under an id minted here, and never needs a reload.
        action_id = uuid.uuid4().hex
    live, pending = _live_side_chat(request, ref)
    if live:
        return opened(live)
    if pending:
        return await accepted(pending)
    detail = await load_work_detail(request.app, ref)
    if detail is None:
        raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
    chat = working_chat(detail.chats)
    if chat is None:
        return _message_receipt(
            request,
            text="This Work has no chat to copy, so no side chat was opened.",
            state="refused",
            status_code=409,
        )
    account, session, provider = resolve_session(request, chat.session_key)
    refusal = provider.fork_refusal(account, session)
    if refusal is not None:
        return _message_receipt(request, text=refusal, state="refused", status_code=409)
    # At a Work's start its chat may have no reply yet to copy (a Codex first turn still
    # running, a Claude one with no text so far): the side chat then starts empty in the same
    # folder and reads the agent's chat itself (#4314).
    fork = await asyncio.to_thread(provider.newest_fork, account, session)
    issue = IssueRef.parse(detail.card.source_label) or IssueRef(ref.repository, ref.number)
    message = side_chat_message(issue, session.key, copied=fork is not None)
    model, effort = provider.fork_settings(account, session)
    reserved = db.reserve_work_action(action_id, ref.work_id, work_actions.SIDE_CHAT)
    if not reserved:
        pressed = db.work_action(action_id) if reserved is False else None
        if pressed is not None and pressed.action == work_actions.SIDE_CHAT:
            return await accepted(action_id)
        return _message_receipt(
            request,
            text="The deck could not record this press, so no side chat was opened.",
            state="refused",
            status_code=409,
        )
    state = get_state(request)
    # Only a copy has a source line to record; an empty side chat shows no "cut from" link.
    if (
        fork is not None
        and state.reserve_chat_fork(action_id, session.key, fork[0], action_id) is None
    ):
        db.settle_work_action(action_id, "failed", "the deck could not record its source")
        return _message_receipt(
            request,
            text="The side chat could not be recorded, so it was not opened.",
            state="refused",
            status_code=409,
        )
    try:
        result = await get_injector(request).start_new(
            account,
            provider,
            session.cwd,
            message,
            model=model,
            effort=effort,
            client_action_id=action_id,
            session_token=action_id,
            allow_over_budget=True,
            origin="fork" if fork is not None else "new",
            source_session_key=session.key,
            fork_from=routes_actions.ForkFrom(session.session_id, fork[1]) if fork else None,
        )
    except Exception as exc:  # noqa: BLE001 - the spawn may have begun; never repeat it
        logger.exception("side chat of %s did not report its start", ref.work_id)
        return _message_receipt(
            request,
            text=f"The start did not answer ({exc}); it may have begun, so it was not repeated.",
            state="uncertain",
            status_code=202,
        )
    if not result.accepted:
        reason = result.reason or "the start was refused"
        state.release_chat_fork(action_id)
        db.settle_work_action(action_id, "failed", reason)
        return _message_receipt(
            request, text=f"Not opened: {reason}", state="refused", status_code=409
        )
    db.settle_work_action(action_id, "done", "Started a side chat")
    logger.info(
        "side chat of %s started from %s %s",
        ref.work_id,
        session.key,
        f"line {fork[0]}" if fork else "empty",
    )
    return await accepted(action_id)


@router.post("/works/seen", response_class=HTMLResponse)
async def works_seen(request: Request) -> HTMLResponse:
    """Mark Works read from the top bar's list without opening them (#3246).

    The same record opening a Work's page writes, so the front page's new mark goes too.
    The reply is the list again without them; the rebuild this starts pushes the rest.
    """
    from . import routes_actions

    routes_actions._require_same_origin(request)
    form = await request.form()
    if "up_to" in form:
        # "Mark all read" on the chats front page (#5763): each Work with how far its row went.
        marks = {}
        for value, up_to in zip(form.getlist("work_id"), form.getlist("up_to"), strict=False):
            ref, _ = _resolve(str(value))
            at = stamp_at(str(up_to))
            if ref is not None and at is not None:
                marks[ref.work_id] = at
        written = await note_works_read(request.app, marks)
        return HTMLResponse("", status_code=200 if written else 503)
    seen = []
    for value in form.getlist("work_id"):
        ref, _ = _resolve(str(value))
        if ref is not None and ref.work_id not in seen:
            seen.append(ref.work_id)
    if "shown" in form:
        # The chats front page, as the reader leaves a chat (#5763): only what was on screen.
        shown = stamp_at(str(form["shown"]))
        try:
            ago = timedelta(milliseconds=max(0.0, float(str(form.get("ago", "0")))))
            at = datetime.now(UTC) - ago
        except (ValueError, OverflowError):
            shown = None
        if shown is not None and seen:
            note_work_read(request.app, seen[0], str(form.get("session_key", "")), shown, at)
        seen = []
    for work_id in seen:
        note_work_opened(request.app, work_id)
    return get_templates(request).TemplateResponse(
        request, "partials/needs_you_menu.html", {"seen_now": seen}
    )


def _finish(db: Any, work_id: str) -> bool:
    """Record a person's Finish, which also drops what its agent listed for them (#6393); the
    caller gives the worktrees back."""
    if not db.finish_work(work_id, datetime.now(UTC)):
        return False
    if not db.set_person_steps(work_id, "", (), ()):
        return False
    try:
        db.clear_work_date(work_id)
    except sqlite3.Error:  # the next pass drops a finished Work's date (``_end_dates``)
        logger.warning("the date of %s stays after Finish", work_id, exc_info=True)
    return True


#: Works one Finish all press may name (#4623), and the skipped ones its answer names.
MAX_FINISH_ALL = 200
MAX_SKIPS_NAMED = 3


@router.post("/works/finish-all", response_class=HTMLResponse)
async def works_finish_all(request: Request) -> HTMLResponse:
    """Finish every Work the press names that still only waits for it (#4623).

    The press names the Works that were on the page. One fresh overview decides about them
    all: a Work that reopened, left the group, was starred or has an open pull request is
    skipped and said so. Like Finish, this deck's own record only. Each Work is recorded on
    its own, so a stop halfway keeps those done and a second press is safe.

    The chats front page finishes the rows a person swiped the same way (#5763). It names each
    one's ``row`` and ``up_to``, how far that row went, beside its ``work``: a finished one is
    read that far too. A swipe is meant for its own row, so it may finish a starred Work.
    """
    from . import routes_actions

    routes_actions._require_same_origin(request)
    form = await request.form()
    named: dict[str, WorkRef] = {}
    for value in form.getlist("work"):
        ref, _ = _resolve(str(value))
        if ref is None:
            raise HTTPException(status_code=422, detail="not a Work id")
        named[ref.work_id] = ref

    def refused(text: str) -> HTMLResponse:
        return _message_receipt(request, text=text, state="refused", status_code=409)

    if not named:
        return refused("No Work to finish; nothing changed.")
    if len(named) > MAX_FINISH_ALL:
        return refused(f"At most {MAX_FINISH_ALL} Works at once; nothing changed.")
    service = getattr(request.app.state, "work_overview", None)
    try:
        # `refresh` answers False both unchanged and unbuilt, so the scans are asked first.
        if service is None or not await sessions_scanned(request.app):
            raise RuntimeError("the sessions are not scanned yet")
        await service.refresh()
        front = service.overview.front
    except Exception:  # noqa: BLE001 -- without a fresh list nothing is finished
        logger.exception("work overview refresh before Finish all failed")
        return refused("The deck could not check the Works; nothing changed.")
    swiped = "row" in form
    ready = {row.finish_all_id for row in (front.needs_you if swiped else front.finishable)}
    opened = {
        row.actor.work_id
        for row in front.needs_you
        if (swiped or not row.starred)
        and row.attention.category == ISSUE_CLOSED
        and row.finish.confirm
    }
    db = get_control_db(request)
    finished: list[str] = []
    skipped: list[str] = []
    for work_id, ref in named.items():
        label = f"{ref.repository.rpartition('/')[2]}#{ref.number}"
        if work_id in opened:
            skipped.append(f"{label} has an open pull request")
        elif work_id not in ready:
            skipped.append(f"{label} no longer waits for Finish")
        elif _finish(db, work_id):
            finished.append(work_id)
        else:
            skipped.append(f"{label} could not be recorded")
    text = f"Finished {len(finished)}."
    if skipped:
        more = len(skipped) - MAX_SKIPS_NAMED
        text += f" Skipped {len(skipped)}: " + "; ".join(skipped[:MAX_SKIPS_NAMED])
        text += f"; and {more} more." if more > 0 else "."
    if not finished:
        return refused(text)
    _release_worktrees(request, *finished)
    marks = {}
    for work, row, up_to in zip(*(form.getlist(k) for k in ("work", "row", "up_to")), strict=False):
        (done, _), (ref, _) = _resolve(str(work)), _resolve(str(row))
        at = stamp_at(str(up_to))
        if done.work_id in finished and ref is not None and at is not None:
            marks[ref.work_id] = min(at, datetime.now(UTC))
    if marks and not db.note_works_opened(marks):
        logger.warning("finished by a swipe, but still unread: %s", ", ".join(marks))
    try:
        await service.refresh()
    except Exception:  # noqa: BLE001 -- the change is recorded; the next pass shows it
        logger.exception("work overview refresh after Finish all failed")
    return _message_receipt(request, text=text, state="sent", finished=finished)


#: How far ahead Later may put a Work off (#5341): its furthest choice is 08:00 next Monday,
#: at most a week and a day away by any phone's clock.
LATER_MAX = timedelta(days=8)


def _later_moment(value: Any) -> datetime | None:
    """The moment a Later press sent, as an aware time; None when it is not one."""
    try:
        moment = datetime.fromisoformat(str(value or "").strip())
    except ValueError:
        return None
    return moment.astimezone(UTC) if moment.tzinfo is not None else None


def _shown_questions(value: Any) -> frozenset[str] | None:
    """The question ids a Later press says its panel showed (``asked``, a JSON list)."""
    try:
        items = json.loads(str(value or "[]"))
    except ValueError:
        return None
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        return None
    return frozenset(items)


def _shown_parts(form: Any, work_id: str) -> dict[str, tuple[frozenset[str], str]] | None:
    """Each Work a Later press says its panel showed: its questions and the date it had. A
    press that names no Work is about the row's own."""
    asked, seen = form.getlist("asked"), form.getlist("seen")
    works = [str(work) for work in form.getlist("work")] or [work_id]
    if not len(works) == len(asked) == len(seen):
        return None
    parts = {}
    for work, ids, date in zip(works, map(_shown_questions, asked), seen, strict=True):
        if ids is None:
            return None
        parts[work] = (ids, str(date).strip())
    return parts


def _later_parts(app: Any, rows: Iterable[Any]) -> list[dict[str, str]]:
    """What a panel's Later form binds its press to (``_shown_parts``), for each Work."""
    dates = _dates(app)
    return [
        {
            "work": card.work_id,
            "asked": json.dumps(sorted(asked_now(card))),
            "seen": dates[card.work_id].written_at if card.work_id in dates else "",
        }
        for card in rows
    ]


async def _put_off(request: Request, ref: WorkRef, form: Any) -> HTMLResponse:
    """Later (#5341): give a Needs you Work a date (``work_date``) the phone worked out.

    On an epic's or a map's row it covers every part that waits for the person (#6113,
    ``work_tree.waiting_parts``), all or none, so the row leaves with one press.

    A press is bound to what its panel showed: each Work (``work``), the questions it asked
    (``asked``) and the date it saw (``seen``, "" for none). It is reserved by its action id
    first, so a replayed or late duplicate gets the first outcome back and writes nothing; a
    changed question or date, or another part that waits by now, refuses, so a press from an
    older view never hides a new question or undoes a newer choice. Nothing is sent to the Work,
    GitHub or anyone.
    """
    from .render import chat_time

    def answer(text: str, state: str = "refused", status_code: int = 409) -> HTMLResponse:
        return _message_receipt(request, text=text, state=state, status_code=status_code)

    action_id = str(form.get("client_action_id") or "").strip()
    until = _later_moment(form.get("until"))
    shown = _shown_parts(form, ref.work_id)
    now = datetime.now(UTC)
    if not action_id or shown is None:
        return answer("This press is not one the row sends; open it again.", status_code=422)
    if until is None or until <= now or until > now + LATER_MAX:
        return answer("That is not a time Later offers; open the row again.", status_code=422)
    db = get_control_db(request)
    reserved = db.reserve_work_action(action_id, ref.work_id, LATER)
    if reserved is None:
        return answer("The deck could not record that; nothing changed.")
    if not reserved:
        pressed = db.work_action(action_id)
        if pressed is not None and pressed.state == "sent":
            return answer(pressed.result or "Already put off.", state="sent", status_code=200)
        if pressed is not None and pressed.state == "failed":
            return answer(pressed.result or "Not put off.")
        return answer("This press may already have put it off; see Parked.", "uncertain", 202)

    def refuse(text: str, status_code: int = 409) -> HTMLResponse:
        db.settle_work_action(action_id, "failed", text)
        return answer(text, status_code=status_code)

    # Decided on a pass built for this press, and only on it (#5341 review): the last pass
    # may be one behind a question, a runtime restart or a Work that moved on, and a detail
    # read beside it neither knows whether the runtime could say what it asks nor whether it
    # still needs you. A pass that is not built (sessions still scanning) or degraded (any
    # read failed, a runtime that cannot say what it asks) decides nothing.
    service = getattr(request.app.state, "work_overview", None)
    before = getattr(service, "overview", None)
    try:
        if service is not None:
            await service.refresh()
    except Exception:  # noqa: BLE001 -- nothing was written; the press is refused
        logger.exception("work overview pass for Later of %s failed", ref.work_id)
    overview = getattr(service, "overview", None)
    if overview is None or overview is before or not _overview_complete(service, overview):
        return refuse("Could not check this Work; try again.")
    # A part the panel showed that waits no more is left as it is.
    rows = waiting_parts(overview.front.needs_you, ref.work_id)
    waiting = {row.card.work_id: row.card for row in rows}
    if not waiting:
        return refuse("Only a Work that needs you can be put off; nothing changed.")
    if set(waiting) - set(shown):
        return refuse("Another part needs you now; open it again. Nothing changed.")
    # A question answered meanwhile is not new; only one the row never showed refuses, the
    # same rule that brings a put-off Work back.
    if any(asked_now(card) - shown[work_id][0] for work_id, card in waiting.items()):
        return refuse("It asks something new; open it again. Nothing changed.")
    stored = db.put_off_works(
        until.isoformat(),
        [(work_id, sorted(shown[work_id][0]), shown[work_id][1]) for work_id in waiting],
    )
    if stored is None:
        return refuse("The deck could not record that; nothing changed.")
    if not stored:
        return refuse("Changed meanwhile; open it again. Nothing changed.")
    many = f"{len(waiting)} Works put" if len(waiting) > 1 else "Put"
    text = f"{many} off until {chat_time(until)}."
    db.settle_work_action(action_id, "done", text)
    try:
        await service.refresh()
    except Exception:  # noqa: BLE001 -- the change is recorded; the next pass shows it
        logger.exception("work overview refresh after Later of %s failed", ref.work_id)
    return answer(text, state="sent", status_code=200)


@router.post("/works/{work_id:path}/visibility", response_class=HTMLResponse)
async def work_visibility(request: Request, work_id: str) -> HTMLResponse:
    """Later (#5341) or Finish (#2510) on a Work.

    This deck's own record: nothing on GitHub or the Work changes. The overview is rebuilt
    straight away, so the row moves on this press rather than the next pass.
    """
    from . import routes_actions

    routes_actions._require_same_origin(request)
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    form = await request.form()
    action = str(form.get("action") or "").strip()
    if action == LATER:
        return await _put_off(request, ref, form)
    db = get_control_db(request)
    if action == FINISH:
        # A person's sign-off on a Work whose issue closed (#2510): this deck's record only.
        detail = await load_work_detail(request.app, ref)
        if detail is None:
            raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
        listed = detail.card.person_items and detail.card.work_state == "done"
        if not detail.card.awaiting_finish and not listed:
            return _message_receipt(
                request,
                text="Only a Work whose issue closed can be finished; nothing changed.",
                state="refused",
                status_code=409,
            )
        if detail.card.finish_held:
            return _message_receipt(
                request,
                text=f"Not finished: {detail.card.finish_held}; nothing changed.",
                state="refused",
                status_code=409,
            )
        # Finishing leaves an open pull request alone, so it asks once, naming it (#3187).
        confirmed = set(str(form.get("confirmed") or "").casefold().split())
        unasked = [
            output
            for output in detail.card.outputs
            if output.is_open and output.label.casefold() not in confirmed
        ]
        if unasked:
            return _message_receipt(
                request,
                text=finish_question(unasked) + " Nothing changed yet.",
                state="refused",
                status_code=409,
            )
        done = _finish(db, ref.work_id)
        if done:
            _release_worktrees(request, ref.work_id)
        text = "Finished. It moves to Recently finished."
    else:
        return _message_receipt(
            request, text="That is not a visibility action.", state="refused", status_code=422
        )
    if not done:
        return _message_receipt(
            request,
            text="The deck could not record that; nothing changed.",
            state="refused",
            status_code=409,
        )
    service = getattr(request.app.state, "work_overview", None)
    if service is not None:
        try:
            await service.refresh()
        except Exception:  # noqa: BLE001 -- the change is recorded; the next pass shows it
            logger.exception("work overview refresh after %s of %s failed", action, ref.work_id)
    return _message_receipt(request, text=text, state="sent")


async def _star(request: Request, work_id: str, starred: bool) -> str | None:
    """Star or unstar a Work (#3116); its canonical id, or None when not recorded.

    A star only reorders: every line reads the star when it next picks.
    """
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    if not get_control_db(request).star_work(ref.work_id, starred):
        return None
    service = getattr(request.app.state, "work_overview", None)
    if service is not None:
        try:
            await service.refresh()
        except Exception:  # noqa: BLE001 -- the star is recorded; the next pass shows it
            logger.exception("work overview refresh after starring %s failed", ref.work_id)
    return ref.work_id


@router.post("/works/{work_id:path}/star", response_class=HTMLResponse)
async def work_star(request: Request, work_id: str) -> HTMLResponse:
    """The Work page's Star and Unstar (#3116): this deck's record only."""
    from . import routes_actions

    routes_actions._require_same_origin(request)
    form = await request.form()
    action = str(form.get("action") or "").strip()
    if action not in (STAR, UNSTAR):
        return _message_receipt(
            request, text="That is not a star action.", state="refused", status_code=422
        )
    if await _star(request, work_id, action == STAR) is None:
        return _message_receipt(
            request,
            text="The deck could not record that; nothing changed.",
            state="refused",
            status_code=409,
        )
    text = (
        "Starred: it goes ahead in the merge queue, the job queue and review starts."
        if action == STAR
        else "Unstarred: it waits its normal turn from now on."
    )
    return _message_receipt(request, text=text, state="sent")


@router.put("/api/works/{work_id:path}/star")
async def put_work_star(request: Request, work_id: str) -> JSONResponse:
    """Star a Work for an agent asked to (#3116); repeating it changes nothing."""
    return await _star_json(request, work_id, True)


@router.delete("/api/works/{work_id:path}/star")
async def delete_work_star(request: Request, work_id: str) -> JSONResponse:
    """Unstar a Work (#3116); unstarring an unstarred Work changes nothing."""
    return await _star_json(request, work_id, False)


@router.post("/api/work-worktrees/release-closed")
async def post_release_closed_worktrees(request: Request) -> JSONResponse:
    """Host-janitor's daily ask: give back closed Works' idle worktrees (#4148)."""
    return JSONResponse(await release_closed_work_worktrees(request.app))


class AgentMessageRequest(BaseModel):
    text: str
    #: The sending chat's own session key.
    sender: str = Field(alias="from")
    #: The caller's own name for this message: a retry under it is sent once (#3909 review).
    id: str = Field(default="", max_length=200)
    #: The ``ref`` of the ``asking`` entry of ``/question`` this answers: it goes to the chat
    #: that asked, not surely the Work's owning chat (#5535 review 12).
    question: str = Field(default="", max_length=200)
    #: The deck chat passes on the owner's newest message to it as their answer (#5564),
    #: with ``from`` its own session token, never its key, which every chat can read.
    owner_answer: bool = False
    #: The owner's message as the deck chat read it: a newer one stops the relay (#5564).
    owner_words: str = Field(default="", max_length=20_000)
    # The deck chat's reply the owner answered, as it wrote it: with owner_words, which turn of
    # the owner's it passes on (#5564 review), since the same words can answer two questions.
    answered_reply: str = Field(default="", max_length=20_000)


#: How long after the owner's message the deck chat may pass it on as their answer (#5564):
#: as long as it may press Merge on it.
OWNER_ANSWER_S = 15 * 60
OWNER_ANSWER_HINT = (
    "This message cannot grant approval. If it passes on the owner's answer to that Work's"
    ' question, send it again with "owner_answer": true, "owner_words": "<their newest'
    ' message, exactly>" and "answered_reply": "<your reply they answered, exactly>",'
    ' with "from": "<value of $AGENTDECK_SESSION_TOKEN>". That reply must name the Work as'
    " owner/repo#n, with no link and no other issue or pull request; when you ask the owner"
    " about a Work's question, name it so."
)


@router.post("/api/works/{work_id:path}/message")
async def post_work_message(
    request: Request, work_id: str, body: AgentMessageRequest
) -> JSONResponse:
    """An agent's message to the chat running another Work (#3908).

    That agent never reads later edits or comments on its issue, so this is how a request is
    changed or corrected once its Work started. Sent once per sender, Work and ``id``; with no
    ``id``, every call is a new message. ``question`` sends it to the chat asking that
    question, and refuses it once nothing asks it.

    ``owner_answer`` (deck chat only, #5564) quotes the owner's newest message to the deck
    chat from its page, as the deck holds it, so the Work may take it as the owner's answer.
    It is refused when no such message stands or it is older than ``OWNER_ANSWER_S``, and
    while a chat of the Work other than its owning one asks them something (#5535 review 18).
    """
    from ..work_message import MessageRefused, reply_names_only, send
    from .deps import resolve_chat_key

    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    state = request.app.state.app_state
    if body.owner_answer:
        # A key is readable by every chat; only the token proves the caller is that chat.
        token_key = state.session_key_for_token(body.sender.strip())
        if token_key is None or not meta_chat.is_deck_chat(
            state, getattr(request.app.state, "db", None), token_key
        ):
            raise HTTPException(
                status_code=403,
                detail="only the deck chat passes on the owner's answer, with its own session"
                " token as from; nothing was sent",
            )
        sender_key = token_key
    else:
        sender_key, _session = resolve_chat_key(request, body.sender.strip())
    messages = getattr(request.app.state, "scheduled_messages", None)
    if messages is None:
        raise HTTPException(status_code=503, detail="the deck cannot send messages right now")
    # Resolve the ref and every asker from the same pass, before reading the owner's words.
    question = body.question.strip()
    overview = await _whole_overview(request) if question or body.owner_answer else None
    asked = _asker_of(request, overview, ref, question) if question else None
    asking = _asking_chats(request, overview, ref) if body.owner_answer else ()
    from_deck_chat = meta_chat.is_deck_chat(
        state, getattr(request.app.state, "db", None), sender_key
    )
    said = None
    if body.owner_answer:
        if not from_deck_chat:
            raise HTTPException(
                status_code=403,
                detail="only the deck chat passes on the owner's answer; nothing was sent",
            )
        said = state.person_words.get(state.chat_identity_key(sender_key))
        if said is None:
            raise HTTPException(
                status_code=409,
                detail="the deck holds no message of the owner's in the deck chat (taken back,"
                " or sent before the deck restarted); nothing was sent. Answer the Work's"
                " question box if it has one, or ask the owner to say their answer again",
            )
        if datetime.now(UTC) - said.at > timedelta(seconds=OWNER_ANSWER_S):
            raise HTTPException(
                status_code=409,
                detail=f"the owner's newest message in the deck chat is over"
                f" {OWNER_ANSWER_S // 60} minutes old; nothing was sent. Ask them to say"
                " their answer again",
            )
        # Voice mode adds the deck's own lines to the message: passed on with them or without.
        # Only the stored message is taken apart, so the copy may differ in spacing anywhere.
        own, cautions, _line = split_page_lines(said.words)
        if not own.strip():
            raise HTTPException(
                status_code=409,
                detail="the owner's newest message to the deck chat holds no words of theirs"
                " (a file alone, say); nothing was sent. Ask them to answer in words",
            )
        whole = (said.words, own, f"{own} {cautions}")
        # The deck chat reads the deck notes this very message carried in front of it (#4303).
        # Compared with those, never guessed from the copy: a note may hold any text (review).
        pending = getattr(request.app.state, "pending_events", None)
        notes = pending.carried(said.send_id) if pending is not None else []
        passed = body.owner_words.split()
        if not any(passed in (form.split(), with_notes(notes, form).split()) for form in whole):
            raise HTTPException(
                status_code=409,
                detail="owner_words is not the owner's newest message to the deck chat (they"
                " wrote again, or it was retyped); nothing was sent. Pass their newest message"
                " exactly as it reads, without any deck notes in front of it, if it is the answer",
            )
        # Heard read aloud, only a part of the reply is ``said.reply`` (#5767).
        replies = [(reply or "").split() for reply in (said.whole_reply or said.reply, said.reply)]
        if body.answered_reply.split() not in replies:
            # Name the reply it holds (#5961): in a voice conversation it may not be the newest.
            held = " ".join(replies[0])
            which = (
                f' The deck holds the reply that begins "{held[:160]}" as the one they answered.'
                if held
                else " The deck holds no reply of yours as the one they answered: ask them again."
            )
            raise HTTPException(
                status_code=409,
                detail="answered_reply is not your reply the owner's newest message answered"
                " (you asked again since, or it was retyped); nothing was sent. Pass that"
                " reply exactly as you wrote it, if that is the turn you pass on." + which,
            )
        # Both name it: what they heard, and the whole reply the deck chat takes it to answer.
        unnamed = reply_names_only(said.reply or "", ref) or (
            reply_names_only(said.whole_reply, ref) if said.whole_reply else None
        )
        if unnamed:
            raise HTTPException(
                status_code=409,
                detail=f"your reply the owner answered {unnamed}; nothing was sent. Ask them"
                f" about that Work alone, as {ref.repository}#{ref.number} with"
                " no link and no other #, then pass on that answer",
            )
    try:
        sent = send(
            state,
            messages,
            ref,
            sender_key,
            body.text,
            body.id,
            from_deck_chat=from_deck_chat,
            owner_words=said,
            asked=asked,
            asking=asking,
        )
    except MessageRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from None
    answer = {
        "work_id": ref.work_id,
        "chat": sent.chat_id,
        "message_id": sent.message_id,
        "sent": True,
        "already_sent": not sent.new,
    }
    if from_deck_chat and said is None:
        # A deck chat whose brief predates owner_answer learns it here (#5564 review): its
        # leg keeps that brief until it rests an hour.
        answer["note"] = OWNER_ANSWER_HINT
    return JSONResponse(answer, status_code=202)


class WorkNoticeRequest(BaseModel):
    #: The id of the deck chat's message this notice answers, from that message's footer.
    reply_to: str = Field(max_length=200)
    #: ``answered``, or a short fixed name of one later update.
    update: str = Field(max_length=200)
    text: str = Field(max_length=20_000)
    #: The replying chat's own session key.
    sender: str = Field(alias="from")


@router.post("/api/sessions/{session_key}/notes")
async def post_work_notice(
    request: Request, session_key: str, body: WorkNoticeRequest
) -> JSONResponse:
    """A Work's notice back to the deck chat about a message it sent that Work (#5227).

    Kept as a pending deck note (#4303), with one short wake for the deck chat that the note
    rides in front of (#5333). One note and one wake per message and update, so a retry
    stores nothing more; its answer says what became of the first."""
    from ..work_message import MessageRefused, store_notice
    from .deps import resolve_chat_key

    state = get_state(request)
    db = getattr(request.app.state, "db", None)
    messages = getattr(request.app.state, "scheduled_messages", None)
    # Who may receive one is the message's own header, which names the deck chat that sent
    # it: ``store_notice`` refuses any other key, the current deck chat's included.
    replier_key, _session = resolve_chat_key(request, body.sender.strip())
    if db is None or messages is None:
        raise HTTPException(status_code=503, detail="the deck cannot keep notes right now")
    try:
        notice = store_notice(
            state, db, messages, session_key, replier_key, body.reply_to, body.update, body.text
        )
    except MessageRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from None
    return JSONResponse(
        {
            "stored": True,
            "note_id": notice.note_id,
            "work": notice.work,
            "taken": notice.taken,
            "wake": notice.wake,
            "next": notice.next,
        },
        status_code=202,
    )


async def _star_json(request: Request, work_id: str, starred: bool) -> JSONResponse:
    found = await _star(request, work_id, starred)
    if found is None:
        raise HTTPException(status_code=409, detail="the deck could not record the star")
    return JSONResponse({"work_id": found, "starred": starred})


# A wayfinder map's moved boxes (#3627): each key at most this long, each place this near.
MAP_LAYOUT_KEY = 300
MAP_LAYOUT_FAR = 100_000.0


@router.put("/api/works/{work_id:path}/map-layout")
async def put_map_layout(request: Request, work_id: str) -> JSONResponse:
    """Move one of a wayfinder map's boxes, or put them all back (#3627).

    ``{"box": "<box key>", "at": [x, y]}`` moves one box, ``"at": null`` puts it back in the
    server's layout, and ``{"reset": true}`` puts every box back. One box per request, so
    two devices moving different boxes never erase each other's move. One layout per map:
    every device draws the same. ``wayfinder_map.js`` sends it when a drag ends."""
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="the body is not JSON") from None
    control = getattr(request.app.state, "control_db", None)
    if isinstance(body, dict) and body.get("reset") is True:
        done = control is not None and control.reset_wayfinder_layout(ref.work_id)
    else:
        key = body.get("box") if isinstance(body, dict) else None
        at = body.get("at") if isinstance(body, dict) else None
        if not isinstance(key, str) or not key or len(key) > MAP_LAYOUT_KEY:
            raise HTTPException(status_code=400, detail="box must name one box")
        if at is not None and not (
            isinstance(at, list)
            and len(at) == 2
            and all(
                isinstance(v, int | float)
                and not isinstance(v, bool)
                and math.isfinite(v)
                and abs(v) <= MAP_LAYOUT_FAR
                for v in at
            )
        ):
            raise HTTPException(status_code=400, detail="at must be [x, y] or null")
        place = (round(float(at[0]), 1), round(float(at[1]), 1)) if at is not None else None
        done = control is not None and control.move_wayfinder_box(ref.work_id, key, place)
    if not done:
        raise HTTPException(status_code=409, detail="the deck could not save the layout")
    get_state(request).bus.publish(WORKS_TOPIC)
    moved = control.wayfinder_layout(ref.work_id)
    return JSONResponse({"work_id": ref.work_id, "boxes": len(moved)})


def _overview_complete(service: Any, overview: Any) -> bool:
    """Whether ``overview`` is one the deck built with every read working (#5280).

    Only then does a Work, or its question, missing from it mean it is not there: before the
    first build ``current`` answers an empty one, and a pass whose read failed is ``degraded``.
    """
    return (
        overview is not None
        and overview is getattr(service, "overview", None)
        and not overview.degraded
    )


async def _whole_overview(request: Request) -> Any:
    """The last pass, when it read everything: one that missed a read proves neither that a
    chat asks nor that it does not, so nothing is sent on it."""
    service = getattr(request.app.state, "work_overview", None)
    overview = await service.current() if service is not None else None
    if not _overview_complete(service, overview):
        raise HTTPException(
            status_code=503, detail="the deck cannot see what it asks now; nothing sent, retry"
        )
    return overview


def _asker_of(request: Request, overview: Any, ref: WorkRef, question: str) -> dict[str, Any]:
    """The chat asking ``question``: none since the epic question relay went (#5829)."""
    raise HTTPException(status_code=409, detail="that question no longer asks; nothing sent")


def _asking_chats(request: Request, overview: Any, ref: WorkRef) -> set[str]:
    """Every chat of the Work that asks the person something, its question named yet or not."""
    identity = get_state(request).chat_identity_key
    asking = set()
    for card in overview.cards:
        if card.work_id != ref.work_id:
            continue
        waiting = waiting_attention(card)
        asking.update(identity(item.session_key) for item in waiting if item.asks)
    return asking


@router.get("/api/works/{work_id:path}/question")
async def get_work_question(request: Request, work_id: str) -> JSONResponse:
    """The Work's open questions, each with how to answer it (#3481).

    A question box (``answer_with: question_box``) is answered only by ``POST``ing to
    its ``answer_url``; a chat message reaches the chat but leaves the box open, so the
    Work keeps showing Needs answer. A question asked in a reply has no box, and a
    message to the chat is its answer (``answer_with: message``). An empty list means the
    Work asks nothing only when ``complete`` is true (#5280). ``asking`` names each question
    an epic's chat is told of by the ``ref`` in that message (#5535 review 12). A box is
    answered in the ``questions`` entry with the same ``ref``: ``asking`` is from the last
    pass and the boxes are read now, so a chat's next box never stands for its last one, and
    a question whose chat shows another box by now, or none, is left out (reviews 13, 14).
    """
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    service = getattr(request.app.state, "work_overview", None)
    overview = await service.current() if service is not None else None
    card = next(
        (card for card in (overview.cards if overview else ()) if card.work_id == ref.work_id),
        None,
    )
    asks = _open_asks(request, ref, card)
    questions = [{**each, "ref": ""} for each in _work_questions(request, asks)]
    # The epic question relay went with the Work keeper (#5829): nothing is told on.
    asking: list[dict[str, str]] = []
    return JSONResponse(
        {
            "work_id": ref.work_id,
            "listed": card is not None,
            "complete": _overview_complete(service, overview),
            "questions": questions,
            "asking": asking,
        },
        headers={"Cache-Control": "no-cache"},
    )


# How many of the newest status-log rows a Work's status read carries (#4827).
WORK_STATUS_LOG_ROWS = 5


# A GitHub owner or repository name, and a link's fragment such as ``issuecomment-123``.
_GITHUB_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_LINK_ANCHOR = re.compile(r"[A-Za-z0-9_-]{1,100}")


async def _has_work_page(app, ref: WorkRef) -> bool:
    """Whether ``/works/<ref>`` draws a page rather than a 404: the Work page's own rule.

    The inventory first, a single keyed lookup; then another deck's Work (#3834); then
    ``load_work_detail`` itself, which also draws an unstarted issue with a start label, a
    parent issue and its sub-issues (#3558, #3622) from a fresh snapshot.
    """
    db = getattr(app.state.app_state, "db", None)
    if db is not None and await asyncio.to_thread(in_inventory, db, ref):
        return True
    if other_deck_work(app, ref) is not None:
        return True
    # The page's own call, workspace included: a claimed workspace alone draws a page too.
    return await load_work_detail(app, ref, wait_for_issue=False) is not None


@router.get("/issue-link/{owner}/{repo}/{number:int}")
async def issue_link(
    request: Request, owner: str, repo: str, number: int, anchor: str = ""
) -> RedirectResponse:
    """A GitHub issue link in a chat message: its Work's page when the deck has one (#5141).

    The owner chose "always the Work". An issue no Work names goes on to GitHub as before,
    at the comment the link pointed at.
    """
    names_ok = all(
        _GITHUB_NAME.fullmatch(name) and name not in (".", "..") for name in (owner, repo)
    )
    if not names_ok or number < 1:
        raise HTTPException(status_code=404, detail="not an issue")
    ref = WorkRef.from_issue(IssueRef(f"{owner}/{repo}".lower(), number))
    if await _has_work_page(request.app, ref):
        target = work_href(ref.work_id)
    else:
        target = f"https://github.com/{owner}/{repo}/issues/{number}"
        if _LINK_ANCHOR.fullmatch(anchor):
            target += f"#{anchor}"
    response = RedirectResponse(target, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    return response


class WorkDateBody(BaseModel):
    """``PUT …/date``: the moment, with its time zone, and the chat that sets it."""

    until: str = Field(min_length=1, max_length=64)
    sender: str = Field(alias="from", min_length=1, max_length=200)


def _date_json(date: WorkDate | None) -> dict[str, Any] | None:
    if date is None:
        return None
    until = date.until.astimezone().isoformat() if date.until is not None else None
    return {"until": until, "set_by": date.set_by, "set_at": date.written_at}


async def _date_change(request: Request, change: Callable[[], Any]) -> Any:
    """Make one change to a Work's date and draw it, or say nothing changed."""
    try:
        changed = await asyncio.to_thread(change)
    except sqlite3.Error:
        logger.exception("a Work date could not be stored")
        raise HTTPException(
            status_code=503, detail="the deck could not record that; nothing changed"
        ) from None
    service = getattr(request.app.state, "work_overview", None)
    try:
        if service is not None:
            await service.refresh()
    except Exception:  # noqa: BLE001 -- the change is recorded; the next pass shows it
        logger.exception("work overview refresh after a date change failed")
    return changed


@router.get("/api/works/{owner}/{repo}/{number:int}/date")
async def get_work_date(request: Request, owner: str, repo: str, number: int) -> JSONResponse:
    """The day a Work waits for (#5766), or ``null``."""
    ref = WorkRef.from_issue(IssueRef(f"{owner}/{repo}".lower(), number))
    try:
        date = await asyncio.to_thread(get_control_db(request).work_date, ref.work_id)
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="the deck could not read the date") from None
    return JSONResponse({"work_id": ref.work_id, "date": _date_json(date)})


@router.put("/api/works/{owner}/{repo}/{number:int}/date")
async def put_work_date(
    request: Request, owner: str, repo: str, number: int, body: WorkDateBody
) -> JSONResponse:
    """Do not wait for the person with this Work before a moment (#5766, ``work_date``).

    Any open issue, started or not. The questions the Work asks now are stored with the date,
    so only a newer one ends it early: they are read from a pass built for this request, and
    without a complete one nothing is written.
    """
    from .deps import resolve_chat_key

    ref = WorkRef.from_issue(IssueRef(f"{owner}/{repo}".lower(), number))
    until = parse_time(body.until.strip())
    if until is None:
        raise HTTPException(
            status_code=422,
            detail="until must be an ISO time with its time zone, such as 2027-01-04T08:00+02:00",
        )
    if until <= datetime.now(UTC):
        raise HTTPException(status_code=422, detail="until is in the past; nothing changed")
    sender, _session = resolve_chat_key(request, body.sender.strip())
    service = getattr(request.app.state, "work_overview", None)
    before = getattr(service, "overview", None)
    card = None
    try:
        if service is not None:
            await service.refresh()
        overview = getattr(service, "overview", None)
        checked = overview is not before and _overview_complete(service, overview)
        if checked:
            card = next((c for c in overview.cards if c.work_id == ref.work_id), None)
            card = card or await load_work_card(request.app, ref)
    except Exception:  # noqa: BLE001 -- nothing was written; the request is refused
        logger.exception("the date of %s was not set", ref.work_id)
        checked = False
    if not checked:
        raise HTTPException(
            status_code=503, detail="the deck could not check this Work; nothing changed, try again"
        )
    if card is None:
        raise HTTPException(status_code=404, detail="the deck finds no such issue")
    if card.work_state == "done" and not card.awaiting_finish:
        raise HTTPException(status_code=409, detail="this Work is finished; nothing changed")
    control = get_control_db(request)
    asked = asked_now(card)
    date, replaced = await _date_change(
        request, lambda: control.set_work_date(ref.work_id, until, asked, sender)
    )
    return JSONResponse(
        {"work_id": ref.work_id, "date": _date_json(date), "replaced": _date_json(replaced)}
    )


@router.delete("/api/works/{owner}/{repo}/{number:int}/date")
async def delete_work_date(request: Request, owner: str, repo: str, number: int) -> JSONResponse:
    """Take a Work's date off (#5766): it waits for the person again as any Work does."""
    ref = WorkRef.from_issue(IssueRef(f"{owner}/{repo}".lower(), number))
    control = get_control_db(request)
    removed = await _date_change(request, lambda: control.clear_work_date(ref.work_id))
    return JSONResponse({"work_id": ref.work_id, "date": None, "removed": _date_json(removed)})


@router.get("/api/works/{owner}/{repo}/{number:int}")
async def get_work_status(request: Request, owner: str, repo: str, number: int) -> JSONResponse:
    """How one Work is going, in one read, from what the deck already holds (#4827).

    The deck chat answered "how is Work X going" by reading the issue's comments, its pull
    requests and transcripts with gh, often the same issue several times in one leg. This
    is the front page's row for it (``population_rows``: its section key, its ``bucket``
    label, headline, reason and line, and ``attention``, what it waits on the person for: a
    sub-issue under its parent has the section ``folded`` even while it asks, #5280; an
    empty or other value means it does not ask only when ``complete`` is true),
    the Work summary's background, problem and solution, its open questions (each with how
    to answer it, as ``/question`` lists them; read that for a question box's options), its
    pull requests as the deck's cached rows have them, its last few status-log rows and the
    first sentence of its owning chat's last reply. No GitHub read is made here. On a Work
    the Work Controller runs, ``controller`` holds its status, blockers (who acts and the next
    step) and pull requests, the same the screens show (#5826); ``None`` elsewhere.
    """
    ref = WorkRef.from_issue(IssueRef(f"{owner}/{repo}".lower(), number))
    service = getattr(request.app.state, "work_overview", None)
    overview = await service.current() if service is not None else None
    card = next(
        (card for card in (overview.cards if overview else ()) if card.work_id == ref.work_id),
        None,
    )
    row = next(
        (
            row
            for row in (population_rows(overview) if overview is not None else ())
            if row["work_id"] == ref.work_id
        ),
        None,
    )
    collector = getattr(request.app.state, "collector", None)
    control = get_control_db(request)
    resolution, log = await asyncio.gather(
        asyncio.to_thread(control.work_resolution, ref.work_id),
        asyncio.to_thread(control.work_status_log, work_id=ref.work_id, limit=WORK_STATUS_LOG_ROWS),
    )
    questions = [
        {key: item[key] for key in ("question", "answer_with", "answer_url", "chat_title")}
        for item in _work_questions(request, _open_asks(request, ref, card))
    ]
    return JSONResponse(
        {
            "work_id": ref.work_id,
            "ref": f"{ref.repository}#{ref.number}",
            "listed": card is not None,
            # Before every account was scanned once, a Work known only through its chats may
            # still be missing: ``listed: false`` then is not "not on the deck".
            "ready": collector.initial_scans_finished() if collector is not None else True,
            "complete": _overview_complete(service, overview),
            "title": card.title if card is not None else "",
            "href": card.href if card is not None else "",
            "issue_state": card.work_state if card is not None else "",
            "section": row["section"] if row is not None else "",
            "attention": row["attention"] if row is not None else "",
            "bucket": row["bucket"] if row is not None else "",
            "headline": row["headline"] if row is not None else "",
            "reason": row["reason"] if row is not None else "",
            "line": row["line"] if row is not None else "",
            "summary": {
                "background": resolution.background if resolution is not None else "",
                "problem": resolution.problem if resolution is not None else "",
                "solution": resolution.solution if resolution is not None else "",
                "updated_at": (
                    resolution.updated_at.isoformat()
                    if resolution is not None and resolution.updated_at is not None
                    else None
                ),
            },
            "questions": questions,
            "pull_requests": [
                {
                    "ref": f"{output.repository}#{output.number}" if output.number else "",
                    "url": output.url,
                    "title": output.title,
                    "state": output.state,
                    "draft": output.draft,
                    "head": output.head[:12],
                    "merge_state": output.merge_state,
                }
                for output in (card.outputs if card is not None else ())
            ],
            "status_log": [
                {
                    "at": point.at.isoformat(),
                    "section": point.section,
                    "category": point.category,
                    "headline": point.headline,
                }
                for point in reversed(log)
            ],
            "last_reply": _last_reply(request, ref, card),
            "controller": await _controller_json(request, ref, card),
        },
        headers={"Cache-Control": "no-cache"},
    )


async def _controller_json(request: Request, ref: WorkRef, card) -> dict[str, Any] | None:
    """What the Work Controller shows of this Work (#5826), the same as its row and page:
    ``None`` when the Controller does not run its repository. A Work not on the overview is
    asked about here; ``known: false`` says the Controller has no decision to show."""
    from ..work_controller import view as controller_view

    view = getattr(card, "controller", None) if card is not None else None
    if view is None:
        await controller_view.read_views(request.app, [ref.work_id])
        view = controller_view.view_of(request.app, ref.work_id)
    if view is None:
        return None
    return {
        "known": view.known,
        "why_unknown": view.why,
        "status": view.status,
        "ready_seq": view.ready_seq,
        "blockers": [
            {"cause": b.cause, "subject": b.subject, "party": b.party, "next_step": b.next_step}
            for b in view.blockers
        ],
        "pull_requests": [
            {"ref": pull.ref, "url": pull.url, "state": pull.state, "draft": pull.draft,
             "head": pull.head[:12], "base": pull.base, "read": bool(pull.state)}
            for pull in view.pulls
        ],
    }


def _last_reply(request: Request, ref: WorkRef, card) -> dict[str, Any] | None:
    """The first sentence of the Work's owning chat's last reply, with when and which chat;
    the chat the Work opens into when no chat owns it, else ``None``."""
    from ..chat_owners import owner_of_issue
    from ..work_derived import first_sentence

    state = get_state(request)
    owner = owner_of_issue(state, ref.repository, ref.number)
    chat = state.chat_by_id(owner[0]) if owner is not None else None
    leg = state.current_session_for_chat(chat) if chat is not None else None
    leg = leg or (state.sessions.get(owner[0]) if owner is not None else None)
    if leg is None and card is not None and card.chat_key:
        leg = state.sessions.get(card.chat_key)
    if leg is None:
        return None
    said = first_sentence(str(getattr(leg, "last_text", "") or ""))
    # ``last_message_at`` dates the newest text message, the agent's only when it spoke last;
    # ``last_activity`` moves on with every tool call, so it never dates the reply.
    at = getattr(leg, "last_message_at", None) if leg.last_role == "agent" else None
    return {
        "session_key": leg.key,
        "chat_title": getattr(leg, "display_title", "") or leg.key,
        "first_sentence": said,
        "at": at.isoformat() if isinstance(at, datetime) else None,
    }


def _work_questions(request: Request, asks: Sequence[tuple]) -> list[dict[str, Any]]:
    """The Work's open questions (``_open_asks``) as ``/question`` lists them (#3481)."""
    return [
        {
            "session_key": key,
            "chat_title": title,
            "question": question,
            "answer_with": "question_box" if interaction is not None else "message",
            "interaction": interaction.answer_json() if interaction is not None else None,
            # Each question's own name for a keeper's pick (#4980), and the picks held.
            "question_keys": _question_keys(interaction),
            "advice": _question_advice(request, key, interaction),
            "answer_body": _answer_body(interaction) if interaction is not None else None,
            "answer_url": (
                f"/api/sessions/{key}/interaction"
                if interaction is not None
                else f"/sessions/{key}/inject"
            ),
        }
        for key, title, question, interaction in asks
    ]


def _open_asks(request: Request, ref: WorkRef, card) -> list[tuple[str, str, str, Any]]:
    """``(chat key, chat title, question, box or None)`` for each question the Work asks.

    ``/question`` (#3481) and a front-page row's panel (#5341) both read them here, so a row
    offers exactly the boxes the API lists. A box is the chat's live pending interaction.
    """
    asks: list[tuple[str, str, str, Any]] = []
    boxes: set[str] = set()
    for item in waiting_attention(card) if card is not None else ():
        if not item.asks:
            continue
        interaction = None
        key = item.session_key
        if item.interaction:
            try:
                account, session, provider = resolve_current_leg(request, item.session_key)
            except HTTPException:
                continue
            interaction = provider.pending_interaction(account, session)
            if interaction is None:
                continue
            key = session.key
            boxes.add(key)
        asks.append((key, item.chat_title, item.question, interaction))
    # A deck-run Work reads Needs answer from its owning chat's box itself (``derived_for``),
    # whether or not Deckhand has a card for that chat, so the box is read the same way (#3503).
    owner = _owner_box(request, ref) if card is not None else None
    if owner is not None and owner[0].key not in boxes:
        session, interaction = owner
        asked = next((q.prompt for q in interaction.questions if q.prompt.strip()), "")
        question = (asked or interaction.message or interaction.title or "").strip()
        asks.append((session.key, session.display_title or session.key, question, interaction))
    return asks


def _question_keys(interaction: Any) -> dict[str, str]:
    from .. import step_questions

    if interaction is None or interaction.kind != "question":
        return {}
    return {q.id: step_questions.question_key(interaction, q) for q in interaction.questions}


def _question_advice(request: Request, session_key: str, interaction: Any) -> dict:
    from .. import step_questions

    chat_id = get_state(request).chat_identity_key(session_key)
    held = step_questions.advice_for(request.app.state.db, chat_id, interaction)
    return {qid: {"option": a.option, "why": a.why} for qid, a in held.items()}


def _answer_body(interaction: Any) -> dict:
    """The JSON body for the box's ``answer_url``, each answer a placeholder (#4830).

    The asking chat puts the owner's answer in; without the example it read the route's
    source to learn the shape. Never a real option or decision: a body posted unchanged
    would answer for the owner (approve a tool run, pick an option), so the answer route
    refuses the placeholder instead.
    """
    body: dict[str, Any] = {"interaction_id": interaction.id}
    if interaction.questions:
        body["answers"] = {
            question.id: [meta_chat.ANSWER_PLACEHOLDER] for question in interaction.questions
        }
    # An MCP form has both: its answers, and accept to send them (#4830).
    if interaction.decisions:
        body["decision"] = meta_chat.ANSWER_PLACEHOLDER
    return body


def _owner_box(request: Request, ref: WorkRef) -> tuple[Any, Any] | None:
    """The Work's owning chat's working leg and its open interaction, else ``None``."""
    from ..chat_owners import owner_of_issue

    state = get_state(request)
    owner = owner_of_issue(state, ref.repository, ref.number)
    chat = state.chat_by_id(owner[0]) if owner is not None else None
    leg = state.current_session_for_chat(chat) if chat is not None else None
    leg = leg or (state.sessions.get(owner[0]) if owner is not None else None)
    if leg is None:
        return None
    try:
        account, session, provider = resolve_current_leg(request, leg.key)
    except HTTPException:
        return None
    interaction = provider.pending_interaction(account, session)
    return (session, interaction) if interaction is not None else None


@router.post("/works/{work_id:path}/title", response_class=HTMLResponse)
async def work_rename(request: Request, work_id: str) -> HTMLResponse:
    """Give a Work a name of its own on this deck, or clear it (#2328).

    The name is stored with the Work (``work_metadata``) and shown wherever the Work is, the
    front page included. The GitHub issue is never renamed. An empty name, or ``action=clear``,
    restores the derived title. Setting the same name again changes nothing, so a replay is
    harmless.
    """
    from . import routes_actions

    routes_actions._require_same_origin(request)
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    form = await request.form()
    action = str(form.get("action") or "save").strip()
    title = "" if action == "clear" else normalize_title(form.get("title"))
    detail = await load_work_detail(request.app, ref)
    if detail is None:
        raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
    if not get_control_db(request).set_work_title(ref.work_id, title):
        return _message_receipt(
            request,
            text="The deck could not record that; the name did not change.",
            state="refused",
            status_code=409,
        )
    service = getattr(request.app.state, "work_overview", None)
    if service is not None:
        try:
            await service.refresh()
        except Exception:  # noqa: BLE001 -- the name is recorded; the next pass shows it
            logger.exception("work overview refresh after renaming %s failed", ref.work_id)
    text = f"Renamed to “{title}”." if title else "Back to the automatic title."
    receipt = _message_receipt(request, text=text, state="sent")
    # The new name rides back with the receipt, so it shows at once rather than at the
    # stream's next push: the status section, which holds the heading, is swapped out of band,
    # still bound to the page's stream (#3228).
    renamed = await load_work_detail(request.app, ref)
    if renamed is None:
        return receipt
    status = dict(render_work_sections(get_templates(request), renamed)).get("status", "")
    oob = (
        '<div id="work-sec-status" class="work-sec" sse-swap="work-status" hx-swap="innerHTML"'
        f' data-hold-in-use hx-swap-oob="true">{status}</div>'
    )
    return HTMLResponse(receipt.body.decode() + oob, status_code=receipt.status_code)
