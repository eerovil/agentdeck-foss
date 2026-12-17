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
import contextlib
import dataclasses
import hashlib
import json
import logging
import math
import re
import shutil
import sqlite3
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from markupsafe import Markup
from pydantic import BaseModel, Field

from .. import activity as activity_report
from .. import meta_chat, review_history, wayfinder_map, work_actions, work_counter
from ..board_watch import BOARD_TOPIC
from ..models import Capability, IssueRef
from ..note_text import with_notes
from ..state import REVIEWS_TOPIC, PersonWords
from ..voice_mode import split_page_lines
from ..work import WorkRef
from ..work_actions import STAR, UNSTAR, WorkActionPress, finish_question
from ..work_attention import FINISH, HIDE, ISSUE_CLOSED
from ..work_claims import assignee_of, own_assignee, run_gh_write, start_issue, take_over
from ..work_facts import _stamp as stamp_at
from ..work_hidden import LATER, UNHIDE, asked_in_chat_key, asked_now, box_question_ids
from ..work_overview import (
    WorkCandidate,
    archived_works,
    bucket_works,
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
from ..work_start import release_closed_work_worktrees, release_work_worktrees, start_action_id
from ..work_status_log import flaps
from ..work_story import DONE, waiting_attention
from ..work_wording import plain_words
from ..work_workspace import parse_work_id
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
    _release_handles,
    _work_candidates,
    asked_questions,
    design_verdicts,
    envelope_rows,
    forget_unsent,
    front_row_html,
    gather_pass_off_loop,
    load_work_detail,
    mark_sent,
    needs_you_rows,
    needs_you_stops,
    note_work_opened,
    note_work_visited,
    other_deck_work,
    population_rows,
    render_changed_sections,
    render_work_sections,
    row_renders,
    row_stub,
    runtime_queue,
    sessions_scanned,
    start_chat_title,
    start_follow_up_round,
    tree_revision,
    work_checkouts,
    work_pulls,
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
# A Work page slower than this logs where its time went (#2654).
SLOW_WORK_PAGE_MS = 1000.0
logger = logging.getLogger(__name__)

# A server-side refusal (5xx) whose HTML body is meant to be read: refusal_swap.js swaps
# only a 5xx carrying this header, so any other 5xx keeps htmx's own error path (#5092).
REFUSAL_SWAP_HEADER = "X-AgentDeck-Refusal"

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
        # The front page's own overview: the rows Hide took out of its Needs you (#2238).
        service = getattr(request.app.state, "work_overview", None)
        overview = await service.current() if service is not None else None
        response = get_templates(request).TemplateResponse(
            request, "works.html", {"view": view, "work_overview": overview or WorkOverview()}
        )
        response.headers["Cache-Control"] = "no-cache"
        return response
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


def _page_rows(app, snapshot, queue, items: Sequence) -> tuple:
    """One page's rows through the front page's own card and row path, so they look exactly
    like the live ones: Show older's (#4289) and Recently created's (#5064). In a thread."""
    from ..jobs import WorkRows
    from ..work_story import front_row
    from .work_view import _card, gather_facts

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
        built.append(front_row(card, current=item.live))
    return tuple(built)


async def older_finished(
    app, *, before: str = "", project: str = "", q: str = "", limit: int | None = None
) -> OlderPage:
    """One page of the Works under Recently finished's Show older (#4289).

    Every Work the Archived Works view held (nothing current and no activity for a week, the
    durable inventory's included), plus every finished Work the front page does not draw: the
    live list keeps only its newest few. Closed Works first, newest close first; then the
    rest by last activity; a Work with neither time goes last. ``before`` is the cursor the
    last page handed out, a time and a Work id rather than a position, so a Work finishing between
    presses neither skips nor repeats a row. ``project`` is the front page's project tab and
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
        hidden = {row.card.work_id for row in front.hidden}
        for row in front.rows:
            for one in (row, *row.children):
                if one.card.work_id not in hidden:
                    drawn.add(one.card.work_id)

    def read() -> tuple:
        # The ``works`` inventory and the issue records, in one thread hop (#4845).
        archived = archived_works(buckets, work_inventory(snapshot.state.db))
        # Active Works too: a Work just closed can still count as Active (its chat ran on),
        # and the live list draws only its newest few finished ones.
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
        if not closed and work_id not in archived_ids:
            continue  # a quiet recent Work that never finished: `/works` lists it
        # The front page's tab names the project; a repository's own name is taken too.
        if wanted and wanted not in {
            work_project(item.ref.repository, snapshot.board).casefold(),
            item.ref.repository.casefold(),
        }:
            continue
        timed.append((_older_key(finished, item.last_activity, work_id, done=closed), item))
    if q.strip():
        rows = _index_rows(snapshot, tuple(item for _, item in timed), records=records)
        matched = {row.work_id for row in rows if _matches(row, q, snapshot.board)}
        timed = [entry for entry in timed if entry[1].ref.work_id in matched]
    timed.sort(key=lambda entry: entry[0], reverse=True)
    cursor = _parse_older_cursor(before) if before else None
    if cursor is not None:
        timed = [entry for entry in timed if entry[0] < cursor]
    page = timed[:limit]
    if not page:
        return OlderPage((), "")

    rows = await asyncio.to_thread(_page_rows, app, snapshot, queue, [item for _, item in page])
    open_ids = frozenset(
        row.card.work_id
        for row, (_, item) in zip(rows, page, strict=True)
        if str((records.get(item.ref.work_id) or {}).get("state", "")).lower() == "open"
    )
    next_href = ""
    if len(timed) > limit:
        params = {"before": _older_cursor(page[-1][0]), "project": project.strip(), "q": q.strip()}
        next_href = "/works/finished?" + urlencode({k: v for k, v in params.items() if v})
    return OlderPage(rows, next_href, open_ids)


@router.get("/works/finished", response_class=HTMLResponse)
async def works_finished(
    request: Request, before: str = "", project: str = "", q: str = "", search: str = ""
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
    response = get_templates(request).TemplateResponse(
        request,
        "partials/work_front.html",
        {
            "part": "older",
            "work_overview": overview or WorkOverview(),
            "older": older.rows,
            "older_open": older.open_ids,
            "older_next": older.next_href,
            "older_cleared": cleared,
            "older_first": not before,
            "older_query": q.strip(),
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
    written in one batch share its time and go by repository and issue number. A hidden Work
    is listed too: Hide takes a Work out of Needs you alone (#2238). ``before`` is the last
    page's cursor, a time and an id, so a Work created between presses neither skips nor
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


def _search_works(app, cards: tuple, shown: dict, q: str, limit: int) -> tuple[list, int, int]:
    """The Work search's stored reads and ranking, in a worker thread (#4839 review).

    Only plain stored data is read here, never live in-memory chat state: ``cards`` and
    ``shown`` are the built overview's cards and population rows, taken on the loop. The
    pool is those cards, every Work the inventory remembers and every open issue a Poller
    deck would list as an unstarted Work, which may have no chat or inventory row yet.
    A Work's cached issue record and the deck's own names give its title and state, so a
    GitHub rename or close the overview has not caught up with still shows. Returns the
    answer rows, how many Works had a body held and how many were searched.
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
            backlog, now=datetime.now(UTC), mine=getattr(app.state, "deck_claims", None)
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
    found = rank_works(texts, q, recency=recency)[: max(1, min(limit, MAX_LIMIT))]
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
async def activity(request: Request, since: str, repo: str | None = None) -> JSONResponse:
    """What happened after ``since`` (#4829): merged pull requests, closed issues, new Works
    and Works that started needing the owner, each with its title. Read from the webhook
    streams and the Work status log only, never GitHub; ``repo`` keeps one repository."""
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
        asyncio.to_thread(activity_report.read_github, webhooks.path, start, repo or ""),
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


def _merge_queue_service(request: Request, owner: str, repo: str):
    release = getattr(request.app.state, "work_release", None)
    repository = f"{owner}/{repo}".lower()
    switched = getattr(getattr(release, "ports", None), "switched", None)
    if release is None or switched is None or not switched(repository):
        raise HTTPException(status_code=404, detail=f"the deck releases nothing in {repository}")
    return release, repository


@router.get("/api/merge-queue/{owner}/{repo}")
async def merge_queue(request: Request, owner: str, repo: str) -> JSONResponse:
    """A repository's merge queue (#3022), first in line first: each pull request, its Work,
    when it joined and how many times the deck brought it up to its base while first."""
    release, repository = _merge_queue_service(request, owner, repo)
    return JSONResponse(
        {"repository": repository, "queue": release.queue(repository)},
        headers={"Cache-Control": "no-cache"},
    )


@router.put("/api/merge-queue/{owner}/{repo}")
async def reorder_merge_queue(request: Request, owner: str, repo: str) -> JSONResponse:
    """Put a repository's merge queue in a person's order (#3022): ``{"order": ["#103",
    ...]}`` names pull requests first-first; the rest keep their order after them. A pull
    request moved to the front is brought up to its base at once."""
    release, repository = _merge_queue_service(request, owner, repo)
    try:
        body = await request.json()
    except ValueError:
        body = None
    order = body.get("order") if isinstance(body, dict) else None
    if not isinstance(order, list) or not all(isinstance(name, str) for name in order):
        raise HTTPException(status_code=400, detail='send {"order": ["#n", ...]}')
    try:
        queue = await release.reorder_and_wake(repository, order)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"repository": repository, "queue": queue})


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

    The New work receipt links here because the chat does not exist when it is drawn. The
    chat is found by its session token: the one its start recorded under the Work's start
    id (an early start's), else the start id itself. A start under way is waited for a
    little, reading only this process's own state; one refused, or none, is the Work page.
    """
    ref, _canonical = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    state = get_state(request)
    db = get_control_db(request)
    start_id = start_action_id(ref.work_id)

    def chat_path() -> str:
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
        binding = ref.work_id in _EARLY_BINDING
        if (press is None and not binding) or loop.time() >= deadline:
            break
        if press is not None and press.state == "failed":
            break
        await asyncio.sleep(WORK_CHAT_POLL_S)
    response = RedirectResponse(found or work_href(ref.work_id), status_code=303)
    response.headers["Cache-Control"] = "no-store"
    return response


# How much of the agent's last message an opened row shows (#5341); the chat has the rest.
INBOX_LAST_TEXT_CHARS = 280


def _spec_wait_url(card: Any) -> str:
    derived = getattr(card, "derived", None)
    if getattr(derived, "kind", "") != "spec_wait":
        return ""
    return str(getattr(derived, "summary_url", "") or "")


@router.get("/works/{work_id:path}/questions", response_class=HTMLResponse)
async def work_questions(request: Request, work_id: str) -> HTMLResponse:
    """The Work page's open question boxes (#5400), as its front-page row draws them."""
    from .. import step_questions

    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    detail = await load_work_detail(request.app, ref, workspace=False, wait_for_issue=False)
    state = get_state(request)
    db = getattr(request.app.state, "db", None)
    boxes = []
    for key, _title, _question, interaction in _open_asks(
        request, ref, detail.card if detail is not None else None
    ):
        if interaction is not None:
            chat_id = state.chat_identity_key(key)
            advice = step_questions.advice_for(db, chat_id, interaction) if db else {}
            boxes.append({"session_key": key, "interaction": interaction, "advice": advice})
    response = get_templates(request).TemplateResponse(
        request, "partials/work_questions.html", {"boxes": boxes}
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
    detail = await load_work_detail(request.app, ref, workspace=False, wait_for_issue=False)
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
        advice = step_questions.advice_for(db, chat_id, interaction) if db is not None else {}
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
    control = getattr(request.app.state, "control_db", None)
    hide = control.hidden_works().get(ref.work_id) if control is not None else None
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
            # A spec waiting for approval (#5383): its comment one tap away, and a reply box
            # for "change this", sent as a plain message to the Work's chat.
            "spec_url": _spec_wait_url(detail.card),
            "later": {
                "asked": json.dumps(sorted(asked_now(detail.card))),
                "seen": hide.hidden_at if hide is not None else "",
            },
        },
    )
    response.headers["Cache-Control"] = "no-cache"
    return response


@router.get("/works/{work_id:path}", response_class=HTMLResponse)
async def work_page(request: Request, work_id: str) -> HTMLResponse:
    ref, canonical = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    if not canonical:
        return RedirectResponse(work_href(ref.work_id), status_code=307)
    times = StepTimes(getattr(request.state, "received_at", None))
    # Read before the build, so a change landing during it moves the key past it (#3228).
    before = work_page_key(request.app, ref, ())
    revisions = _revision_reader(request.app.state.app_state)
    # Another deck's Work, read only, with Take over (#3834): also one this deck ran before
    # the issue went to the other deck, whose stopped chats stay in the chat list.
    other = other_deck_work(request.app, ref)
    if other is not None:
        response = get_templates(request).TemplateResponse(
            request, "work_other_deck.html", {"other_deck": other}
        )
        response.headers["Cache-Control"] = "no-cache"
        return response
    detail = await load_work_detail(request.app, ref, times=times, wait_for_issue=False)
    if detail is None:
        raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
    note_work_opened(request.app, ref.work_id)
    note_work_visited(request.app, ref.work_id)
    templates = get_templates(request)
    sections = render_work_sections(templates, detail)
    # The page's build is the stream's first one (#3228): stored for every tab, so a stream
    # connecting while nothing moved builds nothing, and told each section's digest, so it
    # sends only the sections that changed.
    line = detail.line
    work_page_builds(request.app).store(
        ref,
        before,
        revisions,
        detail,
        {name: (SECTION_INPUTS[name](detail, line), html) for name, html in sections},
    )
    stream_url = (
        "/events/works/"
        + quote(ref.work_id, safe=":")
        + "?"
        + urlencode({"sig": _section_signature(sections)})
    )
    response = templates.TemplateResponse(
        request,
        "work.html",
        {
            "detail": detail,
            "sections": sections,
            "stream_url": stream_url,
            "message_url": work_href(ref.work_id) + "/message",
            # "Also post to issue" (#2416): the Work page always posts to the Work's own issue.
            "issue_post_target": ref,
            "rename_url": work_href(ref.work_id) + "/title",
            "new_chat": _new_chat_form(request, ref, detail),
            "side_chat": _side_chat_button(request, ref, detail),
            # Shown once the Work has a chat to hand over, or a keeper already (#4865).
            "keeper": _keeper_panel(request, ref) if detail.chats else None,
            "title_max": MAX_TITLE,
            # Only a Work with a checkout on this host offers its diff (#2379).
            "diff_url": _diff_url(ref) if work_checkouts(detail.workspace) else "",
            # Opened just now: the top bar's list leaves it out before the rebuild has (#3289).
            "seen_now": (ref.work_id,),
        },
    )
    times.lap("render")
    response.headers["Cache-Control"] = "no-cache"
    response.headers["Server-Timing"] = times.server_timing()
    if times.total_ms > SLOW_WORK_PAGE_MS:
        logger.warning(
            "slow work page %s total=%.0fms %s", ref.work_id, times.total_ms, times.summary()
        )
    return response


# A Work page's live sections (#3228): every section but the message bar, whose text box
# is outside it anyway. At most one build of the Work per this many seconds per page.
WORK_PAGE_MIN_INTERVAL_S = 3.0
LIVE_SECTIONS = frozenset(name for name in WORK_SECTIONS if name != "message")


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


def _own_records(app, ref: WorkRef, card: Any = None) -> tuple:
    """What only this Work's page shows from the control database: its resolution, live check,
    last action press, hide and screenshots. Each a one-row read, so a key read stays cheap."""
    control = getattr(app.state, "control_db", None)
    if control is None:
        return ()
    presses = control.load_work_actions(ref.work_id, limit=1)
    return (
        control.work_resolution(ref.work_id),
        control.work_live_check(ref.work_id),
        presses[0] if presses else None,
        control.hidden_works().get(ref.work_id),
        # Where a person moved a wayfinder map's boxes (#3627), so every open page redraws,
        # and a map's GitHub reads a webhook dropped, so its arrows and fog follow.
        tuple(sorted(control.wayfinder_layout(ref.work_id).items())),
        wayfinder_map.generation(),
        # The strip itself (#4992), so it follows an edit, a delete or a late rendering of
        # whichever comment it comes from (#4993 helpers).
        work_screenshots(app, ref),
        # The review section (#5049): any new row of its pull requests' history, live or
        # kept after a merge, and the issue's design verdicts, which may move no card.
        app.state.app_state.review_event_marks(work_pulls(card)) if card is not None else (),
        design_verdicts(app, ref),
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


async def _work_stream(request: Request, ref: WorkRef, sent: dict[str, str]) -> AsyncIterator[str]:
    """A Work page's sections, each sent only when it changed (#3228).

    Wakes on the topics a card reads (``WorkOverviewService.TOPICS``) and ``works``, at most
    every ``WORK_PAGE_MIN_INTERVAL_S``, and reads ``work_page_key``. Only when that moved does
    it ask ``WorkPageBuilds`` for the Work, which builds it once for every tab. A connect asks
    at once: the page load stored its own build, so a page nothing moved under costs no build,
    and a change that landed in between is sent. No timer: a quiet Work sends only the ping.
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
async def work_events(request: Request, work_id: str, sig: str = "") -> StreamingResponse:
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    return StreamingResponse(
        _work_stream(request, ref, _parse_section_signature(sig)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _new_chat_form(request: Request, ref: WorkRef, detail) -> dict | None:
    """What the New chat control shows (#2388), or None when no account can start a chat.

    Read once with the page, never on the stream: the control holds a selection and text.
    """
    from ..work_side_chat import prefilled_account, work_checkout

    accounts = new_chat_accounts(request)
    if not accounts:
        return None
    keys = [account.key for account in accounts]
    return {
        "url": work_href(ref.work_id) + "/new-chat",
        "folder": work_checkout(detail.workspace, ref),
        "repository": ref.repository,
        "accounts": accounts,
        "account_key": prefilled_account(detail.chats, get_state(request).sessions, keys),
    }


def _diff_url(ref: WorkRef) -> str:
    return "/partials" + work_href(ref.work_id) + "/diff"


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
    detail = await load_work_detail(request.app, ref)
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
    from ..work_start import pull_request_clones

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
            "text": text, "target": target, "state": state, "issue_post": issue_post,
            "finished": list(finished),
        },
    )
    response.status_code = status_code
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

    Either a question Deckhand or the chat's open-question row raised
    (``WorkAttention.question_key``), or the Work's own status: its chat's last reply ended on
    a question to the person (``ASKED_IN_CHAT``, #3887), known by that chat and the moment its
    turn ended, so a new turn is a new question. Only when the message target is that chat:
    a reply sent elsewhere would not answer it.
    """
    from ..work_derived import ASKED_IN_CHAT, asked_question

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
    derived = detail.card.derived
    owner = detail.card.chat_key
    if (
        derived is None
        or derived.kind != ASKED_IN_CHAT
        or derived.at is None
        or not owner
        or not _same_chat(detail, owner, target.session_key)
    ):
        return None
    asked = asked_question(derived.summary)
    if not asked:
        return None
    return _RowQuestion(target.session_key, asked_in_chat_key(owner, derived.at), asked)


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
    detail = await load_work_detail(request.app, ref, workspace=False)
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
    # A follow-up once the round was checked live starts the Work's next round (#4585).
    await asyncio.to_thread(start_follow_up_round, request.app, detail.card)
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


async def _deck_released_verdict(
    request: Request, repository: str, number: int, command: str, action_id: str = ""
) -> str | None:
    """The deck reviewer's ``/reviewed`` on a Work the deck releases itself (#2895).

    ``None`` when this is not that: another command, or a Work the deck does not release, so
    the caller answers as before. The verdict is checked and recorded at once, so the answer
    is its delivery, as the Poller's request file is.
    """
    from ..poller_engine.intake import CommandKind, parse_verdicts

    release = getattr(request.app.state, "work_release", None)
    work_id = WorkRef(repository.lower(), number).work_id
    parsed = parse_verdicts(command)
    if release is None or not parsed or parsed[0].kind != CommandKind.REVIEWED:
        return None
    placed = _owning_work(request, repository, number)
    if placed and placed != work_id and release.handles(placed):
        # A pull request reviewed before its chat registered it, under its own name (#5038):
        # its verdict is its Work's now, about this pull request when it names none.
        work_id = placed
        pull = f"{repository.lower()}#{number}"
        parsed = [
            verdict if verdict.targets else dataclasses.replace(verdict, targets=(pull,))
            for verdict in parsed
        ]
    if not release.handles(work_id):
        return None
    # Its GitHub reads, and the merge it may make, took 7 to 30 s on 2026-10-12/13, and a caller
    # that hangs up cancels this handler: clean verdicts were lost mid-read that way, and their
    # reviewers labelled the chats blocked (#2963). Protected, the pass is recorded even when
    # the caller has gone; a resend records the same pass again, which changes nothing.
    from .. import shutdown

    async def record() -> list[str]:
        # One verdict line per pull request may come in one request (#3161), all protected.
        answers = []
        for verdict in parsed:
            answers.append(
                await release.on_verdict(
                    work_id,
                    verdict.verdict,
                    verdict.head,
                    verdict.digest,
                    verdict.targets,
                    source=f"request:{action_id}" if action_id else "",
                    stamp=review_history.round_stamp(command),
                    command=command,
                )
            )
        return answers

    answers = await shutdown.protect(f"deck-verdict:{work_id}", record())
    logger.info("deck-request: verdict for %s#%s: %s", repository, number, "; ".join(answers))
    return (
        f"The reviewer's verdict for {repository}#{number}: {'; '.join(answers)}. This answer"
        " is the delivery: it is not posted as a GitHub comment."
    )


def _owning_work(request: Request, repository: str, number: int) -> str:
    """The id of the Work a chat registered pull request ``repository#number`` for, or ""
    when it names no pull request a Work holds (#5038)."""
    from ..work_router import owner_of_pull

    state = getattr(request.app.state, "app_state", None)
    placed = owner_of_pull(state, repository, number) if state is not None else None
    ref = IssueRef.parse(placed[1]) if placed is not None else None
    return WorkRef(ref.repository.lower(), ref.number).work_id if ref is not None else ""


async def _deck_run_request(
    request: Request, repository: str, number: int, command: str, action_id: str, sender: str = ""
) -> JSONResponse | None:
    """The deck reviewer's findings or plain comment on a Work the deck runs itself (#3004).

    ``None`` when the deck does not run this Work, so the caller answers 404. Findings (``/claude
    ...``) are posted on the card, quoted, and handed to the Work's chat once; a plain comment is
    posted on the card. Any other command is refused, never answered with "no Poller tracks", which
    would send the reviewer to post it on GitHub where the deck's own account is not heard.
    ``sender`` is the sending chat's session token: a design verdict counts only from the
    reviewer the deck started on that design (#4332).
    """
    from ..poller_engine.intake import CommandKind, parse_control

    release = getattr(request.app.state, "work_release", None)
    ref = WorkRef(repository, number)
    work_id = WorkRef(repository.lower(), number).work_id
    if release is None or not release.handles(work_id):
        return None
    issue = f"{repository}#{number}"
    # A design review's verdict (#4332) is findings about the issue, not a commit.
    design = _design_verdict(command, issue)
    parsed = parse_control(command, bot_marker="")
    findings = design is not None or (parsed is not None and parsed.kind == CommandKind.CLAUDE)
    if command.startswith("/") and not findings:
        raise HTTPException(
            status_code=400,
            detail=(
                f"the deck runs {issue} itself and takes only the reviewer's /reviewed verdict,"
                " its /claude findings, or a plain comment"
            ),
        )
    stale = (
        await release.stale_findings(work_id, parsed.instruction, repository, action_id)
        if findings and design is None
        else ""
    )
    if stale:
        # About a commit the branch has left (#3192): the newer head has its own review, so
        # these neither reach the agent nor the card.
        logger.info("deck-request: findings for %s dropped: %s", issue, stale)
        detail = (
            f"These findings were not posted or handed on: {stale}. The newer commit has a"
            " review of its own; stop this one."
        )
        return JSONResponse({"outcome": "done", "detail": detail}, status_code=202)
    if design is not None:
        dropped, kept, closed = await _design_accept(
            request, issue, design, sender, action_id, command
        )
        if dropped is not None:
            return dropped
        if kept and kept != design.verdict:
            # The issue shows the verdict the deck records (#4463), which the code reviewer
            # reads: `notes` for a last-round gap, `gap` for notes before the last round.
            from ..design_review import Verdict, restated

            command = restated(command, kept)
            design = Verdict(design.issue, kept, design.comment)
    options = {}
    if design is not None and getattr(
        getattr(getattr(request.app.state, "config", None), "review", None), "pool_account", ""
    ):
        from ..review_pool import Pool

        # design_accept authorized either the pre-drain ledger or a managed
        # attempt. Even a settled managed token must use its bound receipt.
        pool = Pool(
            get_control_db(request).path,
            request.app.state.config.review.pool_account,
            initialize=False,
        )
        if pool.rows("SELECT 1 FROM review_attempt WHERE token=?", (sender,)):
            options["sender"] = sender
    outcome, receipt = await _post_reviewer_comment(request, ref, command, action_id, **options)
    if design is not None:
        if outcome != "done":
            # The owner must see a verdict before it counts: none is recorded or told unposted.
            if outcome == "failed":
                raise HTTPException(status_code=400, detail=receipt)
            detail = (
                f"The design verdict was not posted on {issue}; send the same request again."
                f" {receipt}"
            )
            return JSONResponse({"outcome": "retry", "detail": detail}, status_code=503)
        router = request.app.state.work_router
        try:
            # The verdict and its text, for the Work page's review section (#5049), in one write.
            recorded = await router.design_record(
                issue, design.comment, design.verdict, sender, text=command
            )
        except RuntimeError as exc:
            if "unexpected keyword argument 'text'" not in str(exc):
                raise
            # A services process older than this web, until it restarts: the verdict alone.
            recorded = await router.design_record(issue, design.comment, design.verdict, sender)
        if not recorded.get("recorded"):
            # Posted, but the deck would not count it: the agent hears nothing it cannot use.
            detail = f"The design verdict was posted but not recorded: {recorded.get('refused')}"
            raise HTTPException(status_code=int(recorded.get("status") or 409), detail=detail)
    if not findings:
        if outcome == "failed":
            raise HTTPException(status_code=400, detail=receipt)
        status = 202 if outcome == "done" else 503
        return JSONResponse({"outcome": outcome, "detail": receipt}, status_code=status)
    posted = re.search(r"https://\S+", receipt) if outcome == "done" else None
    url = posted.group(0) if posted else f"https://github.com/{repository}/issues/{number}"
    # What the deck recorded decides, not the reviewer's word (#4463): a gap in the last
    # round is notes, and notes before it a gap.
    kept = str(recorded.get("verdict") or design.verdict) if design is not None else ""
    told = (
        await release.on_design_review(
            work_id,
            action_id,
            command,
            url,
            gap=kept == "gap",
            notes=kept == "notes",
            # Only when so: a services process from before #4675 takes no such argument.
            **({"closed": True} if closed else {}),
        )
        if design is not None
        else await release.on_findings(work_id, action_id, parsed.instruction, url)
    )
    logger.info("deck-request: findings for %s: told=%s, %s", issue, told, receipt)
    if told:
        detail = (
            f"The reviewer's findings went to the agent of {issue}. {receipt}. This answer is"
            " the delivery: do not wait for the findings to show on GitHub"
        )
        return JSONResponse({"outcome": "done", "detail": detail}, status_code=202)
    if release.ports.chat(work_id):
        # A chat owns it and the store would not keep the message (#3183 review): nothing
        # recorded it as told, so sending the same request again tries again.
        detail = (
            f"The findings could not be handed to the agent of {issue}: the deck could not"
            f" store the message. Send the same request again. {receipt}"
        )
        return JSONResponse({"outcome": "retry", "detail": detail}, status_code=503)
    if outcome == "failed":
        raise HTTPException(
            status_code=400, detail=f"no chat owns {issue}, and the findings: {receipt}"
        )
    detail = f"No chat owns {issue}, so the findings are only on the card. {receipt}"
    return JSONResponse(
        {"outcome": outcome, "detail": detail}, status_code=202 if outcome == "done" else 503
    )


async def _design_accept(
    request: Request, issue: str, design, sender: str, action: str, text: str
) -> tuple[JSONResponse | None, str, bool]:
    """The answer to a design verdict the deck does not take (#4332), or ``None`` when it takes
    it: refused when its sender is not the reviewer the deck started on that design, dropped
    when it is about a design the agent has since replaced. With it, the verdict the deck will
    record (#4463), "" when the merge service did not say, and whether the issue is closed
    (#4675)."""
    router_service = getattr(request.app.state, "work_router", None)
    if router_service is None or not router_service.enabled:
        raise HTTPException(status_code=409, detail="this deck does not route Work events")
    answer = await router_service.design_accept(
        issue, design.comment, design.verdict, sender, action=action, text=text
    )
    if answer.get("status") in (403, 409):
        raise HTTPException(status_code=answer["status"], detail=answer["refused"])
    if "refused" in answer:
        detail = f"{answer['refused']}; send the same request again"
        return JSONResponse({"outcome": "retry", "detail": detail}, status_code=503), "", False
    if not answer.get("stale"):
        return None, str(answer.get("verdict") or ""), bool(answer.get("closed"))
    logger.info("deck-request: design verdict for %s dropped: %s", issue, answer["stale"])
    detail = (
        f"This design verdict was not posted or handed on: {answer['stale']}. The newer design"
        " has a review of its own; stop this one."
    )
    return JSONResponse({"outcome": "done", "detail": detail}, status_code=202), "", False


def _design_verdict(command: str, issue: str):
    """The design review's verdict ``command`` opens with (#4332), or ``None``. One about
    another issue is refused: it would post on the wrong card."""
    from ..design_review import verdict_of

    verdict = verdict_of(command)
    if verdict is not None and not verdict.command:
        return None  # the bare line is ChatGPT's own comment (#4722), not a deck request
    if verdict is not None and verdict.issue != issue.lower():
        raise HTTPException(
            status_code=400,
            detail=f"this design verdict names {verdict.issue}, not {issue}: send it there",
        )
    if verdict is not None and not verdict.comment:
        raise HTTPException(
            status_code=400,
            detail="a design verdict names the design comment it reviewed: `…: pass <number>`",
        )
    return verdict


@router.post("/api/deck-request", dependencies=[Depends(require_access)])
async def deck_request_api(request: Request) -> JSONResponse:
    """The fallback reviewer's verdict, findings or plain comment, for ``agentdeck deck-request``
    (#2736).

    A ``/reviewed`` verdict is checked and recorded by the deck's release at once. On a Work the
    deck runs, ``/claude`` findings are posted on the card and handed to the Work's agent, and a
    plain comment is posted on the card (#3004, ``_deck_run_request``). ``id`` is the caller's
    idempotency key. Anything else is a 404, so the reviewer posts it on GitHub; the Poller's
    request files that once took it were retired with its cards (#3025).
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
    # Before the release, which takes any switched repository: this one is no Work's (#4152).
    router = getattr(request.app.state, "work_router", None)
    sender = str(body.get("session_token") or "")
    checked = (
        await router.check_request(repository, number, command, action_id, sender)
        if router
        else None
    )
    if checked is not None:
        return JSONResponse(checked)
    released = await _deck_released_verdict(request, repository, number, command, action_id)
    if released is not None:
        return JSONResponse({"outcome": "done", "detail": released})
    taken = await _deck_run_request(request, repository, number, command, action_id, sender)
    if taken is not None:
        return taken
    raise HTTPException(
        status_code=404,
        detail=f"the deck does not take this for {repository}#{number}: post it on GitHub",
    )


async def _post_reviewer_comment(
    request: Request, target: WorkRef, text: str, action_id: str, *, sender: str = ""
) -> tuple[str, str]:
    """Post a reviewer's plain comment on its card once; ``(outcome, receipt)`` (#2814).

    The ledger is read first, so a resent request reports what the first one did and never
    posts again; a post that may have landed stays unsettled and is never repeated.
    """
    from .. import issue_post, shutdown
    from ..db import REVIEWER_COMMENT_ACTION

    issue = f"{target.repository}#{target.number}"
    db = get_control_db(request)

    def recorded(pressed) -> tuple[str, str]:
        if pressed is None or pressed.action != REVIEWER_COMMENT_ACTION:
            return "failed", "the request's id already stands for something else"
        if pressed.outcome == issue_post.DONE:
            return "done", f"The reviewer's comment is on {issue}: {pressed.result}"
        if pressed.outcome == issue_post.FAILED:
            return "failed", f"The reviewer's comment was not posted on {issue}: {pressed.result}"
        return "uncertain", f"The reviewer's comment may be on {issue}; it was not posted again"

    if shutdown.is_shutting_down():
        return "uncertain", "the deck is restarting; nothing was posted, so send it again"
    if sender:
        from ..review_pool import Pool, ReviewBusy

        pool = Pool(db.path, request.app.state.config.review.pool_account, initialize=False)
        try:
            reserved = pool.reserve_reply(sender, action_id, text, target.work_id)
        except ReviewBusy as exc:
            return "failed", str(exc)
    else:
        pressed = db.work_action(action_id)
        if pressed is not None:
            return recorded(pressed)
        reserved = db.reserve_work_action(action_id, target.work_id, REVIEWER_COMMENT_ACTION)
    if reserved is None:
        return "failed", "the deck could not record the comment, so it was not posted"
    if reserved is False:
        return recorded(db.work_action(action_id))
    outcome = await shutdown.protect(
        f"reviewer-comment:{action_id}",
        issue_post.post(
            db,
            action_id=action_id,
            target=target,
            comment=issue_post.reviewer_body(text, action_id=action_id),
        ),
    )
    if outcome.code == issue_post.DONE:
        return "done", f"Posted the reviewer's comment on {issue}: {outcome.url}"
    if outcome.code == issue_post.FAILED:
        return "failed", f"The reviewer's comment was not posted on {issue}: {outcome.detail}"
    return "uncertain", f"The reviewer's comment may be on {issue}; do not send it again"


async def _agent_review(request: Request, step: work_actions.Step, label: str) -> tuple[str, str]:
    """Open the Work's review chat and start a Claude or Codex reviewer on it at once (#2736).

    The chat is the one ChatGPT review opens, so the Poller's review bookkeeping is the same;
    only the reviewer differs. Its verdict reaches the Poller through the deck and is checked
    there by head and diff like any other. A chat someone already holds is left to them.
    """
    from .. import chat_board, chat_review
    from .routes_chat_board import (
        earlier_of,
        epic_parts_of,
        note_review_head,
        releases_of,
        strictness_of,
    )

    service = getattr(request.app.state, "review_fallback", None)
    if service is None:
        return "failed", "this deck has no agent reviewer"
    try:
        outcome = await chat_review.open_review(
            request.app.state.config.chat_board,
            step.issue,
            ledger=getattr(getattr(request.app.state.config, "review", None), "ledger_path", None),
            start=False,
            pulls=step.pulls,
            releases=releases_of(request.app),
            strictness=strictness_of(request.app),
            earlier=earlier_of(request.app),
            pressed=True,
            read_epic=epic_parts_of(request.app),
        )
    except chat_review.ReviewError as exc:
        return "failed", str(exc)
    except Exception as exc:  # noqa: BLE001 - an unknown failure may have written
        logger.exception("work action Agent review for %s failed", step.issue)
        return "uncertain", f"{label} did not finish ({exc}); it may have started"
    note_review_head(request.app, outcome, asked=True)
    if outcome.note and outcome.note != "left for the deck to start":
        # ``open_review`` says why it started nothing: the chat is claimed or waiting on a
        # person, and a reviewer started on it would skip it by its labels.
        return "done", f"Agent review: chat #{outcome.issue_number} — {outcome.note}"
    row = chat_board.ChatRow(
        number=outcome.issue_number,
        title=chat_review.TITLE.format(repository=outcome.repository, issue=outcome.issue),
        url=outcome.issue_url,
    )
    started, note = await service.start_on(row)
    if not started:
        return "failed", f"Agent review: chat #{outcome.issue_number} is open, but {note}"
    who = note or "agent"
    return "done", f"Agent review: a {who} reviewer started on chat #{outcome.issue_number}"


async def _write(
    request: Request, step: work_actions.Step, label: str, action_id: str
) -> tuple[str, str]:
    """Make the step's one write; ``(outcome, receipt)`` with outcome ``done``, ``failed``
    or ``uncertain`` (no proof either way, so the reservation stays unsettled)."""
    if step.kind in ("chatgpt_review", "agent_review") and getattr(
        request.app.state.config.review, "pool_account", ""
    ):
        from .routes_chat_board import managed_request

        try:
            result = await managed_request(request.app, step.issue, step.pulls)
            return "done", result["summary"]
        except Exception as exc:
            return "uncertain", str(exc)
    if step.kind == "chatgpt_review":
        from .. import chat_review
        from .routes_chat_board import (
            chat_board_of,
            earlier_of,
            epic_parts_of,
            note_review_head,
            releases_of,
            strictness_of,
        )

        try:
            outcome = await chat_review.open_review(
                request.app.state.config.chat_board,
                step.issue,
                ledger=getattr(
                    getattr(request.app.state.config, "review", None), "ledger_path", None
                ),
                start=True,
                pulls=step.pulls,
                board=chat_board_of(request.app),
                releases=releases_of(request.app),
                strictness=strictness_of(request.app),
                earlier=earlier_of(request.app),
                pressed=True,
                read_epic=epic_parts_of(request.app),
            )
        except chat_review.ReviewError as exc:
            # ``open_review`` finds the open chat before it writes one, so a refusal here is
            # safe to press again.
            return "failed", str(exc)
        except Exception as exc:  # noqa: BLE001 - an unknown failure may have written
            logger.exception("work action ChatGPT review for %s failed", step.issue)
            return "uncertain", f"{label} did not finish ({exc}); it may have started"
        note_review_head(request.app, outcome, asked=True)
        return "done", f"ChatGPT review: {outcome.summary}"
    if step.kind == "agent_review":
        return await _agent_review(request, step, label)
    if step.kind == "deck_merge":
        # A switched Work no Poller card holds merges in the deck (#2895): the press is the
        # person's ask, and the release's checks still decide.
        release = getattr(request.app.state, "work_release", None)
        work_id = WorkRef(step.repository.lower(), step.number).work_id
        if release is None or not release.handles(work_id):
            return "failed", "The deck does not release this Work; nothing was sent."
        from ..services_link import ServicesUnavailable
        from ..work_release import PressRefused

        try:
            answer = await release.request_merge(work_id, fresh=step.body == "fresh")
        except (PressRefused, ServicesUnavailable) as refused:
            # The merge service restarting sent nothing (#4016): press again in a moment.
            return "failed", str(refused)
        except Exception as exc:  # noqa: BLE001 - a merge may have reached GitHub
            logger.exception("work action Merge for %s failed", step.issue)
            return "uncertain", f"{label} did not finish ({exc}); it may have merged"
        return "done", f"{label} asked for {step.issue}: {answer}"
    if step.kind == "epic_release":
        from .. import epic_prepare, work_start

        work = WorkRef(step.repository.lower(), step.number)
        layout = work_start.epic_layout(request.app)
        return await epic_prepare.release_epic(request.app, work, layout, press=True)
    if step.kind == "deck_ship_now":
        # Ship now, fix later (#4212): the router checks each pull request's head against its
        # review, records the pass and tells the agent to fix the findings in this Work.
        router_service = getattr(request.app.state, "work_router", None)
        if router_service is None or not getattr(router_service, "enabled", True):
            return "failed", "this deck does not route Work events; nothing was sent."
        from ..services_link import ServicesUnavailable
        from ..work_router import SHIP_RUNNING, AgainRefused

        done: list[str] = []
        for index, target in enumerate(step.pulls):
            pull, _, head = target.partition("@")
            repository, _, number = pull.rpartition("#")
            try:
                shipped = await router_service.ship_now(repository, int(number), head=head)
            except (AgainRefused, ServicesUnavailable) as refused:
                if not done:
                    return "failed", str(refused)
                # The first refusal stops the rest, as the ship-now API does (#4559 review).
                rest = [entry.partition("@")[0] for entry in step.pulls[index + 1 :]]
                done.append(
                    f"{pull} not shipped: {refused}"
                    + (f". Not started: {', '.join(rest)}" if rest else "")
                )
                break
            except Exception as exc:  # noqa: BLE001 - its pass or issue may have been written
                logger.exception("work action Ship now for %s failed", pull)
                # A second press joins or finishes the same press, never ships twice (#4558).
                return "uncertain", (
                    f"{label} did not finish for {pull} ({exc}); it may still be running."
                    " Pressing Ship now again is safe"
                )
            # A fix pushed on top meanwhile: the reviewed commit ships in its own pull request.
            via = str(shipped.get("pull_request") or pull) if isinstance(shipped, dict) else pull
            if isinstance(shipped, dict) and shipped.get("state") == SHIP_RUNNING:
                # Still running past the wait (#4558): the rest wait, as it may be refused.
                rest = [entry.partition("@")[0] for entry in step.pulls[index + 1 :]]
                later = f". Not started yet: {', '.join(rest)}; press again once it ends"
                done.append(
                    f"Ship now of {pull} is under way; the Work's agent hears when it ends"
                    + (later if rest else "")
                )
                break
            done.append(
                f"{via} ships once its tests are green; this Work then fixes its findings"
                + (f" in {pull}" if via != pull else "")
            )
        return "done", "; ".join(done) or "nothing to ship"
    if step.kind == "deck_withdraw":
        # A Merge press taken back (#3320): the release's own record, under the Work's lock.
        release = getattr(request.app.state, "work_release", None)
        work_id = WorkRef(step.repository.lower(), step.number).work_id
        if release is None or not release.handles(work_id):
            return "failed", "The deck does not release this Work; nothing was sent."
        from ..services_link import ServicesUnavailable

        try:
            answer = await release.withdraw_merge(work_id)
        except ServicesUnavailable as unavailable:
            return "failed", str(unavailable)
        except Exception as exc:  # noqa: BLE001 - the press may already be gone
            logger.exception("work action Withdraw for %s failed", step.issue)
            return "uncertain", f"{label} did not finish ({exc}); it may have been withdrawn"
        return "done", f"{label} for {step.issue}: {answer}"
    if step.kind in work_actions.FINAL_ACTIONS:
        work_id = WorkRef(step.repository, step.number).work_id
        pull, generation, offer = step.body.split("|")
        body = dict(action=step.kind.removeprefix("final_"), generation=generation, offer=offer)
        result = await request.app.state.work_release.final_action(work_id, pull, body, owner=True)
        if result.get("error"):
            return "failed", result["error"]
        return "done", f"{label} · {pull}"
    gh = shutil.which("gh")
    if gh is None:
        return "failed", "gh is not available on this host"
    if step.kind == "approve_spec":
        return await _approve_spec(request, step, label, gh)
    # Only the close and the start label reach here. Neither carries anyone's authority, so each
    # goes out as the repository owner's non-human authority, like every other deck write.
    if step.kind == "add_label":
        # The same write an issue gets when its last blocker closes (#3764).
        waits = await _waits_on(request, step.repository, step.number)
        outcome, text = await start_issue(
            gh,
            step.repository,
            step.number,
            step.body,
            getattr(request.app.state, "deck_claims", None),
            label=label,
            timeout=_GH_TIMEOUT_S,
        )
        return outcome, _waiting_text(text, waits) if outcome == "done" else text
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
    if step.comment:
        argv += ["--comment", step.comment]
    done = f"Closed {step.issue}"
    outcome, text = await _run_gh(argv, step.repository, label)
    return (outcome, done) if outcome == "done" else (outcome, text)


async def _approve_spec(
    request: Request, step: work_actions.Step, label: str, gh: str
) -> tuple[str, str]:
    """Approve spec (#5383): one message row for the Work's own chat, after a live check.

    The row is the approval (``spec_approval``): one per spec and attempt, so any number of
    presses store one, and the deck writes nothing to GitHub itself. Nothing is stored unless
    GitHub, read now, shows the same spec still waiting. An error before the store settles the
    press as failed; one inside it as uncertain, since the row may have been written.
    """
    from .. import spec_approval

    try:
        ready = await _spec_approval_ready(request, step, gh)
    except Exception:  # noqa: BLE001 -- nothing stored yet: the press settles as failed
        logger.exception("approve spec of %s could not be checked", step.issue)
        return "failed", "the deck could not check this spec; try again"
    if isinstance(ready, str):
        return "failed", ready
    messages, owner_chat, message_id, text = ready
    try:
        # The live read awaited: another press may have stored this attempt meanwhile. The
        # insert is ``INSERT OR IGNORE`` under the attempt's id, so only one row is stored.
        stored = messages.schedule(spec_approval.new_row(owner_chat, message_id, text))
        if stored is None:
            if messages.exists(message_id):
                return "failed", "this spec was already approved; its agent has the approval"
            return "failed", "the deck could not store the approval"
    except Exception:  # noqa: BLE001 -- the row may be written: never stored again
        logger.exception("approve spec of %s: store unsure", step.issue)
        return "uncertain", "the deck may have stored the approval; look at the chat"
    return "done", f"Spec approved for {step.issue}: its agent was told to build it"


async def _spec_approval_ready(
    request: Request, step: work_actions.Step, gh: str
) -> str | tuple[Any, str, str, str]:
    """``(messages, owner chat, attempt id, text)`` to store, or why not, in words."""
    from .. import spec_approval
    from ..work_router import owner_of_issue

    app = request.app
    ref = WorkRef(step.repository, step.number)
    rev = step.body
    messages = getattr(app.state, "scheduled_messages", None)
    if messages is None:
        return "the deck cannot send messages right now"
    try:
        before = spec_approval.standing(spec_approval.loader(messages), ref.work_id, rev)
    except Exception:  # noqa: BLE001 -- unread is not "never approved"
        logger.warning("spec approvals of %s unread", ref.work_id, exc_info=True)
        return "the deck could not read the approvals of this spec; try again"
    if before.state == spec_approval.APPROVED:
        return "this spec was already approved; its agent has the approval"
    if before.state == spec_approval.UNSURE:
        return "an approval of this spec may already have reached its agent; look at the chat"
    owner = owner_of_issue(get_state(request), ref.repository, ref.number)
    if owner is None:
        return f"no chat on this deck runs {step.issue}"
    try:
        policy = app.state.work_release.ports.policy(ref.repository)
        spec_label = str(getattr(policy, "spec_only_label", "") or "")
    except Exception:  # noqa: BLE001 -- no label known: nothing to approve
        spec_label = ""
    if not spec_label:
        return "its project names no spec-only label"
    try:
        live = await spec_approval.live_check(gh, ref, rev, spec_label)
    except spec_approval.NotEligible as refused:
        return str(refused)
    message_id = spec_approval.attempt_id(ref.work_id, rev, before.next_attempt)
    comment_id = int(rev.partition("-")[0])
    text = spec_approval.message_text(
        ref, live.url, comment_id, live.updated_at, message_id, spec_label
    )
    return messages, owner[0], message_id, text


async def _run_gh(argv: list[str], repository: str, label: str) -> tuple[str, str]:
    """One ``gh`` write of a Work action: ``("done", "")``, or its outcome and why."""
    return await run_gh_write(argv, repository, label, timeout=_GH_TIMEOUT_S)


@router.post("/works/{work_id:path}/take-over", response_class=HTMLResponse)
async def work_take_over(request: Request, work_id: str) -> HTMLResponse:
    """Take another deck's Work to this deck: Take over, or Start here (#3834).

    Offered only on the read-only page of an issue another deck works. The issue is read
    again from the cached lists when the press arrives, so one that came to this deck
    meanwhile is refused rather than reassigned twice. The press is reserved under its
    client action id like every Work action, and an uncertain write is never made again.
    """
    from ..poller_engine.github_authority import deck_person
    from . import routes_actions

    routes_actions._require_same_origin(request)
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    form = await request.form()
    label = work_actions.LABELS[work_actions.TAKE_OVER]
    action_id = str(form.get("client_action_id") or "")
    if not _ACTION_ID_RE.fullmatch(action_id):
        return _message_receipt(
            request,
            text=f"{label} was not sent: the press carried no usable action ID.",
            state="refused",
            status_code=422,
        )
    db = get_control_db(request)
    earlier = db.work_action(action_id)
    if earlier is not None:
        if earlier.work_id != ref.work_id or earlier.action != work_actions.TAKE_OVER:
            return _message_receipt(
                request,
                text="That action ID was already used for something else; nothing was sent.",
                state="refused",
                status_code=409,
            )
        return _answer_receipt(request, _pressed_answer(earlier))
    other = other_deck_work(request.app, ref)
    person = deck_person()
    if other is None or not person:
        return _message_receipt(
            request,
            text="This Work is no longer another deck's, so there is nothing to take over.",
            state="refused",
            status_code=409,
        )
    gh = shutil.which("gh")
    if gh is None:
        return _message_receipt(
            request,
            text=f"{label} was not sent: gh is not available on this host.",
            state="refused",
            status_code=409,
        )
    # A second press with a new id, before the cached lists show the issue as this deck's,
    # would make the edit and the comment again: refused like any repeated Work action.
    recent = work_actions.recent_press(db.load_work_actions(ref.work_id), work_actions.TAKE_OVER)
    if recent is not None:
        how = "was sent" if recent.state == "sent" else "may have been sent"
        return _answer_receipt(request, _not_again(label, how, recent.age_s()))
    reserved = db.reserve_work_action(action_id, ref.work_id, work_actions.TAKE_OVER)
    if not reserved:
        pressed = db.work_action(action_id) if reserved is not None else None
        if pressed is not None:
            return _answer_receipt(request, _pressed_answer(pressed))
        return _message_receipt(
            request,
            text="The deck could not record this press, so nothing was sent.",
            state="refused",
            status_code=409,
        )
    outcome, receipt = await take_over(
        gh,
        other.ref.repository,
        other.ref.number,
        assignees=other.assignees,
        person=person,
        start_label=other.start_label,
        started=other.started,
        timeout=_GH_TIMEOUT_S,
    )
    if outcome == "uncertain":
        logger.warning("take over of %s is uncertain: %s", ref.work_id, receipt)
        return _message_receipt(
            request,
            text=f"{receipt}, so it will not be sent again.",
            state="uncertain",
            status_code=202,
        )
    db.settle_work_action(action_id, outcome, receipt)
    if outcome == "failed":
        return _message_receipt(
            request, text=f"{label} was not sent: {receipt}", state="refused", status_code=409
        )
    logger.info("work take-over of %s: %s", ref.work_id, receipt)
    return _message_receipt(request, text=receipt, state="sent")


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
    earlier = db.work_action(action_id)
    if earlier is not None:
        if earlier.work_id != ref.work_id or (earlier.action != action and spoken_by is None):
            return PressAnswer(
                "That action ID was already used for something else; nothing was sent."
            )
        return _pressed_answer(earlier)
    if detail is None:
        detail = await load_work_detail(request.app, ref, workspace=False)
    if detail is None:
        raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
    try:
        release = getattr(request.app.state, "work_release", None)
        step = work_actions.plan(
            action,
            detail.card,
            detail.attention,
            deck_release=bool(release is not None and release.handles(detail.card.work_id)),
            approval=detail.approval,
            shippable=detail.shippable,
            confirmed=confirmed,
        )
    except work_actions.Refused as refused:
        return PressAnswer(refused.text, "refused", refused.status)
    # The window check and the reservation are adjacent synchronous calls with no await
    # between them, so two presses landing together cannot both pass the check.
    # Merge when ready and Withdraw are refused above while they would repeat themselves (a
    # press stands, or none does), and the release refuses a second Merge when ready under the
    # Work's lock, so two at once record one. A person may press either again at once after a
    # change cleared a press or a Withdraw took it back (#3320). Ship now may be pressed again
    # at once too: the merge service joins a press still running (#4558).
    recent = (
        None
        if action in work_actions.REPEAT_SAFE_ACTIONS
        else work_actions.recent_press(db.load_work_actions(ref.work_id), action)
    )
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
    if action == work_actions.TRIED_OK:
        # A person tried it live (#4210): the check the Work waited for, recorded as the
        # agent's would be, so its line and Finish read verified.
        from .services_hooks import live_recorded

        db.set_work_live_check(ref.work_id, "verified", "tried live by a person", "")
        live_recorded(request.app, ref.work_id)
    if action in {work_actions.CLOSE, work_actions.TRIED_OK}:
        # Closing it here is the person's sign-off too, so it needs no Finish after (#2510).
        if _finish(db, ref.work_id):
            _release_worktrees(request, ref.work_id)
    if action in {
        *work_actions.FINAL_ACTIONS,
        work_actions.APPROVE_SPEC,
        work_actions.CLOSE,
        work_actions.START,
        work_actions.TRIED_OK,
    }:
        reread = getattr(
            getattr(request.app.state, "issues", None), "refresh_issue_records", None
        )
        if reread is not None and action in {work_actions.CLOSE, work_actions.TRIED_OK}:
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


#: How long after the owner's own message the deck chat may press for it (#4643). Longer than
#: a spoken request takes, short enough that a wake-on hours later presses nothing.
SPOKEN_MERGE_S = 15 * 60


class SpokenMerge(BaseModel):
    # The Work as ``owner/repo#n``, ``repo#n`` or its number.
    work: str
    # The deck chat's own session token. Never its key, which every chat can read.
    source: str = Field(alias="from")


@router.post("/api/works/merge")
async def spoken_merge(request: Request, body: SpokenMerge) -> JSONResponse:
    """Press the Work page's merge button for the owner, who said so to the deck chat (#4643).

    The press is the page's own (``_press``): Merge on a Ready Work, else Merge when ready,
    with the same checks and refusals, so it skips no review, test or queue. Only the deck
    chat may ask, and only for the Work the owner's latest message from a page plainly asks
    to merge, by its number (``spoken_merge.asks``), shortly after it. That is checked at the
    press's reservation, so a newer message, a Stop or the like counts until then. Each such
    message presses a Work once: a repeated call answers with what its press did.
    """
    from .. import meta_chat
    from .. import spoken_merge as spoken_merge_words
    from ..chat_jump import work_matches
    from ..work_release import MERGE_APPROVED
    from . import routes_actions

    routes_actions._require_same_origin(request)
    state, db = get_state(request), get_control_db(request)

    def refuse(text: str, status: int = 409, **more: Any) -> JSONResponse:
        return JSONResponse({"state": "refused", "detail": text, **more}, status_code=status)

    key = state.session_key_for_token(body.source.strip())
    if key is None or not meta_chat.is_deck_chat(state, get_db(request), key):
        return refuse("Only the deck chat presses Merge for the owner; nothing was sent.", 403)
    chat = state.chat_identity_key(key)
    service = getattr(request.app.state, "work_overview", None)
    # Waits a moment for a due rebuild, so a Work just started counts as a match.
    overview = await service.current(wait=2.0) if service is not None else None
    every = overview.cards if overview else ()
    cards = work_matches(every, body.work)
    if not cards:
        return refuse(f"There is no Work {body.work.strip()!r}; nothing was sent.", 404)
    if len(cards) > 1:
        return refuse(
            f"Several Works are {body.work.strip()!r}; nothing was sent. Ask which one.",
            works=[{"work": card.work_id, "title": card.title} for card in cards],
        )
    ref = WorkRef.from_work_id(cards[0].work_id)
    if ref is None:
        return refuse("This Work has no GitHub issue to act on; nothing was sent.", 422)
    others = [
        other.repository
        for card in work_matches(every, str(ref.number))
        if (other := WorkRef.from_work_id(card.work_id)) is not None
        and other.work_id != ref.work_id
    ]
    refs = [other for card in every if (other := WorkRef.from_work_id(card.work_id)) is not None]
    numbers = {other.number for other in refs}
    projects = {other.repository for other in refs}
    # Every other Work's title by number (#5113): a title word said picks this Work among
    # several the chat's reply named only when it fits none of theirs.
    titles: dict[int, list[str]] = {}
    for card in every:
        other = WorkRef.from_work_id(card.work_id)
        if other is not None and other.work_id != ref.work_id:
            titles.setdefault(other.number, []).append(card.title)
    title = cards[0].title
    # An epic the deck releases (#5261): its merge is Release, which "release" and "julkaise"
    # ask for too. Read again from the Work before the last check, so it is the press's own.
    handles = _release_handles(getattr(request.app.state, "work_release", None), ref.work_id)
    release = work_actions.release_control(cards[0], handles) is not None
    name = ref.repository.rpartition("/")[2]
    if any(other.rpartition("/")[2].casefold() == name.casefold() for other in others):
        name = ref.repository.replace("/", " ")  # a namesake: the owner's name tells them apart
    say_it = (
        f"Tell them its title in Finnish and ask in one short sentence, naming no other Work,"
        f" whether to merge {name} {ref.number} (like 'Yhdistänkö työn {ref.number}?'). Their"
        f" yes to that is their ask, as it is when they say: merge {name} {ref.number}."
    )
    if release:
        say_it += f" This epic's merge is its Release: 'release {name} {ref.number}' asks too."

    why_not = ""

    def asking() -> PersonWords | None:
        """The owner's words that stand now, when they plainly ask for this Work."""
        nonlocal why_not
        said = state.person_words.get(chat)
        if said is None:
            why_not = "the owner's words were taken back, or the deck has none in this chat"
            return None
        # Only a reply written shortly before the message tells which Work "merge it" means.
        reply_at = said.reply_at
        recent = reply_at is not None and timedelta(0) <= said.at - reply_at <= timedelta(
            seconds=SPOKEN_MERGE_S
        )
        why_not = spoken_merge_words.refusal(
            said.words,
            ref.repository,
            ref.number,
            others=others,
            reply=said.reply if recent else "",
            work_numbers=numbers,
            projects=projects,
            title=title,
            titles=titles,
            release=release,
        )
        return None if why_not else said

    def in_time(said: PersonWords) -> bool:
        return datetime.now(UTC) - said.at <= timedelta(seconds=SPOKEN_MERGE_S)

    def earlier_press() -> WorkActionPress | None:
        press = db.newest_spoken_press(chat, ref.work_id)
        return press if press is not None and press.age_s() <= SPOKEN_MERGE_S else None

    def answered(answer: PressAnswer, action: str, **more: Any) -> JSONResponse:
        return JSONResponse(
            {
                "state": answer.state,
                "work": ref.source_key,
                "title": title,
                "button": work_actions.LABELS[action],
                "detail": answer.text,
                **more,
            },
            status_code=answer.status_code,
        )

    async def not_asked(press: WorkActionPress | None) -> JSONResponse:
        """No plain request stands: this call pressed nothing, whatever ``press`` did before."""
        if press is None and taken_back:
            return refuse(
                "The owner took the request back or wrote again while it was being handled, so"
                " nothing was sent. If their newest message still asks for it, call again.",
                403,
                title=title,
            )
        if press is None:
            return refuse(
                "The owner's latest message is not a plain request to merge this Work, made in"
                f" the last {SPOKEN_MERGE_S // 60} minutes, so nothing was sent"
                f" ({why_not or 'it is too old'}). {say_it}",
                403,
                title=title,
            )
        age = press.age_s()
        when = "just now" if age < 60 else f"{round(age / 60)} min ago"
        done = {
            "sent": "was sent",
            "failed": f"was not sent: {press.result}".rstrip(": "),
        }.get(press.state, "may have been sent")
        text = (
            "This call pressed nothing: the owner's latest message is not a plain request to"
            f" merge this Work. An earlier press of {press.label} for it, made {when}, {done}."
        )
        if press.sent and press.action == work_actions.APPROVE_MERGE:
            # Read after the press: one withdrawn or cleared since must not sound under way.
            now = await load_work_detail(request.app, ref, workspace=False)
            stands = now is not None and now.approval == MERGE_APPROVED
            text += (
                " It still stands."
                if stands
                else " It does not stand now: it was withdrawn or cleared, or the Work has merged."
            )
        # The press's own time of day is for the chat to say, so it goes beside the words.
        return answered(
            PressAnswer(f"{text} To press now: {say_it}", "earlier", 200),
            press.action,
            pressed_at=press.reserved_at,
        )

    taken_back = False
    said = asking()
    if said is None:
        return await not_asked(earlier_press())
    action_id = hashlib.sha256(
        f"spoken-merge|{chat}|{said.send_id}|{ref.work_id}".encode()
    ).hexdigest()[:40]
    earlier = db.work_action(action_id)
    if earlier is not None:
        # Before the time check: a late repeat is told what its press did, not "nothing".
        return answered(_pressed_answer(earlier), earlier.action)
    if not in_time(said):
        return await not_asked(earlier_press())
    detail = await load_work_detail(request.app, ref, workspace=False)
    if detail is None:
        return refuse("Nothing on this deck names this Work; nothing was sent.", 404)
    # In testing offers Merge on its row without a Needs you entry (#5225).
    ready = (
        detail.attention is not None and work_actions.MERGE in detail.attention.actions
    ) or work_actions.testing_offered(detail.card)
    action = work_actions.MERGE if ready else work_actions.APPROVE_MERGE
    if detail.release_control is not None:
        # An epic released by one press (#5261): its merge is its Release, which opens or
        # finds every release pull request, registers them, and is their Merge where a
        # person must press it.
        action = work_actions.RELEASE
    # The last check (``still_asked``) reads "release" as a request only while the Work
    # still offers Release, so the word never presses an ordinary Merge.
    release = detail.release_control is not None
    found: WorkActionPress | None = None

    def still_asked() -> PressAnswer | None:
        # The one check that lets a spoken press through (#4643): what the owner said, or did
        # to take it back, while the overview and the Work were read counts here.
        nonlocal taken_back, found
        current = asking()
        if current is not None and current.send_id == said.send_id and in_time(current):
            other = db.spoken_send_work(chat, said.send_id)
            if other is not None and other != ref.work_id:
                # One message presses one Work (#5113 review), whatever a later call
                # reads into it.
                return PressAnswer(
                    f"This message of the owner's already pressed {other}; it presses no"
                    " other Work. Nothing was sent. If they want this one too, ask them."
                )
            return None
        taken_back, found = True, earlier_press()
        return PressAnswer("The owner took it back; nothing was sent.")

    if action != work_actions.RELEASE and not ready and detail.approval == MERGE_APPROVED:
        # Not a refusal to the owner: the press they ask for already stands.
        answer = PressAnswer(
            "Merge when ready is already pressed: the deck merges this Work once its review"
            " passes and its tests are green. Nothing new was sent.",
            "sent",
            200,
        )
    else:
        answer = await _press(
            request,
            ref,
            action,
            action_id,
            # A final offer is approved as the Work shows it at this very read (#5738).
            confirmed=work_actions.final_token(detail.card),
            detail=detail,
            spoken_by=(chat, said.send_id),
            unless=still_asked,
        )
        if taken_back:
            return await not_asked(found)
        pressed = db.work_action(action_id)
        if pressed is not None:
            # Another call for the same message may have pressed the other button meanwhile.
            action = pressed.action
    return answered(answer, action)


def _new_work_receipt(
    request: Request,
    *,
    text: str,
    state: str,
    url: str = "",
    status_code: int = 200,
    chat_url: str = "",
) -> HTMLResponse:
    response = get_templates(request).TemplateResponse(
        request,
        "partials/new_work_receipt.html",
        {"text": text, "state": state, "url": url, "chat_url": chat_url},
    )
    response.status_code = status_code
    if state == "sent":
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

    options = _new_work_targets(request)
    if not options:
        return None
    current = new_work.target_for(options, repository)
    return {
        "targets": options,
        **_new_work_start_options(request, options),
        "default": current.repository if current else new_work.default_repository(options, issues),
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
    from ..providers import PROVIDERS
    from ..work_start import AUTO_PROVIDERS, PICK_PROVIDERS, work_accounts

    accounts: dict[str, dict] = {}
    repositories: list[str] = []
    for target in targets:
        if not _deck_starts(request, target):
            continue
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


def _deck_starts(request: Request, target, labels: list[str] | None = None) -> bool:
    """Whether the Work router, not a Poller worker, starts a Work filed to ``target``."""
    from .. import new_work

    router_service = getattr(request.app.state, "work_router", None)
    if router_service is None:
        return False
    if labels is None:
        labels = new_work.labels_for(target, False)
    return bool(router_service.starts_on(target.repository, labels))


def _new_work_choice(request: Request, target, labels: list[str], form) -> tuple[Any, str]:
    """The press's own pick of account, model and effort (#4181), or why it is refused.

    ``(None, "")`` when nothing was picked: the deck chooses, as before. A pick for a
    repository whose Work a Poller worker starts is refused, since nothing there reads it.
    """
    repository = target.repository
    from ..db import StartChoice
    from ..providers import PROVIDERS
    from ..work_start import AUTO_PROVIDERS, PICK_PROVIDERS, work_accounts

    def field(name: str) -> str:
        raw = form.get(name)
        return raw.strip() if isinstance(raw, str) else ""

    account_key, model, effort = field("account_key"), field("model"), field("effort")
    provider = PROVIDERS[AUTO_PROVIDERS[0]]
    if account_key:
        picked = {
            account.key: account
            for account in work_accounts(request.app, repository, providers=PICK_PROVIDERS) or ()
        }.get(account_key)
        if picked is None:
            return None, f"the account {account_key} may not start a Work in {repository} now."
        # The model and effort are the picked account's provider's own.
        provider = PROVIDERS[picked.provider_id]
    if model and not provider.is_valid_model(model):
        return None, f"the model “{model}” is not offered."
    if effort and not provider.is_valid_effort(effort):
        return None, f"the effort “{effort}” is not offered."
    if not (account_key or model or effort):
        return None, ""
    if not _deck_starts(request, target, labels):
        return None, (
            f"a Work in {repository} is started by its Poller, which picks its own account"
            " and model."
        )
    return StartChoice(account_key, model, effort), ""


def _new_work_chat_url(request: Request, session_key: str) -> str:
    """The public link to the chat a new Work was filed from, or nothing."""
    from ..public_origin import public_url

    state = get_state(request)
    if not session_key or session_key not in state.sessions:
        return ""
    return public_url(state.chat_path_for_session(session_key))


def _new_work_chat_link(request: Request, issue_url: str, labels) -> str:
    """``/works/<id>/chat`` for a filed issue whose Work the deck starts itself, else ""."""
    match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/issues/(\d+)", issue_url or "")
    router_service = getattr(request.app.state, "work_router", None)
    if match is None or router_service is None:
        return ""
    if not router_service.starts_on(match.group(1), labels):
        return ""
    return work_href(WorkRef(match.group(1), int(match.group(2))).work_id) + "/chat"


#: Early starts finishing after their receipt was sent, held so none is collected (#3590).
_EARLY_STARTS: set[asyncio.Task] = set()
#: The Works whose early start is still being bound: their chat link waits rather than
#: sending the person to a Work page that cannot show the chat yet.
_EARLY_BINDING: set[str] = set()


async def _settle_early_start(
    app: Any,
    target: Any,
    early_task: asyncio.Task,
    outcome: Any,
    labels: list[str],
    reserved: bool,
    filed_at: float,
    assignee: str = "",
    saved: bool = True,
) -> None:
    """After GitHub answered: bind the early start to its Work, or stop it (#3590).

    ``reserved``: the route already reserved the Work's start for this press, so neither a
    webhook nor the backstop starts a second agent while this waits for the spawn.
    """
    from .. import work_start

    router_service = getattr(app.state, "work_router", None)
    number = outcome.url.rsplit("/", 1)[-1] if outcome.state == "done" else ""
    binding = WorkRef(target.repository, int(number)).work_id if number.isdigit() else ""
    try:
        early = await early_task
        if not saved:
            if early is not None:
                await work_start.stop_before_issue(app, early, "agent choice not saved", filed=True)
            return

        def start_usual() -> None:
            if router_service is not None and number.isdigit():
                router_service.note_filed(target.repository, int(number), labels, assignee=assignee)

        if early is None:
            if reserved:
                # Nothing started early: free the start it held, for the usual one.
                start_id = start_action_id(binding)
                app.state.control_db.settle_work_action(start_id, "failed", "early start declined")
            start_usual()
        elif number.isdigit():
            await work_start.bind_before_issue(
                app,
                early,
                WorkRef(target.repository, int(number)),
                url=outcome.url,
                labels=labels,
                on_refused=start_usual,
                reserved=reserved,
                filed_at=filed_at,
            )
        else:
            await work_start.stop_before_issue(
                app, early, outcome.text, maybe=outcome.state == "uncertain"
            )
    except Exception:  # noqa: BLE001 - the filing stands; the backstop starts a missed Work
        logger.exception("new work: the early start in %s could not be settled", target.repository)
    finally:
        _EARLY_BINDING.discard(binding)


async def _early_chat_link(early_task: asyncio.Task | None) -> str:
    """The stable link to an early start's chat, by its token, or "" when there is none."""
    from .routes_actions import starting_chat_path

    if early_task is None:
        return ""
    try:
        early = await asyncio.wait_for(asyncio.shield(early_task), EARLY_LINK_WAIT_S)
    except Exception:  # noqa: BLE001 - slow or failed: the issues link is still there
        return ""
    return starting_chat_path(early.token) if early is not None else ""


#: How long an uncertain filing's receipt waits for its early start to name a token.
EARLY_LINK_WAIT_S = 10.0


def _settle_later(
    app: Any,
    target: Any,
    early_task: asyncio.Task | None,
    outcome: Any,
    labels: list[str],
    guard: contextlib.AbstractContextManager,
    choice: Any = None,
    assignee: str = "",
) -> bool:
    """Hold the router no longer than the create (D19), then settle an early start off the
    request, so its receipt is not held up.

    The press's pick of account and model (#4181) is saved under the Work first, still under
    the hold, so any start of it the router makes from then on reads the same pick.

    The new Work's start is reserved for this press first, still under the hold: from then
    on the per-Work reservation, not the repository-wide hold, keeps a second agent away.
    """
    saved = True
    reserved = False
    filed_at = time.monotonic()
    number = outcome.url.rsplit("/", 1)[-1] if outcome.state == "done" else ""
    try:
        if choice is not None and number.isdigit():
            work_id = WorkRef(target.repository, int(number)).work_id
            if not app.state.control_db.record_work_start_choice(work_id, choice):
                logger.warning("new work: the pick for %s was not saved", work_id)
                saved = False
        if (early_task is not None or not saved) and number.isdigit():
            from .. import work_actions as actions
            from ..poller_engine.state import write_json_atomic
            from ..work_start import start_block_path

            work_id = WorkRef(target.repository, int(number)).work_id
            db = app.state.control_db
            action_id = start_action_id(work_id)
            reservation = db.reserve_work_action(action_id, work_id, actions.NEW_CHAT)
            if reservation is None or (not saved and not reservation):
                # The DB may be unavailable for both writes. Leave the same start
                # id beside it for the router to recover, even across a restart.
                write_json_atomic(start_block_path(db, work_id), work_id)
                saved = False
            reserved = reservation is True
            if early_task is not None:
                _EARLY_BINDING.add(work_id)
    finally:
        guard.__exit__(None, None, None)
    if early_task is None:
        return saved
    settling = asyncio.create_task(
        _settle_early_start(
            app,
            target,
            early_task,
            outcome,
            labels,
            reserved,
            filed_at,
            assignee=assignee,
            saved=saved,
        )
    )
    _EARLY_STARTS.add(settling)
    settling.add_done_callback(_EARLY_STARTS.discard)
    return saved


@router.post("/works/new/warm", status_code=204)
async def warm_new_work(request: Request) -> None:
    """A New work form is open on this repository: keep a Work spare booted for it (#3590)."""
    from .. import new_work
    from . import routes_actions

    routes_actions._require_same_origin(request)
    form = await request.form()
    target = new_work.target_for(_new_work_targets(request), form.get("repository"))
    spares = getattr(request.app.state, "start_spares", None)
    router_service = getattr(request.app.state, "work_router", None)
    if (
        target is None
        or spares is None
        or router_service is None
        or not router_service.starts_on(target.repository, [target.ownership_label])
    ):
        return
    spares.want_work(target.repository)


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
    from . import routes_actions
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
    labels = new_work.labels_for(target, spec_only)
    choice, unpicked = _new_work_choice(request, target, labels, form)
    if not unpicked and _deck_starts(request, target, labels):
        # The project's own default model (#4723) where the press picked none.
        from ..work_start import codex_policy, with_project_model

        if codex_policy(request.app, target.repository) is False:
            choice = with_project_model(request.app, target.repository, choice)
    db = get_control_db(request)
    earlier = db.work_action(action_id)
    if earlier is not None:
        if earlier.work_id != work_id or earlier.action != work_actions.NEW_WORK:
            return refuse("that action ID was already used for something else.", 409)
        return _new_work_replay(request, earlier, labels)
    if unpicked:
        return refuse(unpicked)
    reserved = db.reserve_work_action(action_id, work_id, work_actions.NEW_WORK)
    if reserved is None:
        return refuse("the deck could not record this press.", 409)
    if not reserved:
        pressed = db.work_action(action_id)
        if pressed is not None:
            return _new_work_replay(request, pressed, labels)
        return refuse("that press was already made.", 409)
    router_service = getattr(request.app.state, "work_router", None)
    # Filed to this deck's person where another deck takes unassigned issues (#3731).
    assignee = own_assignee(target.repository, getattr(request.app.state, "deck_claims", None))
    early_task: asyncio.Task | None = None
    early = bool(router_service is not None and router_service.starts_on(target.repository, labels))
    # The agent starts while GitHub creates the issue (#3590); the router waits for it.
    guard = router_service.filing(target.repository) if early else contextlib.nullcontext()
    guard.__enter__()

    def start_early(body: str) -> None:
        nonlocal early_task
        if not early:
            return
        from .. import work_start

        if work_start.codex_policy(request.app, target.repository) is not False:
            return
        early_task = asyncio.create_task(
            work_start.start_before_issue(
                request.app, target.repository, request=body, press=action_id, choice=choice
            )
        )

    try:
        outcome = await new_work.file(
            target,
            title=title,
            text=text,
            spec_only=spec_only,
            folder=action_id,
            attachments=attachments,
            chat_url=_new_work_chat_url(request, request.query_params.get("from", "")),
            on_body=start_early,
            assignee=assignee,
        )
    except BaseException:
        # Cut short (a deploy, a crash in the filing): an early agent only waits.
        cut = new_work.Outcome("uncertain", "the filing was cut short")
        _settle_later(
            request.app, target, early_task, cut, labels, guard, choice, assignee=assignee
        )
        raise
    saved = _settle_later(
        request.app, target, early_task, outcome, labels, guard, choice, assignee=assignee
    )
    issues_url = f"https://github.com/{target.repository}/issues"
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
            text=(
                f"May have been filed ({outcome.text}) — check the issues before filing again"
                + ("; its agent was told to wait" if early_task is not None else "")
            ),
            state="uncertain",
            url=issues_url,
            status_code=202,
            # The waiting agent's own chat, to give it the number or stop it (D20).
            chat_url=await _early_chat_link(early_task),
        )
    db.settle_work_action(action_id, outcome.state, outcome.url or outcome.text)
    if outcome.state == "failed":
        if early_task is None:
            return refuse(f"{outcome.text.rstrip('.')}.", 409)
        # Stopping runs in the background: say so, and link the chat to see it stop.
        return _new_work_receipt(
            request,
            text=f"Not filed: {outcome.text.rstrip('.')} — its agent is being stopped",
            state="refused",
            status_code=409,
            chat_url=await _early_chat_link(early_task),
        )
    logger.info("new work filed from %s: %s", filed_from, outcome.url)
    # Started now rather than when GitHub's delayed webhook arrives (#3371): early, or the
    # usual way once the issue exists when the early start could not be made.
    starting = early_task is not None
    if not saved:
        return _new_work_receipt(
            request,
            text=f"{outcome.text} — start blocked because the agent choice could not be saved",
            state="sent",
            url=outcome.url,
        )
    if early and not starting:
        number = outcome.url.rsplit("/", 1)[-1]
        if number.isdigit():
            router_service.note_filed(target.repository, int(number), labels, assignee=assignee)
            starting = True
    return _new_work_receipt(
        request,
        text=(
            f"{outcome.text} — its Work is starting"
            if starting
            else f"{outcome.text} — the Work card appears after the Poller's next wake"
        ),
        state="sent",
        url=outcome.url,
        chat_url=_new_work_chat_link(request, outcome.url, labels) if starting else "",
    )


def _new_work_replay(request: Request, press: WorkActionPress, labels) -> HTMLResponse:
    """The answer to a New work press whose action id was already used."""
    if press.state == "sent":
        return _new_work_receipt(
            request,
            text="Already filed",
            state="sent",
            url=press.result,
            chat_url=_new_work_chat_link(request, press.result, labels),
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
    from .deps import get_accounts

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
    account = next(
        (item for item in new_chat_accounts(request) if item.key == account_key), None
    )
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
    detail = await load_work_detail(request.app, ref)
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
    # A new chat once the round was checked live starts the Work's next round (#4585); only
    # one that started, so a refused start leaves the round as it was.
    await asyncio.to_thread(start_follow_up_round, request.app, detail.card)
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


def _side_chat_button(request: Request, ref: WorkRef, detail) -> dict | None:
    """What the Side chat control shows (#4199), or None when the Work has no chat to copy.

    Read once with the page, never on the stream, like New chat beside it.
    """
    from ..work_side_chat import working_chat
    from .deps import resolve_session

    chat = working_chat(detail.chats)
    if chat is None:
        return None
    live, _pending = _live_side_chat(request, ref)
    refusal = ""
    if not live:
        try:
            account, session, provider = resolve_session(request, chat.session_key)
        except HTTPException:
            return None
        refusal = provider.fork_refusal(account, session) or ""
    return {
        "url": work_href(ref.work_id) + "/side-chat",
        "href": get_state(request).chat_path_for_session(live) if live else "",
        "refusal": refusal,
        # Minted with the page: a second press of the same page is the same press.
        "action_id": uuid.uuid4().hex,
    }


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
    seen = []
    for value in form.getlist("work_id"):
        ref, _ = _resolve(str(value))
        if ref is not None and ref.work_id not in seen:
            seen.append(ref.work_id)
    for work_id in seen:
        note_work_opened(request.app, work_id)
    return get_templates(request).TemplateResponse(
        request, "partials/needs_you_menu.html", {"seen_now": seen}
    )


def _finish(db: Any, work_id: str) -> bool:
    """Record a person's Finish; the caller gives the worktrees back."""
    if not db.finish_work(work_id, datetime.now(UTC)):
        return False
    # A finished Work belongs in Recently finished, not on the Hidden list.
    db.unhide_work(work_id)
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
    ready = {row.finish_all_id for row in front.finishable}
    opened = {
        row.actor.work_id
        for row in front.needs_you
        if not row.starred and row.attention.category == ISSUE_CLOSED and row.finish.confirm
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


async def _put_off(request: Request, ref: WorkRef, form: Any) -> HTMLResponse:
    """Later (#5341): hide a Needs you Work until a moment the phone worked out.

    A press is bound to what its panel showed: the questions the Work asked (``asked``) and
    the hide it saw (``seen``, "" for none). It is reserved by its action id first, so a
    replayed or late duplicate gets the first outcome back and writes nothing; a changed
    question or hide refuses, so a press from an older view never hides a new question or
    undoes a newer choice. Nothing is sent to the Work, GitHub or anyone.
    """
    from .render import chat_time

    def answer(text: str, state: str = "refused", status_code: int = 409) -> HTMLResponse:
        return _message_receipt(request, text=text, state=state, status_code=status_code)

    action_id = str(form.get("client_action_id") or "").strip()
    until = _later_moment(form.get("until"))
    shown = _shown_questions(form.get("asked"))
    seen = str(form.get("seen") or "").strip()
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
        return answer("This press may already have put it off; see Hidden.", "uncertain", 202)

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
    row = next(
        (item for item in overview.front.needs_you if item.card.work_id == ref.work_id), None
    )
    if row is None:
        return refuse("Only a Work that needs you can be put off; nothing changed.")
    # A question answered meanwhile is not new; only one the row never showed refuses, the
    # same rule that brings a put-off Work back.
    if asked_now(row.card) - shown:
        return refuse("It asks something new; open it again. Nothing changed.")
    stored = db.put_off_work(ref.work_id, until.isoformat(), sorted(shown), row.card.comments, seen)
    if stored is None:
        return refuse("The deck could not record that; nothing changed.")
    if not stored:
        return refuse("Changed meanwhile; open it again. Nothing changed.")
    text = f"Put off until {chat_time(until)}."
    db.settle_work_action(action_id, "done", text)
    try:
        await service.refresh()
    except Exception:  # noqa: BLE001 -- the change is recorded; the next pass shows it
        logger.exception("work overview refresh after Later of %s failed", ref.work_id)
    return answer(text, state="sent", status_code=200)


@router.post("/works/{work_id:path}/visibility", response_class=HTMLResponse)
async def work_visibility(request: Request, work_id: str) -> HTMLResponse:
    """Hide a Work from Needs you, or bring it back (#2238).

    This deck's own display preference: nothing on GitHub, the board or the Work changes.
    Hide is offered while the Work is in Needs you and records the marks it is compared
    against (``work_hidden``); hiding again re-marks it and bringing back an unhidden Work
    does nothing, so a replay is harmless. The overview is rebuilt straight away, so the
    row leaves or rejoins Needs you on this press rather than the next pass.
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
    if action == HIDE:
        detail = await load_work_detail(request.app, ref, workspace=False)
        if detail is None:
            raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
        attention = detail.attention
        # A Work waiting for Finish is done on GitHub but still in Needs you (#2510).
        finished = detail.status.tone == DONE and not detail.card.awaiting_finish
        if not finished and (attention is None or HIDE not in attention.actions):
            return _message_receipt(
                request,
                text="Only a Work that needs you, or one that finished, can be hidden.",
                state="refused",
                status_code=409,
            )
        done = db.hide_work(ref.work_id, detail.card.comments)
        text = (
            "Archived from Recently finished."
            if finished
            else "Hidden from Needs you until its issue gets a comment or its card moves."
        )
    elif action == UNHIDE:
        done = db.unhide_work(ref.work_id)
        text = "Back in Needs you, if it still needs you."
    elif action == FINISH:
        # A person's sign-off on a Work whose issue closed (#2510): this deck's record only.
        detail = await load_work_detail(request.app, ref, workspace=False)
        if detail is None:
            raise HTTPException(status_code=404, detail="nothing on this deck names this Work")
        if not detail.card.awaiting_finish:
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

    A star only reorders: the merge queue moves a newly starred Work's queued pulls up behind
    the other starred ones at once, and every other line reads the star when it next picks.
    Unstarring moves nothing back.
    """
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    if not get_control_db(request).star_work(ref.work_id, starred):
        return None
    release = getattr(request.app.state, "work_release", None)
    if starred and release is not None:
        try:
            release.star(ref.work_id)
        except Exception:  # noqa: BLE001 -- the star is recorded; the next join honours it
            logger.warning("merge queue move for starred %s failed", ref.work_id, exc_info=True)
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


async def _waits_on(request: Any, repository: str, number: int) -> list[str]:
    """What an issue's start waits for, read live (#4216): its open blockers, or, when they
    could not be read, that read, which the deck tries again before the agent starts."""
    read = getattr(request.app.state, "open_blockers", None)
    if read is None:
        return []
    try:
        still = await read(repository, number)
    except Exception:  # noqa: BLE001 - unread: the router and backstop read it again
        logger.warning("blockers of %s#%s unread", repository, number, exc_info=True)
        still = None
    return UNREAD_BLOCKERS if still is None else list(still)


# The wait a start answers with when the issue's blockers could not be read (#4216).
UNREAD_BLOCKERS = ["a read of its blockers"]


def _waiting_text(text: str, waits: list[str]) -> str:
    """A start's answer, saying when an open blocker holds the agent back (#4216)."""
    if not waits:
        return text
    if text.startswith("Started "):
        text = "Labelled " + text[len("Started ") :]
    if waits == UNREAD_BLOCKERS:
        when = "once its blockers can be read and none is open"
    else:
        when = f"once {', '.join(waits)} {'closes' if len(waits) == 1 else 'close'}"
    return text.replace("so an agent starts on it", f"so an agent starts on it {when}")


async def _start_refusal(request: Any, ref: WorkRef, claims) -> tuple[tuple[int, str] | None, dict]:
    """Why this issue must not be started here, as ``(status, reason)``, read from GitHub,
    and the record read, ``{}`` when unread."""
    issue = f"{ref.repository}#{ref.number}"
    key = (ref.repository, ref.number)
    issues = request.app.state.issues
    try:
        # A failed read returns 0 rather than raising, and the row left in the cache may
        # be stale: an issue closed or taken since must not look open and free.
        read = await issues.refresh_issue_records([key], limit=1)
        record = issues.cached_issues([key]).get(key) if read else None
    except Exception:  # noqa: BLE001 - unread is refused below, and asking again is safe
        logger.warning("issue %s could not be read before its start", issue, exc_info=True)
        record = None
    if not record:
        return (503, f"{issue} could not be read, so nothing changed; try again"), {}
    if str(record.get("state") or "").lower() != "open" or record.get("is_pr"):
        return (409, f"{issue} is not an open issue, so nothing changed"), record
    assignee = assignee_of(record)
    if assignee and claims is not None and not claims(ref.repository, assignee):
        why = (
            f"{issue} is assigned to {assignee}, so another deck works it and nothing changed; "
            "Take over on its Work page moves it here"
        )
        return (409, why), record
    return None, record


@router.post("/api/work-worktrees/release-closed")
async def post_release_closed_worktrees(request: Request) -> JSONResponse:
    """Host-janitor's daily ask: give back closed Works' idle worktrees (#4148)."""
    return JSONResponse(await release_closed_work_worktrees(request.app))


def _ask_router_start(
    request: Any, ref: WorkRef, label: str, record: dict, claims
) -> bool:
    """Ask the Work router to start an issue just labelled (and assigned), and whether it
    took the start (#4455).

    An issue that already had both gets no ``labeled`` or ``assigned`` event from GitHub, so
    only the 15-minute backstop would start it. ``start_work`` spends a Work's start once, so
    asking as well as the webhook starts one agent. In a repository the router does not run,
    the poller starts it on the label, as before.
    """
    from .. import work_claims

    router_service = getattr(request.app.state, "work_router", None)
    if router_service is None or not router_service.switched(ref.repository):
        return True
    names = [str(name) for name in record.get("labels") or () if isinstance(name, str)]
    if label.lower() not in {name.lower() for name in names}:
        names.append(label)
    # The first assignee stands: start_issue adds this deck's person after it.
    assignee = assignee_of(record) or work_claims.own_assignee(ref.repository, claims)
    try:
        return bool(
            router_service.note_filed(ref.repository, ref.number, names, assignee=assignee)
        )
    except Exception:  # noqa: BLE001 - labelled all the same; the backstop starts it
        logger.warning("the router was not asked to start %s", ref.work_id, exc_info=True)
        return False


@router.post("/api/works/{work_id:path}/start")
async def post_work_start(request: Request, work_id: str) -> JSONResponse:
    """Start an agent on an issue for a chat that wants that done (#4141).

    The same write as the Start button and a ticket whose last blocker closed: each project
    has its own start label, and in a repository another deck also serves the issue must be
    assigned first, so a chat that labels by hand can get either wrong and nothing says so.
    An issue with an open blocker is labelled too, and its agent waits for the last blocker
    to close (#4216): the answer's ``waits_on`` names them and ``started`` is false; when its
    blockers could not be read it waits too, with ``blockers_read`` false. Starting a
    started issue changes nothing. An issue that would not start here is refused, not labelled:
    a closed one, and one whose first assignee is another deck's, since adding this deck's
    person after them would claim a start that never comes (#3731); Take over moves those.
    """
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    return JSONResponse(await start_work_issue(request, ref))


@router.post("/api/works/{work_id:path}/epic-base")
async def post_work_epic_base(request: Request, work_id: str) -> JSONResponse:
    """Settle the Work's epic branch again (#5250): for a part whose start could not read its
    epic or make its branch, and stopped, once a person tells it to go on.

    The same read and makes as a start (``epic_branch.epic_base``), idempotent and placed by
    the same owner rule, so it never starts an agent and never makes a branch a start would
    not. ``text`` is what the agent does next, including bringing a worktree that started on
    the default branch onto the epic branch; ``problem`` says why it still cannot."""
    from ..epic_branch import epic_base
    from ..work_start import epic_layout, epic_resume_text

    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    epic = await epic_base(ref.repository, ref.number, epic_layout(request.app))
    return JSONResponse({**epic.as_dict(), "text": epic_resume_text(epic, ref)})


async def start_work_issue(request: Any, ref: WorkRef) -> dict:
    """The body of ``post_work_start``; ``request`` needs only ``.app``, so a Work keeper's
    step (#4865) starts through the same writes. Raises ``HTTPException`` on a refusal."""
    read_board = getattr(getattr(request.app.state, "issues", None), "read_board", None)
    board = read_board() if read_board is not None else None
    labels = board.ownership_labels(ref.repository) if board is not None else ()
    if not labels:
        raise HTTPException(
            status_code=409,
            detail=f"no poller on this deck manages {ref.repository}, so nothing starts there",
        )
    gh = shutil.which("gh")
    if gh is None:
        raise HTTPException(status_code=503, detail="gh is not available on this host")
    claims = getattr(request.app.state, "deck_claims", None)
    refusal, record = await _start_refusal(request, ref, claims)
    if refusal is not None:
        raise HTTPException(status_code=refusal[0], detail=refusal[1])
    waits = await _waits_on(request, ref.repository, ref.number)
    outcome, text = await start_issue(
        gh, ref.repository, ref.number, labels[0], claims, timeout=_GH_TIMEOUT_S
    )
    if outcome != "done":
        # "uncertain" may have landed: repeating this call is safe, as above.
        raise HTTPException(status_code=409 if outcome == "failed" else 502, detail=text)
    started = not waits
    if started:
        started = _ask_router_start(request, ref, labels[0], record, claims)
        if not started:
            text += "; the deck's Work router did not take its start, so nothing starts yet"
    return {
        "work_id": ref.work_id,
        "started": started,
        "waits_on": [] if waits == UNREAD_BLOCKERS else waits,
        "blockers_read": waits != UNREAD_BLOCKERS,
        "label": labels[0],
        "detail": _waiting_text(text, waits),
    }


# The Work keeper (#4865, #5092): an epic's hourly wake ---------------------------------------


def _keeper_panel(request: Request, ref: WorkRef) -> dict | None:
    """What the Work page's Keeper section shows, or None when this deck has no keeper store.

    Read once with the page, never on the stream, like Side chat beside it.
    """
    db = getattr(request.app.state, "db", None)
    if db is None or not hasattr(db, "keeper"):
        return None
    try:
        keeper = db.keeper(ref.work_id)
    except Exception:  # noqa: BLE001 -- an unread keeper hides the section, not the page
        logger.warning("keeper of %s unreadable", ref.work_id, exc_info=True)
        return None
    steps, _read, _fresh = _keeper_steps(request.app, ref)
    return {
        "url": work_href(ref.work_id) + "/keeper",
        "on": keeper is not None and keeper.state == "running",
        "steps": steps,
        "open": sum(1 for step in steps if not step["closed"]),
    }


def _keeper_steps(app: Any, ref: WorkRef) -> tuple[list[dict], bool, bool]:
    """The Work's parts, its sub-issues as the cache holds them, each with its Work's own
    front-page row, as the Work page's tree reads it (D15); whether a list was read at all,
    and whether it is fresh. An unread list is not an empty one (#5092)."""
    from .. import work_keeper
    from .work_view import _front_rows

    held, fresh = work_keeper.held_sub_issues(getattr(app.state, "issues", None), ref)
    subs = held or ()
    fronts = _front_rows(app) if subs else {}
    steps = [
        work_keeper.step_view(
            sub, fronts.get(WorkRef(str(sub["repository"]).lower(), int(sub["number"])).work_id)
        )
        for sub in subs
    ]
    return steps, held is not None, fresh


@router.post("/works/{work_id:path}/keeper", response_class=HTMLResponse)
async def work_keeper_press(request: Request, work_id: str) -> HTMLResponse:
    """Turn the epic's hourly wake on or off (#5092): ``do=start`` or ``do=stop``.

    On, the deck messages the Work's own chat whenever it has been quiet for an hour. Off
    cancels a wake not yet taken for delivery.
    """
    from .. import work_keeper
    from . import routes_actions

    routes_actions._require_same_origin(request)
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    form = await request.form()
    do = str(form.get("do") or "")
    db = request.app.state.db
    unsaved = (
        "The deck could not save that, so the hourly wake is unchanged. Try again in a moment."
    )

    url = work_href(ref.work_id) + "/keeper"

    def receipt(text: str, state: str, on: bool, status_code: int = 200) -> HTMLResponse:
        # With the wake's known state and its button out of band, so the page offers the
        # press that turns it the other way, also when it answers a stale page's press.
        response = get_templates(request).TemplateResponse(
            request,
            "partials/work_keeper_receipt.html",
            {
                "text": text,
                "target": None,
                "state": state,
                "issue_post": None,
                "finished": [],
                "on": on,
                "url": url,
            },
        )
        response.status_code = status_code
        return response

    def unsaved_receipt() -> HTMLResponse:
        # A 503, and marked so refusal_swap.js still shows it in the press's slot.
        response = _message_receipt(request, text=unsaved, state="refused", status_code=503)
        response.headers[REFUSAL_SWAP_HEADER] = "1"
        return response

    if do == "stop":
        try:
            stopped = db.keeper_off(ref.work_id)
        except sqlite3.Error:
            logger.warning("keeper: stop of %s failed", ref.work_id, exc_info=True)
            return unsaved_receipt()
        text = "The hourly wake is off." if stopped else "The hourly wake was not on."
        get_state(request).bus.publish(WORKS_TOPIC)
        return receipt(text, "sent" if stopped else "refused", on=False)
    if do != "start":
        raise HTTPException(status_code=422, detail="do must be start or stop")
    chat_id = work_keeper.owner_chat(get_state(request), ref)
    if chat_id is None:
        return _message_receipt(
            request,
            text="This Work has no chat of its own to wake.",
            state="refused",
            status_code=409,
        )
    try:
        started = db.keeper_on(ref.work_id, chat_id)
    except sqlite3.Error:
        logger.warning("keeper: start of %s failed", ref.work_id, exc_info=True)
        return unsaved_receipt()
    if not started:
        return receipt("The hourly wake is already on.", "refused", on=True, status_code=409)
    service = getattr(request.app.state, "keeper_service", None)
    if service is not None:
        service.poke()
    get_state(request).bus.publish(WORKS_TOPIC)
    return receipt(
        "The hourly wake is on: this Work's chat is woken after each quiet hour.", "sent", on=True
    )


@router.post("/api/works/{work_id:path}/keeper/steps")
async def post_keeper_step(request: Request, work_id: str) -> JSONResponse:
    """Gone (#5092): an epic's chat files its parts as the epics guide says."""
    from .. import work_keeper

    raise HTTPException(status_code=410, detail=work_keeper.STOPPED_ROUTE_TEXT)


class KeeperAdviceRequest(BaseModel):
    #: The step's issue: ``#<n>`` in the epic's repository, or ``owner/repo#<n>``.
    step: str = Field(max_length=200)
    #: The question's ``question_keys`` entry from the step's ``/question``.
    question_key: str = Field(max_length=64)
    option: str = Field(max_length=500)
    why: str = Field(max_length=1000)
    #: The epic chat's own session token, never its key, which other chats can read.
    sender: str = Field(alias="from")


@router.put("/api/works/{work_id:path}/keeper/advice")
async def put_keeper_advice(
    request: Request, work_id: str, body: KeeperAdviceRequest
) -> JSONResponse:
    """The epic's pick for one of its parts' questions (#4980), shown in that question's box.

    Only from the newest leg of the chat owning the epic (#5092), for an open part's open
    question and one of its options. Saving it again replaces it, so a retry after an error
    is safe. The answer still comes only from the owner, in the part's own box.
    """
    from .. import step_questions, work_keeper
    from ..providers import pending_interaction_for
    from ..question_answer_store import Advice
    from ..state import chat_topic
    from ..work_router import owner_of_issue

    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    state = get_state(request)
    db = request.app.state.db
    epic_chat = work_keeper.owner_chat(state, ref)
    if epic_chat is None or not work_keeper.caller_owns(state, ref, body.sender.strip()):
        raise HTTPException(status_code=403, detail="only this epic's own chat may advise")
    if not work_keeper.issue_open(getattr(request.app.state, "issues", None), ref):
        raise HTTPException(status_code=409, detail="this epic's issue is not known to be open")
    repository, _, number = body.step.strip().rpartition("#")
    repository = (repository or ref.repository).lower()
    if not number.isdigit():
        raise HTTPException(status_code=422, detail="step is #<n> or owner/repo#<n>")
    step = WorkRef(repository, int(number))
    # The part's own record naming this epic as its open parent, the test the relay and the
    # answer for the owner use (#5124): the cached record, else the overview's reading of it.
    service = getattr(request.app.state, "work_overview", None)
    overview = await service.current() if service is not None else None
    parents = getattr(overview, "open_parents", None) or {}
    parent = next(
        (p for child, p in parents.items() if child.casefold() == step.work_id.casefold()), ""
    )
    # The part's own record decides once read: under another issue, or none open, or closed,
    # it is not this epic's open step whatever the held list says. Only a part whose record
    # is unread falls back to that list (#5124).
    issues = getattr(request.app.state, "issues", None)
    known = work_keeper.issue_state(issues, step)
    parent = work_keeper.open_parent(issues, step.repository, step.number) or parent
    if known == "closed" or (parent and parent.casefold() != ref.work_id.casefold()):
        raise HTTPException(status_code=409, detail="not an open step of this Work")
    if not parent and (
        known is not None
        or not any(
            str(sub.get("repository") or "").lower() == step.repository
            and int(sub.get("number") or 0) == step.number
            and str(sub.get("state") or "").lower() != "closed"
            for sub in work_keeper.held_steps(request.app, ref)
        )
    ):
        raise HTTPException(status_code=409, detail="not an open step of this Work")
    owner = owner_of_issue(state, step.repository, step.number)
    chat = state.chat_by_id(owner[0]) if owner is not None else None
    leg = state.current_session_for_chat(chat) if chat is not None else None
    leg = leg or (state.sessions.get(owner[0]) if owner is not None else None)
    accounts = get_accounts(request)
    interaction = pending_interaction_for(leg, accounts) if leg is not None else None
    question = next(
        (
            q
            for q in (interaction.questions if interaction is not None else ())
            if interaction.kind == "question"
            and step_questions.question_key(interaction, q) == body.question_key
        ),
        None,
    )
    if question is None:
        raise HTTPException(status_code=409, detail="that question is no longer open")
    if question.secret:
        raise HTTPException(status_code=422, detail="a secret is answered only in its own chat")
    if question.options and body.option not in {o.label for o in question.options}:
        raise HTTPException(status_code=422, detail="option is not one of the question's")
    chat_id = state.chat_identity_key(leg.key)
    db.put_question_advice(chat_id, body.question_key, Advice(ref.work_id, body.option, body.why))
    state.bus.publish(chat_topic(chat_id))
    state.bus.publish(chat_topic(state.chat_identity_key(epic_chat)))
    return JSONResponse(
        {"work_id": ref.work_id, "step": f"{step.repository}#{step.number}", "saved": True}
    )


@router.get("/api/works/{work_id:path}/keeper/steps")
async def get_keeper_steps(request: Request, work_id: str) -> JSONResponse:
    """The Work's hourly wake and its parts, its sub-issues as the deck last read them.

    ``parts_read`` and ``parts_fresh`` say whether a list was read and is current; when not,
    ``open`` is null for an unread one and ``note`` says to read the parts live (#5092)."""
    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    db = request.app.state.db
    try:
        keeper = db.keeper(ref.work_id)
    except Exception:  # noqa: BLE001 -- unread is never "off"
        raise HTTPException(status_code=503, detail="the keeper could not be read") from None
    steps, read, fresh = _keeper_steps(request.app, ref)
    body: dict[str, Any] = {
        "work_id": ref.work_id,
        "keeper": keeper.state if keeper is not None else None,
        # Null, never 0, when the deck holds no list: an unread list is not an empty one.
        "open": sum(1 for step in steps if not step["closed"]) if read else None,
        "steps": steps,
        "parts_read": read,
        "parts_fresh": fresh,
    }
    if not (read and fresh):
        body["note"] = (
            (
                "These parts are from an older read."
                if read
                else "The deck holds no list of this epic's parts."
            )
            + " Read them live before you plan or file: `gh api"
            f" repos/{ref.repository}/issues/{ref.number}/sub_issues --paginate`."
        )
    return JSONResponse(body)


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
        if " ".join(body.answered_reply.split()) != " ".join((said.reply or "").split()):
            raise HTTPException(
                status_code=409,
                detail="answered_reply is not your reply the owner's newest message answered"
                " (you asked again since, or it was retyped); nothing was sent. Pass that"
                " reply exactly as you wrote it, if that is the turn you pass on",
            )
        unnamed = reply_names_only(said.reply or "", ref)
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


class SpecClaimRequest(BaseModel):
    #: The approval message's id, as its text names it.
    id: str = Field(max_length=400)
    #: The receiving chat's own session key.
    sender: str = Field(alias="from")


@router.post("/api/works/{work_id:path}/approve-spec/claim")
async def claim_spec_approval(
    request: Request, work_id: str, body: SpecClaimRequest
) -> JSONResponse:
    """Whether the chat that got an Approve spec message may act on it now (#5383).

    The message may have waited behind a running turn: by then another chat may own the Work.
    Reads only; ``go`` is false with the reason when it may not."""
    from .. import spec_approval
    from .deps import resolve_chat_key

    ref, _ = _resolve(work_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="not a Work id")
    sender_key, _session = resolve_chat_key(request, body.sender.strip())
    state = get_state(request)
    chat_id = state.chat_identity_key(sender_key)
    parsed = spec_approval.parse(body.id.strip())

    def answer(go: bool, why: str = "") -> JSONResponse:
        return JSONResponse({"work_id": ref.work_id, "go": go, "why": why})

    if parsed is None or parsed[0] != ref.work_id:
        return answer(False, "that is not an approval of this Work's spec")
    try:
        row = spec_approval.loader(getattr(request.app.state, "scheduled_messages", None))(
            body.id.strip()
        )
    except Exception:  # noqa: BLE001 -- unread is not "not sent": ask again later
        return answer(False, "the deck could not read that approval; ask again in a minute")
    if row is None or row.chat_id != chat_id:
        return answer(False, "this chat was not sent that approval")
    try:
        holds = spec_approval.owner_holds(request.app, ref, chat_id)
    except Exception:  # noqa: BLE001 -- unread: do not act
        return answer(False, "the deck could not check who runs this Work; ask the owner")
    if not holds:
        return answer(False, "this chat no longer runs the Work")
    try:
        policy = request.app.state.work_release.ports.policy(ref.repository)
        label = policy.spec_only_label
        gh = shutil.which("gh")
        if not gh or not label:
            return answer(False, "could not check this project's spec")
        live = await spec_approval.live_check(gh, ref, parsed[1], label)
        expected = f"(comment {parsed[1].partition('-')[0]}, updated_at {live.updated_at})."
        if not row.text.splitlines()[0].endswith(expected):
            return answer(False, "the spec changed after approval")
        if not spec_approval.owner_holds(request.app, ref, chat_id):
            return answer(False, "this chat no longer runs the Work")
    except spec_approval.NotEligible as exc:
        return answer(False, str(exc))
    except Exception:  # noqa: BLE001 -- never start on unread evidence
        return answer(False, "could not confirm the approval; ask the owner")
    return answer(True)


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


def _asking_stops(request: Request, overview: Any, ref: WorkRef) -> list[Any]:
    """Each question of the Work an epic's chat is told of, from the relay's own list."""
    from .. import work_keeper

    if overview is None:
        return []
    stops = needs_you_stops(overview, get_state(request).chat_identity_key)
    each = work_keeper.each_question(stops)
    return [
        stop for stop in each if stop.work_id == ref.work_id and stop.asks and stop.question_key
    ]


def _asking_entry(request: Request, stop: Any) -> dict[str, str]:
    from .. import work_keeper

    leg = work_keeper.current_leg(get_state(request), stop.asker)
    return {
        "ref": work_keeper.relay_digest(stop),
        "asks": stop.asks,
        "question": stop.reason,
        "chat_id": stop.asker,
        "session_key": getattr(leg, "key", stop.asker),
    }


def _live_names(request: Request, card: Any, key: str) -> set[str] | None:
    """The names of the box a chat shows now (``_box_names``): none when it shows no box, and
    ``None`` when the deck cannot read it now, which proves nothing (#5535 review 14)."""
    try:
        account, session, provider = resolve_current_leg(request, key)
    except HTTPException:
        return None
    box = provider.pending_interaction(account, session)
    if box is None:
        readable = Capability.INTERACT in session.capabilities
        return set() if readable and not provider.runtime_unreachable(account, session) else None
    return _box_names(card, session.key, box)


def _box_names(card: Any, key: str, box: Any) -> set[str]:
    """The names a live box may be told by (``_question_name``). A question of a set is named
    by its chat's leg at the time of the pass."""
    legs = {item.session_key for item in card.attention} if card is not None else set()
    return {",".join(box_question_ids(leg, box)) for leg in (*legs, key)}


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
    """The ``asking`` entry of ``question`` (its ``ref``), which a chat asks in its text."""
    entries = [_asking_entry(request, stop) for stop in _asking_stops(request, overview, ref)]
    asked = next((entry for entry in entries if entry["ref"] == question), None)
    if asked is None:
        raise HTTPException(status_code=409, detail="that question no longer asks; nothing sent")
    if asked["asks"] == "box":
        detail = "it waits in a question box: answer it at its answer_url from /question"
        raise HTTPException(status_code=409, detail=detail)
    return asked


def _asking_chats(request: Request, overview: Any, ref: WorkRef) -> set[str]:
    """Every chat of the Work that asks the person something, its question named yet or not."""
    identity = get_state(request).chat_identity_key
    asking = set()
    for card in overview.cards:
        if card.work_id != ref.work_id:
            continue
        waiting = waiting_attention(card)
        asking.update(identity(item.session_key) for item in waiting if item.asks)
        # A question from the last owner's status can outlive a change of owner,
        # even without a waiting entry or a ref in this request.
        asking.update(
            asker for kind, _, _, asker in asked_questions(card, waiting, identity) if kind
        )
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
    identity = get_state(request).chat_identity_key
    asks = _open_asks(request, ref, card)
    questions = [{**each, "ref": ""} for each in _work_questions(request, asks)]
    asking = []
    for stop in _asking_stops(request, overview, ref):
        entry = _asking_entry(request, stop)
        names = None
        shown = []  # its chat's boxes as ``questions`` offers them: one read for both
        if stop.asks == "box":
            shown = [
                (each, _box_names(card, key, box))
                for each, (key, _, _, box) in zip(questions, asks, strict=True)
                if box is not None and identity(key) == stop.asker
            ]
            names = (
                set().union(*(found for _, found in shown))
                if shown
                else _live_names(request, card, entry["session_key"])
            )
        if names is not None and stop.question_key not in names:
            continue
        asking.append(entry)
        for each, found in shown:
            if stop.question_key in found:
                each["ref"] = entry["ref"]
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
    first sentence of its owning chat's last reply. No GitHub read is made here.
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
        },
        headers={"Cache-Control": "no-cache"},
    )


def _last_reply(request: Request, ref: WorkRef, card) -> dict[str, Any] | None:
    """The first sentence of the Work's owning chat's last reply, with when and which chat;
    the chat the Work opens into when no chat owns it, else ``None``."""
    from ..work_derived import first_sentence
    from ..work_router import owner_of_issue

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
    from ..work_router import owner_of_issue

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
    detail = await load_work_detail(request.app, ref, workspace=False)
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
