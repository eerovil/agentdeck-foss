"""The Work-first UI's loaders and its one background refresher (#2147).

``load_work_overview`` builds every dashboard Work card in one pass, sharing one read of the
Poller board, the job queue and the stores between them. ``load_work_detail`` builds one
Work's page, including the inspected workspace, which the dashboard never pays for.

``WorkOverviewService`` is the dashboard's cache boundary for Works. It rebuilds the overview
on a cadence and shortly after a session or Deckhand change, and publishes the ``works``
topic only when the overview actually changed. The dashboard stream renders Work cards from
that snapshot alone, so a Work change never renders the legacy chat list, and a chat change
that leaves every Work card as it was sends nothing at all.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import re
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Collection, Coroutine, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from markupsafe import Markup

from .. import (
    design_review,
    epic_branch,
    epic_waits,
    keep_warm,
    live_prototype,
    review_authority,
    review_findings,
    review_history,
    review_limit,
    review_refs,
    row_counts,
    voice_helper,
    watch_retry,
    wayfinder_map,
    work_bugs,
    work_counter,
    work_release,
    work_review,
    work_rounds,
    work_tree,
)
from ..board_watch import BOARD_TOPIC
from ..chat_board import NEEDS_YOU_LABELS
from ..chat_board import TOPIC as CHAT_BOARD_TOPIC
from ..chat_notes import TOPIC as CHAT_NOTES_TOPIC
from ..jobs import WorkRows, rows_for_work
from ..memory_retry import stopped_by_memory
from ..memory_retry import wake_pending as memory_wake_pending
from ..models import IssueRef
from ..poller_engine import verification
from ..providers.claude_code.auth import looks_like_auth_failure
from ..quota_retry import QUOTA_RETRY_ID_PREFIX
from ..quota_retry import message_id_for as quota_retry_message_id
from ..review_refs import review_target
from ..runtime_feed import RUNTIME_TOPIC
from ..staging_deploys import staging_copy
from ..state import READ, REVIEWS_TOPIC, chat_topic
from ..wake_on import (
    KIND_COMMIT,
    KIND_NEEDS_YOU,
    KIND_PULL_REQUEST,
    KIND_REVIEW,
    KIND_WATCH,
    NeedsYouStop,
    WakeRequest,
)
from ..work import Work, WorkEvidence, WorkRef, work_id_for
from ..work_actions import (
    APPROVE_MERGE,
    BRING_BACK,
    RELEASE,
    ActionButton,
    WorkActionPress,
    buttons,
    finish_control,
    merge_approval_control,
    release_control,
    ship_now_control,
    star_control,
    tried_buttons,
)
from ..work_attention import (
    ISSUE_CLOSED,
    MERGE,
    NEEDS_ANSWER,
    PLACE_GROUPS,
    UNSTARTED,
    OperatorAttention,
    operator_attention,
)
from ..work_facts import (
    FINISH_SLACK,
    Registration,
    WorkFacts,
    awaiting_finish,
    discovery_urls,
    page_text,
    pull_identity,
    pull_state,
    round_key,
    work_facts,
    work_finished_at,
)
from ..work_hidden import (
    HiddenWork,
    asked_now,
    box_question_ids,
    soonest_until,
    still_hidden,
)
from ..work_overview import (
    CONTINUED_GRACE,
    MAX_DASHBOARD_WORKS,
    RECENT_CHAT,
    RECENT_WORK,
    OtherChat,
    OtherDeckWork,
    UnplacedChat,
    WorkAttention,
    WorkCandidate,
    WorkCard,
    WorkChat,
    _reopened,
    attribute_insights,
    build_work_card,
    carries_label,
    chat_legs,
    continued_at,
    front_page_works,
    in_inventory,
    other_activity,
    other_deck_status,
    other_deck_works,
    unplaced_chats,
    unstarted_issues,
    work_candidates,
    work_chats,
    work_href,
    work_jobs,
    work_project,
    work_title,
)
from ..work_release import hold_line, unreviewed_at
from ..work_resolution import WorkResolution
from ..work_status_log import StatusPoint, changes
from ..work_stops import FORGET_AFTER, facts_mark, is_unseen, track_stops
from ..work_story import (
    NEEDS_YOU,
    FrontRow,
    FrontSections,
    MessageTarget,
    WorkspaceRow,
    WorkStatus,
    front_row,
    front_sections,
    idle_deadline,
    message_target,
    opening_chat,
    waiting_attention,
    waiting_story,
    work_status,
    workspace_rows,
)
from ..work_try_waits import TRY_WAIT, TryWaits
from ..work_workspace import (
    WorkPullRequest,
    WorkWorkspace,
    gather_work_workspace,
    parse_work_id,
    run_verifications,
)
from ..work_workspace_claims import WorkspaceClaim, read_claims
from . import design_waits
from .render import chat_board_service

logger = logging.getLogger(__name__)

WORKS_TOPIC = "works"
# The top bar's list of new Needs you Works (#3239): published only when that list changed.
NEEDS_YOU_TOPIC = "needs_you"

# The sources that failed during the overview pass running now (#2751): each read below that
# answers nothing rather than raise names itself here, so the status log can tell a Work that
# moved because its facts moved from one that moved because a read came back empty. Unset
# outside an overview pass, where nothing collects them.
_DEGRADED: ContextVar[list[str] | None] = ContextVar("work_overview_degraded", default=None)
# What one overview pass asked about a repository, asked once per pass (#3228): whether the
# deck runs its Works itself. The router's answer re-reads every poller manifest's stat, and
# a pass asked it once or twice per Work.
_PASS_REPOS: ContextVar[dict | None] = ContextVar("work_overview_repos", default=None)
# The open pull requests one overview pass shows, for their comment-free counts (#4812).
# Unset outside an overview pass: a Work page's read offers nothing.
_PASS_COUNTS: ContextVar[list | None] = ContextVar("work_overview_counts", default=None)


def _per_pass(key: tuple, read: Callable[[], Any]) -> Any:
    """``read()``, once per overview pass for ``key``; every call outside a pass reads."""
    memo = _PASS_REPOS.get()
    if memo is None:
        return read()
    if key not in memo:
        memo[key] = read()
    return memo[key]


def _switched(app: Any, repository: str) -> bool:
    """Whether the deck runs ``repository``'s Works itself: a poller manifest declares it."""
    switched = getattr(getattr(app.state, "work_router", None), "switched", None)
    if switched is None:
        return False
    return _per_pass(("switched", repository.lower()), lambda: bool(switched(repository)))


def _degraded(source: str) -> None:
    found = _DEGRADED.get()
    if found is not None and source not in found:
        found.append(source)


# --- shared reads ---------------------------------------------------------------------------


# A slow Runtime must not hold the dashboard's Work cards back; a missed read shows no
# verification, never "verified".
_RUNTIME_READ_TIMEOUT_S = 5.0


async def _runtime_rows(
    client: httpx.AsyncClient,
    path: str,
    key: str,
    params: dict | None = None,
    *,
    strict: bool = False,
) -> list[dict]:
    """The rows under ``key`` of the Runtime's ``path``; none when unread, or with
    ``strict`` an error, so a caller can tell an unread list from an empty one (#4326)."""
    try:
        response = await client.get(path, params=params, timeout=_RUNTIME_READ_TIMEOUT_S)
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        _degraded(f"runtime{path}")
        if strict:
            raise
        return []
    found = payload.get(key) if isinstance(payload, dict) else None
    if strict and not isinstance(found, list):
        raise ValueError(f"runtime{path} answered no {key} list")
    # During a rolling deploy an older Runtime ignores strict=true and returns 200.
    # The container sweep also raises on unread lists, but requests no release proof.
    if (
        strict
        and (params or {}).get("strict") == "true"
        and payload.get("strict_proof") is not True
    ):
        raise ValueError(f"runtime{path} did not confirm a strict proof read")
    return [row for row in found if isinstance(row, dict)] if isinstance(found, list) else []


async def runtime_work_jobs(app: Any, work_id: str) -> list[dict]:
    """One Work's jobs, its retained evidence plus the live queue, for a check that must not
    take an unread list for an empty one (#4326): raises when the Runtime cannot be read."""
    client: httpx.AsyncClient | None = getattr(app.state, "runtime_http", None)
    if client is None:
        raise RuntimeError("no Runtime client")
    params = {"work_id": work_id, "strict": "true"}
    evidence = await _runtime_rows(client, "/job-evidence", "evidence", params, strict=True)
    queue = await _runtime_rows(client, "/jobs", "jobs", params, strict=True)
    rows: dict[str, dict] = {}
    for row in [*evidence, *rows_for_work(queue, work_id)]:  # the queue's copy wins
        if row.get("id"):
            rows[str(row["id"])] = row
    return list(rows.values())


async def runtime_queue(app: Any, *, work_id: str = "") -> list[dict]:
    """The Runtime's live job queue, or no rows when it cannot be reached.

    ``work_id`` asks for only the rows that Work's page reads (#2837). Filtered here as well,
    so a Runtime from before the filter, which sends the whole queue, gives the same rows.
    """
    client: httpx.AsyncClient | None = getattr(app.state, "runtime_http", None)
    if client is None:
        return []
    if not work_id:
        return await _runtime_rows(client, "/jobs", "jobs")
    rows = await _runtime_rows(client, "/jobs", "jobs", {"work_id": work_id})
    return rows_for_work(rows, work_id)


async def runtime_jobs(
    app: Any, work_ids: Sequence[str], *, queue: list[dict] | None = None
) -> list[dict]:
    """These Works' verification jobs: their retained evidence plus the live queue (#2148).

    One queue read for all of them (none when ``queue`` was already read this pass), and one
    evidence read per Work: the evidence ledger keeps every finished job, so reading all of
    it would grow with the deck's whole history. An unreachable runtime gives no rows, which
    the cards show as no verification.
    """
    client: httpx.AsyncClient | None = getattr(app.state, "runtime_http", None)
    if client is None:
        return []
    evidence = await asyncio.gather(
        *(
            _runtime_rows(client, "/job-evidence", "evidence", {"work_id": work_id})
            for work_id in work_ids
        )
    )
    batches = [*evidence, queue if queue is not None else await runtime_queue(app)]
    rows: dict[str, dict] = {}
    for batch in batches:  # the queue's row, read last, wins over the evidence's copy
        for row in batch:
            if row.get("id"):
                rows[str(row["id"])] = row
    return list(rows.values())


def _db_path(app: Any) -> str | None:
    config = getattr(app.state, "config", None)
    return getattr(getattr(config, "history", None), "db_path", None)


# Job states that mean a verification is still in progress.
_PENDING_JOB_STATES = frozenset({"queued", "running"})


# How long after an ended turn its uncollected background commands still count as the chat's
# next step (#2890). A command that never finishes (a server left running) must not hold the
# Work forever.
BACKGROUND_HOLD = timedelta(hours=2)
# How long a chat's registered restart nudge counts as its Work's next step (#5495). The deploy
# restarts a held-back runtime anyway after ``QUIET_WAIT_S`` (30 min, scripts/deploy-live.sh);
# a nudge registered when no restart is coming must not hide an idle Work for the registry's
# whole 24-hour TTL.
RESTART_NUDGE_HOLD = timedelta(minutes=60)
#: How long a review with no live facts (an ask with no chat yet, or a chat the board has not
#: seen) reads as in review. Past it nothing of the deck's can start a reviewer on it, so it
#: reads stuck rather than "In review" for good (#3956 review).
UNSEEN_REVIEW_GRACE = timedelta(hours=1)


async def current_work_ids(app: Any, queue: Sequence[dict]) -> frozenset[str]:
    """Works with a verification queued or running (#2201), read from the queue in hand."""
    named = [
        str(job.get("work_id") or "")
        for job in queue
        if job.get("purpose") == verification.PURPOSE
        and str(job.get("state") or "") in _PENDING_JOB_STATES
    ]
    # One spelling per Work, so the ids match the Works list's own however a job typed it.
    refs = (parse_work_id(work_id) for work_id in named)
    return frozenset(ref.work_id for ref in refs if ref is not None)


#: Waits that are no step of a Work: a needs-you wait listens to every Work, and a watch
#: (#4466) runs after its Work finished, so the Work closes as if nothing waited.
UNTIED_KINDS = frozenset({KIND_NEEDS_YOU, KIND_WATCH})


def waiting_work_ids(
    app: Any, projection: Any, *, waits: Sequence[Any] | None = None, chats: Any = READ
) -> frozenset[str]:
    """Works a chat's wake-on is for (#4266): current until it fires, however quiet.

    A time wait may fall two weeks ahead, past ``RECENT_WORK``: without this a Work waiting
    for a check a week after its change shipped went Archived halfway and left the front page,
    with nothing on it saying it would come back. A needs-you wait is the owner's chat
    listening to every Work, not a step of its own Work, so it keeps none current; nor does
    a watch, which the deck runs after its Work finished (#4466).

    Each wait keeps one Work current, never every Work its chat is in (#4272): a long wait
    for one Work held a finished one in Active for two weeks. See ``wait_works``.

    ``waits`` and ``chats`` are the pass's, read off the loop (#4845); without them the
    registry and the chat map are read here.
    """
    if waits is None:
        registry = _wake_registry(app)
        if registry is None:
            return frozenset()
        try:
            waits = registry.all()
        except Exception:  # noqa: BLE001 -- an unreadable registry keeps no Work current
            return frozenset()
    waits = [wait for wait in waits if wait.kind not in UNTIED_KINDS]
    if not waits:
        return frozenset()
    works_of = _direct_works(projection, {wait.chat_id for wait in waits})
    state = getattr(app.state, "app_state", None)
    found = set()
    for wait in waits:
        works = works_of.get(wait.chat_id, ())
        candidates = wait_works(state, wait, works, chats=chats)
        if len(candidates) == 1 and set(candidates) <= set(works):
            found |= candidates
    return frozenset(found)


def _direct_works(projection: Any, chats: Collection[str]) -> dict[str, Sequence[str]]:
    """The Works each of ``chats`` is directly in, by chat id.

    Read from the projection's own index, built once per projection: each Work card asks,
    and a walk of every Work per card made a refresh quadratic (#4272 review).
    """
    direct = getattr(projection, "direct_works_for_chat", None)
    if direct is not None:
        return {chat: works for chat in chats if (works := direct(chat))}
    works_of: dict[str, list[str]] = {}
    for work in projection.works:
        for chat in {m.chat_id for m in work.memberships if m.direct and m.chat_id in chats}:
            works_of.setdefault(chat, []).append(work.work_id)
    return works_of


def _chat_pull_works(state: Any, wait: Any, chats: Any = READ) -> frozenset[str]:
    """The Works the waiting chat itself registered the wait's pull request for (#3392).

    Only that chat's own registrations, on every one of its legs: another chat registering
    the same pull request for another Work says nothing of this chat's wait, and two legs
    naming two Works leave it undecided (#4272 review).
    """
    registered = getattr(state, "session_pull_requests", None) or {}
    legs = getattr(state, "chat_session_keys", None)
    if legs is None:
        keys = (wait.session_key,)
    else:  # the pass's chat map when it has one, so no lookup reads the database (#4845)
        keys = legs(wait.session_key) if chats is READ else legs(wait.session_key, chats)
    wanted = (wait.repository, wait.number)
    return frozenset(
        ref.work_id
        for key in dict.fromkeys((*keys, wait.session_key))
        for ref in registered.get(key, ())
        if getattr(ref, "work_id", "") and ref.identity == wanted
    )


def wait_works(
    state: Any, wait: Any, works: Sequence[str], *, chats: Any = READ
) -> frozenset[str]:
    """The Works ``wait`` may be for, of ``works`` (those its chat is directly in): #4272.

    One rule for both questions a wait answers. A Work stays current only for a wait whose
    answer is that one Work (``waiting_work_ids``), and a Work's status reads a wait only when
    the answer holds that Work (``derived_for``). In order: the Work the wait names, even one
    outside ``works`` (then it is no Work of this chat's); else the chat's only Work; else, of
    several, the Works the chat registered the wait's pull request for (two legs naming two
    Works leave those two undecided: the repository never breaks that tie), or the only one in
    the wait's repository; else every one of them, undecided. Empty when the chat is in no
    Work the projection knows.
    """
    if wait.work_id:
        return frozenset((wait.work_id,))
    if len(works) <= 1:
        return frozenset(works)
    if wait.number is not None:
        registered = _chat_pull_works(state, wait, chats) & set(works)
        if registered:
            return registered
    if wait.repository:
        same = [w for w in works if (r := parse_work_id(w)) and r.repository == wait.repository]
        if len(same) == 1:
            return frozenset(same)
    return frozenset(works)


def _read_claims(
    db_path: str | Path | None, work_ids: Sequence[str]
) -> dict[str, list[WorkspaceClaim] | None]:
    """Each Work's workspace claims, read-only, in one thread hop."""
    if db_path is None:
        return {work_id: [] for work_id in work_ids}
    return {work_id: read_claims(db_path, work_id) for work_id in work_ids}


def _board_and_backlog(app: Any) -> tuple[Any, Any]:
    issues = getattr(app.state, "issues", None)
    if issues is None:
        return None, None
    board = issues.read_board()
    try:
        backlog = issues.cached()
    except Exception:  # noqa: BLE001 -- titles are decoration; a bad cache must not hide Works
        logger.debug("issue cache unreadable for Work titles", exc_info=True)
        _degraded("issue_backlog")
        backlog = None
    return board, backlog


def _attention(
    app: Any,
    insights: Sequence[Any],
    presentation: Any,
    states: Mapping[str, str],
    pending_message_ids: Collection[str] = (),
) -> tuple[WorkAttention, ...]:
    """The Deckhand cards a Work owns. ``states`` is the pass's ``insight_states``: the same
    for every Work, so read once per pass rather than once per card (#2841)."""
    if not insights:
        return ()
    assistant = getattr(app.state, "assistant", None)
    state = app.state.app_state
    sessions = state.sessions
    rows = []
    for insight in insights:
        session = sessions.get(insight.session_key)
        shown = presentation.display(session) if session is not None and presentation else session
        asks, question, interaction, header, key, ids = _open_question(
            state, assistant, insight, session
        )
        retry_id = quota_retry_message_id(session) if session is not None else None
        rows.append(
            WorkAttention(
                session_key=insight.session_key,
                chat_title=getattr(shown, "display_title", "") or insight.session_key,
                state=states.get(insight.session_key, insight.kind),
                href=getattr(session, "detail_path", "") or f"/sessions/{insight.session_key}",
                asks=asks,
                question=question,
                interaction=interaction,
                header=header,
                # A quota retry or a memory wake (#5204) starts it again by itself.
                recovering=bool(retry_id and retry_id in pending_message_ids)
                or memory_wake_pending(session, pending_message_ids),
                cause=str(getattr(insight, "cause", "") or ""),
                question_key=key if asks else "",
                question_ids=ids if asks else (),
            )
        )
    return tuple(rows)


# Pending interactions that ask the operator a question; the rest (a permission, a command
# or file approval, a browser step) ask for a decision, not an answer.
_QUESTION_INTERACTIONS = frozenset({"question", "mcp_form"})


def _open_question(
    state: Any, assistant: Any, insight: Any, session: Any
) -> tuple[bool, str, str, str, str, tuple[str, ...]]:
    """``(asks, question, interaction kind, header, key, ids)`` for the chat behind a Deckhand
    card (#2224); the header is the form question's own short name, "" for a question in text.
    ``key`` is the question's identity (``WorkAttention.question_key``, #5341): the box's
    interaction id, or the parked question's asking chat, source and sequence; "" for a
    question known only from the session's text, which has none. ``ids`` names each question
    on its own (``WorkAttention.question_ids``): a box of a chat's open questions taken
    together has one id for the whole set, which changes when one of them is answered too.

    The deck's own facts decide it, never the card. A live pending interaction comes first,
    read the way Deckhand reads it, and asks only when it is question-style. Otherwise the
    chat's open question decides while one is recorded: a reply sets its ``answered_seq`` at
    once, while ``Session.question`` keeps the same text until a later agent turn proves the
    chat went on, so the session text is trusted only when no record exists.
    """
    from ..providers import pending_interaction_for

    accounts = getattr(assistant, "accounts", None)
    pending = (
        pending_interaction_for(session, accounts)
        if session is not None and accounts is not None
        else None
    )
    if pending is not None:
        first = next((q for q in pending.questions if q.prompt.strip()), None)
        asked = first.prompt if first is not None else ""
        text = (asked or pending.message or pending.title or "").strip()
        header = str(first.header or "").strip() if first is not None else ""
        kind = pending.kind or "interaction"
        key = str(pending.id or "")
        ids = box_question_ids(insight.session_key, pending)
        return pending.kind in _QUESTION_INTERACTIONS, text, kind, header, key, ids
    finder = getattr(state, "open_question_for", None)
    parked = finder(insight.session_key) if finder is not None else None
    if parked is not None:
        text = parked.question.strip() if parked.answered_seq is None else ""
        key = f"chat:{parked.session_key}:{parked.source}:{parked.asked_seq}" if text else ""
        return bool(text), text, "", "", key, (key,) if key else ()
    text = str(getattr(session, "question", "") or "").strip()
    # No record names it: its text does, so Later still sees a different one as new.
    ids = (f"text:{insight.session_key}:{text}",) if text else ()
    return bool(text), text, "", "", "", ids


@dataclass(frozen=True)
class _Pass:
    """One snapshot of everything the Work cards read, gathered once."""

    state: Any
    projection: Any
    chats: Any
    legs: dict[str, tuple[str, ...]]
    board: Any
    backlog: Any
    insights: tuple[Any, ...]
    owned: dict[str, list[Any]]
    presentation: Any
    # The backlog's cached open pull requests by the issue each one closes or, in its own
    # repository, names in its branch (#2226).
    open_pulls: dict[str, tuple[dict, ...]] = field(default_factory=dict)
    # Every custom Work title by id (#2328): one control-DB read for the whole pass.
    titles: dict[str, str] = field(default_factory=dict)
    agent_titles: dict[str, str] = field(default_factory=dict)  # a worker's names (#2474)
    # The names Works' own agent chats gave themselves, by Work id (#3597).
    chat_titles: dict[str, str] = field(default_factory=dict)
    # The commits finished ChatGPT review chats covered, by the pull request each reviewed
    # (#2411): the chat board's rows in memory and the review history's ``chat`` rows.
    chat_reviews: dict[tuple[str, int], tuple[str, ...]] = field(default_factory=dict)
    # Each open pull request's review history by ``owner/repo#n``, one read per pass (#3956):
    # what a Work's review status is read from, head by head.
    review_events: dict[str, tuple[review_history.ReviewEvent, ...]] = field(default_factory=dict)
    limit_events: dict = field(default_factory=dict)
    work_reviews: dict = field(default_factory=dict)
    # The live facts of each review chat on the board by its number (#2895, #2943): an open
    # one's, or one about to be opened again; ``None`` for one that closed.
    review_chats: dict[int, OpenReview | None] = field(default_factory=dict)
    # Each visible Deckhand card's rendered attention state, by session key: one walk of the
    # insights per pass, not one per Work card (#2841).
    insight_states: dict[str, str] = field(default_factory=dict)
    # Every scheduled/dispatching message id in one pass-wide DB read. A cancelled or failed
    # quota retry is absent, so its stopped chat returns to Needs retry (#2928 review).
    pending_message_ids: frozenset[str] = frozenset()
    # The quota retries a person cancelled: their chat is theirs, not a bug (#4074).
    cancelled_retry_ids: frozenset[str] = frozenset()
    # The chats a message is being handed to, or was just delivered to (#3084).
    message_handoffs: dict[str, datetime] = field(default_factory=dict)
    designs: design_waits.Evidence | None = None
    # Every wake-on, read with the pass (#4845); ``None`` when not, and ``waiting_work_ids``
    # reads the registry itself.
    waits: tuple | None = None
    # ``unstarted_issues`` of the pass's backlog, read with it (#4845); ``None`` when not.
    unstarted: dict | None = None
    # Each chat's restart-nudge registration by chat identity (#5495), read with the pass.
    restart_nudges: dict[str, datetime] = field(default_factory=dict)


def _cached_issues(
    app: Any, candidates: Sequence[Any], *, strict: bool = False
) -> dict[str, dict]:
    """Each candidate's cached issue record, in one local metadata-cache read (#2219).

    Every Work asks: the record is the issue's title after it closes, and its ``closedAt``
    finishes the Work (#2226). No GitHub call is made; a Work the deck never resolved simply
    has no record. ``strict`` raises a failed read rather than answering with no records
    (#3553).
    """
    issues = getattr(app.state, "issues", None)
    lookup = getattr(issues, "cached_issues", None)
    if lookup is None:
        return {}
    wanted = {(item.ref.repository, item.ref.number): item.ref.work_id for item in candidates}
    try:
        records = lookup(wanted)
    except Exception:  # noqa: BLE001 -- a cache that cannot answer leaves every Work unfinished
        logger.debug("issue cache unreadable for the Work overview", exc_info=True)
        _degraded("cached_issues")
        if strict:
            raise
        return {}
    return {wanted[ref]: record for ref, record in records.items() if ref in wanted}


def _open_pulls(backlog: Any) -> dict[str, tuple[dict, ...]]:
    """The backlog's cached open pull requests keyed by the issue each one closes or, in its
    own repository, names in its branch."""
    by_issue = getattr(backlog, "pulls_for_work", None)
    return by_issue() if by_issue is not None else {}


def _cached_pulls(app: Any, urls: Sequence[str], *, strict: bool = False) -> dict[str, dict]:
    """The cached row of each pull request by lowercased URL, in one local read (#2226).

    The rows ``git_context`` and the webhook write-through keep; no GitHub call is made, and
    a pull request the deck never resolved has no row, which reads as state unknown.
    """
    issues = getattr(app.state, "issues", None)
    lookup = getattr(issues, "cached_pulls", None)
    wanted = {}
    for url in urls:
        identity = pull_identity(url)
        if identity is not None:
            wanted[identity] = url.lower()
    if lookup is None or not wanted:
        return {}
    try:
        records = lookup(wanted)
    except Exception:  # noqa: BLE001 -- unknown pull request state is never a guess
        logger.debug("pull request cache unreadable for the Work overview", exc_info=True)
        _degraded("cached_pulls")
        if strict:
            raise
        return {}
    return {
        wanted[ref]: _code_lines_row(ref[0], record)
        for ref, record in records.items()
        if ref in wanted
    }


def _code_lines_row(repository: str, row: Any) -> Any:
    """``row`` with its comment-free line counts (``code_lines.recounted_row``, #4812)."""
    from .. import code_lines

    return code_lines.recounted_row(repository, row)


@dataclass(frozen=True)
class _PassReads:
    """The part of a pass read from files and databases, which can run off the event loop."""

    board: Any
    backlog: Any
    titles: dict[str, str]
    agent_titles: dict[str, str]
    chat_titles: dict[str, tuple[str, str]]
    review_events: dict[str, tuple[review_history.ReviewEvent, ...]]
    pending_message_ids: frozenset[str]
    cancelled_retry_ids: frozenset[str]
    message_handoffs: dict[str, datetime]
    designs: design_waits.Evidence
    limit_events: dict = field(default_factory=dict)
    work_reviews: dict = field(default_factory=dict)
    chats: Any = READ
    work_links: tuple | None = None
    review_fallback: _FallbackReads | None = None
    wake_fresh: tuple | None = None
    unstarted: dict | None = None
    restart_nudges: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True)
class _FallbackReads:
    """What ``_review_chats`` reads of the fallback reviewer's files (#4845): its ledger,
    and the session key the control DB holds for each reviewer's token."""

    ledger: tuple[float, dict] | None
    tokens: dict[str, str]
    unbound: frozenset[str]
    quiet: float | None
    start: Any


def _fallback_reads(app: Any) -> _FallbackReads | None:
    """The fallback reviewer's ledger, quiet time, switch and last ChatGPT start, read from
    its files; ``None`` when it is off."""
    fallback = getattr(app.state, "review_fallback", None)
    if fallback is None or not fallback.enabled:
        return None
    ledger: tuple[float, dict] | None = None
    tokens: dict[str, str] = {}
    unbound: frozenset[str] = frozenset()
    quiet: float | None = None
    start = None
    try:
        ledger = fallback.reviewer_ledger()
        quiet = fallback.quiet_after_s()
    except Exception:  # noqa: BLE001 -- unreadable: no stuck call, never a false one
        logger.debug("review fallback ledger unreadable for the Work overview", exc_info=True)
        ledger, quiet = None, None
    else:
        tokens, unbound = _reviewer_tokens(app, ledger[1])
    try:
        # ChatGPT is only pressed while the switch is off (#3326).
        start = fallback.last_start() if fallback.switch() is None else None
    except Exception:  # noqa: BLE001 -- unreadable: no failure named, never a false one
        logger.debug("last ChatGPT start unreadable for the Work overview", exc_info=True)
    return _FallbackReads(ledger, tokens, unbound, quiet, start)


def _reviewer_tokens(app: Any, ledger: dict) -> tuple[dict[str, str], frozenset[str]]:
    """The session key the control DB holds for each reviewer's newest token, and the tokens
    it holds none for. Read here, in the thread, and never through the deck state's token
    map: the loop owns that map, and a lookup that misses it writes the key in (#4845)."""
    tokens = {
        token
        for starts in ledger.values()
        if starts and (token := starts[-1].get("token"))
    }
    db = getattr(getattr(app.state, "app_state", None), "budget_db", None)
    lookup = getattr(db, "session_key_for_token", None)
    if lookup is None:
        return {}, frozenset()
    found: dict[str, str] = {}
    try:
        for token in tokens:
            if key := lookup(token):
                found[token] = key
    except Exception:  # noqa: BLE001 -- unreadable: the loop answers from the map it holds
        logger.debug("reviewer tokens unreadable for the Work overview", exc_info=True)
        # Every token unbound for this pass, so the loop does not ask the DB again (#4851).
        return {}, frozenset(tokens)
    return found, frozenset(tokens - found.keys())


def _fallback_started(app: Any, reads: _FallbackReads | None) -> dict[int, tuple[float, bool]]:
    """Each review chat's last reviewer start and whether that reviewer still runs, on the
    loop from the thread's ledger read: the tokens it resolved, and the ones it found
    unbound, answer the deck state's lookups here, so asking whether a reviewer runs reads
    no database (#4845)."""
    fallback = getattr(app.state, "review_fallback", None)
    if reads is None or reads.ledger is None or fallback is None:
        return {}
    resolved = getattr(getattr(app.state, "app_state", None), "tokens_resolved", None)
    try:
        if resolved is None:
            return fallback.reviewers_from(reads.ledger)
        with resolved(reads.tokens, reads.unbound):
            return fallback.reviewers_from(reads.ledger)
    except Exception:  # noqa: BLE001 -- unreadable: no stuck call, never a false one
        logger.debug("review fallback ledger unreadable for the Work overview", exc_info=True)
        return {}


def _wake_registry(app: Any) -> Any:
    return getattr(getattr(app.state, "wake_on", None), "registry", None)


def _pass_reads(app: Any) -> _PassReads:
    """Every file and database read the pass makes (#2841, #4845).

    The rule: the pass's part on the event loop reads only Python objects the loop itself
    changes (the deck state's maps, the chat board's rows, the bus, the deck's memos). Every
    SQLite statement and every file read or ``stat``, a read behind a store's lock included,
    is made here, in a worker thread when ``gather_pass_off_loop`` runs it, and handed in as
    a value: the Poller board, the cached backlog and its unstarted issues (``deck_claims``
    reads the accounts and the Poller overlays), the control DB's names, the review history,
    the chat map, the Work link rows, the fallback reviewer's files and the wake-on file.
    What must run on the loop (the wake-on registry's change hook) is not run here.
    """
    board, backlog = _board_and_backlog(app)
    scheduler = getattr(app.state, "scheduled_messages", None)
    pending_message_ids = (
        scheduler.pending_ids()
        if scheduler is not None and hasattr(scheduler, "pending_ids")
        else frozenset()
    )
    cancelled = getattr(scheduler, "cancelled_retry_ids", None)
    cancelled_retry_ids = cancelled() if cancelled is not None else frozenset()
    from ..work_derived import HANDOFF_GRACE

    designs = design_waits.read(app)
    now = datetime.now(UTC)
    handoffs = getattr(scheduler, "handoffs", None)
    try:
        message_handoffs = handoffs(now, now - HANDOFF_GRACE) if handoffs is not None else {}
    except Exception:  # noqa: BLE001 -- a failed read must not invite a second message
        _degraded("message_handoffs")
        logger.warning("Unreadable Work message handoffs", exc_info=True)
        message_handoffs = {}
    state = app.state.app_state
    links = getattr(state, "work_link_rows", None)
    fresh = getattr(_wake_registry(app), "read_fresh", None)
    try:
        wake_fresh = fresh() if fresh is not None else None
    except Exception:  # noqa: BLE001 -- unreadable: the loop keeps the waits it holds
        logger.debug("wake-on registry unreadable for the Work overview", exc_info=True)
        wake_fresh = None
    limit_events = {}
    read_shared = getattr(getattr(app.state, "control_db", None), "work_reviews", None)
    try:
        shared = read_shared() if read_shared else {}
    except Exception:
        _degraded("review_events")
        shared = {}
    return _PassReads(
        board=board,
        backlog=backlog,
        titles=_custom_titles(app),
        agent_titles=_agent_titles(app),
        chat_titles=_chat_titles(app),
        review_events=_review_events(app, limit_events),
        limit_events=limit_events,
        work_reviews=shared,
        pending_message_ids=pending_message_ids,
        cancelled_retry_ids=cancelled_retry_ids,
        message_handoffs=message_handoffs,
        designs=designs,
        chats=state.chat_snapshot() if hasattr(state, "chat_snapshot") else READ,
        work_links=links() if links is not None else None,
        review_fallback=_fallback_reads(app),
        wake_fresh=wake_fresh,
        unstarted=unstarted_issues(
            backlog, now=now, mine=getattr(app.state, "deck_claims", None)
        ),
        restart_nudges=_read_restart_nudges(app),
    )


def _read_restart_nudges(app: Any) -> tuple[tuple[str, float], ...]:
    """The restart-nudge registry's ``(session key, registered at)`` pairs (#5495), read off
    the loop with the pass, again only once the file's mtime moved. Unreadable is none."""
    settings = getattr(getattr(app.state, "config", None), "restart_nudge", None)
    if settings is None:
        return ()
    from ..restart_nudge import RestartNudgeRegistry

    try:
        stamp = settings.path.stat().st_mtime_ns
    except OSError:
        return ()  # no registry: nobody waits for a restart
    cached = getattr(app.state, "work_restart_nudges", None)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    try:
        entries = RestartNudgeRegistry(settings.path, ttl_s=settings.ttl_s).entries()
    except Exception:  # noqa: BLE001 -- an unreadable registry holds no Work
        logger.warning("restart-nudge registry unreadable", exc_info=True)
        return ()
    found = tuple((entry.session_key, entry.registered_at) for entry in entries)
    app.state.work_restart_nudges = (stamp, found)
    return found


def _chat_restart_nudges(state: Any, pairs: Any, chats: Any) -> dict[str, datetime]:
    """``pairs`` by chat identity, from the pass's own chat map (#5495 review): the registry
    names a leg by its session key, a Work names its chat by its durable identity."""
    identity = getattr(state, "chat_identity_key", None)
    found: dict[str, datetime] = {}
    for key, registered in pairs:
        try:
            at = datetime.fromtimestamp(registered, UTC)
            # No chat map: the key as it is, never a database read on the loop.
            chat = identity(key, chats) if identity is not None and chats is not None else key
        except Exception:  # noqa: BLE001 -- a bad entry holds nothing
            continue
        if chat not in found or at > found[chat]:
            found[chat] = at
    return found


async def gather_pass_off_loop(app: Any) -> _Pass:
    """``gather_pass`` with its file and database reads in a thread, so a rebuild of the Work
    cards does not hold every other request on the event loop while it reads (#2841). The
    in-memory snapshot is still taken on the loop, where the state it reads is changed."""
    return gather_pass(app, await asyncio.to_thread(_pass_reads, app))


def gather_pass(app: Any, reads: _PassReads | None = None) -> _Pass:
    from .render import assistant_insight_states

    state = app.state.app_state
    assistant = getattr(app.state, "assistant", None)
    if reads is None:
        reads = _pass_reads(app)
    board, backlog = reads.board, reads.backlog
    chats = reads.chats
    if chats is READ:  # a state with no chat map to hand in
        projection = state.work_projection()
        chats = state.chat_snapshot()
        presentation = state.session_presentation()
    else:
        projection = state.work_projection(chats=chats, links=reads.work_links)
        presentation = state.session_presentation(chats=chats)
    adopt = getattr(_wake_registry(app), "adopt", None)
    try:
        waits = adopt(reads.wake_fresh) if adopt is not None else None
    except Exception:  # noqa: BLE001 -- a failed hook drops the waits, never the page
        logger.debug("wake-on registry not adopted for the Work overview", exc_info=True)
        waits = ()
    insights = tuple(assistant.visible_insights) if assistant is not None else ()
    chat_of = {
        insight.session_key: state.chat_identity_key(insight.session_key, chats)
        for insight in insights
    }
    return _Pass(
        state=state,
        projection=projection,
        chats=chats,
        legs=chat_legs(state, chats),
        board=board,
        backlog=backlog,
        insights=insights,
        owned=attribute_insights(insights, projection, chat_of),
        presentation=presentation,
        open_pulls=_open_pulls(backlog),
        titles=reads.titles,
        agent_titles=reads.agent_titles,
        chat_titles=own_chat_titles(
            reads.chat_titles, projection, lambda key: state.chat_identity_key(key, chats)
        ),
        chat_reviews=_kept(
            app, "work_chat_reviews", _chat_reviews(app, reads.review_events)
        ),
        review_events=reads.review_events,
        limit_events=reads.limit_events,
        work_reviews=reads.work_reviews,
        review_chats=_review_chats(app, reads.review_fallback),
        insight_states=assistant_insight_states(assistant) if assistant is not None else {},
        pending_message_ids=reads.pending_message_ids,
        cancelled_retry_ids=reads.cancelled_retry_ids,
        message_handoffs=reads.message_handoffs,
        designs=reads.designs,
        waits=waits,
        unstarted=reads.unstarted,
        restart_nudges=_chat_restart_nudges(state, reads.restart_nudges, chats),
    )


def _work_history(app: Any, events):
    policy = getattr(getattr(app.state, "config", None), "review", None)
    if getattr(policy, "pool_account", ""):
        return review_authority.resolve(events)
    return events


def _review_events(app: Any, raw=None) -> dict[str, tuple[review_history.ReviewEvent, ...]]:
    """Every open pull request's review history, in one read (#3956)."""
    read = getattr(app.state.app_state, "all_review_events", None)
    if read is None:
        return {}
    try:
        rows = read()
        if raw is not None:
            raw.update(rows)
        return {pull: tuple(_work_history(app, events)) for pull, events in rows.items()}
    except Exception:  # noqa: BLE001 -- unreadable: no review is credited, as before
        logger.debug("review history unreadable for the Work overview", exc_info=True)
        _degraded("review_events")
        return {}


def _chat_reviews(
    app: Any, history: Mapping[str, Sequence[review_history.ReviewEvent]]
) -> dict[tuple[str, int], tuple[str, ...]]:
    """What the chat's ChatGPT chip calls reviewed, for the Work's Review step (#2411).

    A review chat opened by hand is on the chat board, and the deck recorded the commit it
    was opened about, but the instance's reviewer never hears of it. Only a finished review
    with a recorded commit counts: an unknown commit is never credited to the current head.
    """
    service = chat_board_service(app.state)
    if service is None or not history:
        return {}
    heads = review_history.chat_heads(
        (event for events in history.values() for event in events), service.repository
    )
    found: dict[tuple[str, int], tuple[str, ...]] = {}
    for row in list(service.board.rows.values()):
        if row.state != "closed" or review_target(row.title) is None:
            continue
        # Each pull request the chat covered, not the chat's title: a Work's chat is titled
        # by its issue and covers every pull request it listed (#2637).
        for key, head in heads.get(row.number, {}).items():
            found[key] = (*found.get(key, ()), head)
    return found


@dataclass(frozen=True)
class OpenReview:
    """The live facts of one still-open review chat, by its number (#2895, #2943)."""

    chat: int
    opened_at: datetime | None = None
    #: The last sign of a reviewer: the opening, the chat's own activity, a fallback start.
    active_at: datetime | None = None
    reviewing: bool = False  # a fallback reviewer of ours runs on it now
    #: When its quiet means no reviewer is coming; None while one runs or when unknown.
    stuck_at: datetime | None = None
    #: Labelled ``blocked`` or ``needs-more-info``: a reviewer stopped in it (#2974).
    held: bool = False
    #: Closed by a reviewer that gave up, with the Work's next chat still owed by the deck:
    #: until when the deck tries to open it (#3192). ``None`` for an open chat.
    reopen_until: datetime | None = None
    #: Why ChatGPT was not started on it, in words for the owner (#3326); "" when it was.
    start_failed: str = ""
    #: Why it is ``held``, from the newest ``Blocked:`` comment (#3356); "" when none said.
    held_why: str = ""
    #: A reviewer of ours ran on it, ended, and left it held: the deck's one retry is spent,
    #: and the review is stuck at once rather than after the quiet wait (#3356).
    stopped_by_ours: bool = False


def _review_chats(app: Any, reads: Any = READ) -> dict[int, OpenReview | None]:
    """Each review chat on the board by number: an open one with when it opened and was last
    worked on (#2943), one about to be opened again (#3192), or ``None`` for one that closed.
    The chat board's rows in memory and the fallback reviewer's ledger, ``reads``, read off
    the loop with the pass (#4845), or here when not handed in; no GitHub call. Which pull
    request and head a chat is about is the review history's."""
    service = chat_board_service(app.state)
    if service is None:
        return {}

    def _moment(value: str) -> datetime | None:
        try:
            at = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        except ValueError:
            return None
        return at if at.tzinfo is not None else None

    if reads is READ:
        reads = _fallback_reads(app)
    started = _fallback_started(app, reads)
    quiet = reads.quiet if reads is not None else None
    start = reads.start if reads is not None else None
    from ..review_fallback import start_failed_on

    found: dict[int, OpenReview | None] = {}
    for row in list(service.board.rows.values()):
        if review_target(row.title) is None:
            continue
        if row.state != "open":
            found[row.number] = None
            continue
        opened = _moment(row.created_at)
        moments = [at for at in (opened, _moment(row.updated_at)) if at is not None]
        last_start, reviewing = started.get(row.number, (None, False))
        if last_start is not None:
            moments.append(datetime.fromtimestamp(last_start, UTC))
        active = max(moments, default=None)
        held = any(label in row.labels for label in NEEDS_YOU_LABELS)
        # Only a `blocked` review is a failed one; `needs-more-info` waits on a person's answer.
        blocked = "blocked" in row.labels and "needs-more-info" not in row.labels
        # A failure our reviewer confirmed: a `Blocked:` reason written after it started. A
        # person's bare `blocked` label, or an older run's reason, is not one.
        stopped_at = service.board.blocked_at(row.number) if blocked else None
        ours_stopped = (
            stopped_at is not None
            and last_start is not None
            and stopped_at >= last_start
            and not reviewing
        )
        stuck_at = (
            (active if ours_stopped else active + timedelta(seconds=quiet))
            if quiet is not None and active is not None and not reviewing
            else None
        )
        found[row.number] = OpenReview(
            chat=row.number,
            opened_at=opened,
            active_at=active,
            reviewing=reviewing,
            stuck_at=stuck_at,
            held=held,
            start_failed=start_failed_on(row, start),
            held_why=service.board.block_reason(row.number) if blocked else "",
            stopped_by_ours=ours_stopped,
        )
    if reads is not None:
        # A give-up whose next chat the deck is about to open (#3192): the review is still
        # the deck's, not an agent's turn that ended without a next step.
        from ..review_fallback import REOPEN_WITHIN_S, awaiting_reopen

        for number, _target, gave_up in awaiting_reopen(service.board, now=time.time()):
            row = service.board.rows.get(number)
            if row is None:
                continue
            at = datetime.fromtimestamp(gave_up, UTC)
            found[number] = OpenReview(
                chat=number,
                opened_at=_moment(row.created_at),
                active_at=at,
                reopen_until=at + timedelta(seconds=REOPEN_WITHIN_S),
            )
    return found


def _head_review(snapshot: Any, output: Any) -> tuple[review_history.HeadReview, bool]:
    """``output``'s review at the head the card holds, read from its history (#3956), and
    whether a newer head's ask stood in for it.

    The card's cached head can lag the push a review was asked for (#2943): when the newest
    ask or chat of the pull request is about another head and newer than anything at the
    card's, that head's answer is used, but only for "in review", never for a verdict.
    """
    history = getattr(snapshot, "review_events", None) or {}
    rows = history.get(f"{output.repository}#{output.number}".lower(), ())
    here = review_history.at_head(rows, output.head)
    asks = [event for event in rows if event.kind in (review_history.ASKED, review_history.CHAT)]
    newest = max(asks, key=lambda event: (event.at, event.seq), default=None)
    if (
        newest is not None
        and newest not in here
        and all((event.at, event.seq) < (newest.at, newest.seq) for event in here)
    ):
        found = review_history.head_review(e for e in rows if e.head == newest.head)
        lag = review_history.HeadReview(
            review_since=found.review_since, review_chat=found.review_chat
        )
        return lag, True
    return review_history.head_review(here), False


def _chat_number(ref: str) -> int | None:
    number = (ref or "").rpartition("#")[2]
    return int(number) if number.isdigit() else None


def _custom_titles(app: Any) -> dict[str, str]:
    """The names the operator gave Works on this deck (#2328); none is the derived title."""
    control = getattr(app.state, "control_db", None)
    if control is None:
        return {}
    try:
        return control.work_titles()
    except Exception:  # noqa: BLE001 -- an unreadable name is the derived title, never a gap
        logger.debug("custom Work titles unreadable", exc_info=True)
        return {}


def _agent_titles(app: Any) -> dict[str, str]:
    """The names workers gave their Works when they reported (#2474), by Work id."""
    control = getattr(app.state, "control_db", None)
    if control is None:
        return {}
    try:
        return control.work_agent_titles()
    except Exception:  # noqa: BLE001 -- an unreadable name is the derived title, never a gap
        logger.debug("worker Work titles unreadable", exc_info=True)
        return {}


def _chat_titles(app: Any) -> dict[str, tuple[str, str]]:
    """The names Works' own agent chats gave themselves, and the session key each started
    under, by Work id (#3597)."""
    control = getattr(app.state, "control_db", None)
    if control is None:
        return {}
    try:
        return control.work_start_chats()
    except Exception:  # noqa: BLE001 -- an unreadable name is the derived title, never a gap
        logger.debug("Work-start chat titles unreadable", exc_info=True)
        return {}


def own_chat_titles(
    starts: Mapping[str, tuple[str, str]], projection: Any, chat_key: Callable[[str], str]
) -> dict[str, str]:
    """Each Work's own chat's name, for a chat in that Work alone (#3964).

    A chat in other Works too went on to one of them: asked for v2 and v3 after v1 merged,
    the v1 Work's chat renamed itself "v3", and the v1 card read "v3". Which Works a chat is
    in is the Work projection's answer, the same one the cards' status reads."""
    return {
        work_id: title
        for work_id, (title, key) in starts.items()
        if len(projection.works_for_chat(chat_key(key))) <= 1
    }


def start_chat_title(snapshot: Any, work_id: str) -> str:
    """The name the chat the deck started for this Work gave itself, "" for none (#3597).

    Only that chat (``Db.work_start_chats``): a helper, reviewer or rescue chat in the
    Work never names it."""
    return snapshot.chat_titles.get(work_id, "")


# --- one Work card, rebuilt only when what it reads moved (ADR 0007, #2865) ------------------

# A card and the front page derive a few states from the clock: a finished Work coming back,
# the recent windows. Each ends this
# long after a stamp the card or its facts carry, so a reused card is only reused until the
# earliest such moment — a deadline, not a cache age.
_TIME_THRESHOLDS = (
    CONTINUED_GRACE,
    FINISH_SLACK,
    RECENT_WORK,
    RECENT_CHAT,
)


def _stamps(value: Any, depth: int = 0):
    """Every aware datetime inside a card or its facts, a few levels deep."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            yield value
        return
    if depth > 3:
        return
    if is_dataclass(value) and not isinstance(value, type):
        for item in fields(value):
            yield from _stamps(getattr(value, item.name), depth + 1)
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from _stamps(item, depth + 1)


def _derived_deadlines(value: Any):
    """The moment each card's derived status changes by itself (#2943: a review going
    quiet), in a card or a sequence of cards."""
    if isinstance(value, (tuple, list)):
        for item in value:
            yield from _derived_deadlines(item)
        return
    deadline = getattr(getattr(value, "derived", None), "deadline", None)
    if isinstance(deadline, datetime) and deadline.tzinfo is not None:
        yield deadline


def time_deadline(now: datetime, *values: Any) -> datetime | None:
    """The first moment after ``now`` a clock-derived state of these may change."""
    return min(
        (
            *(
                moment
                for value in values
                for stamp in _stamps(value)
                for gap in _TIME_THRESHOLDS
                if (moment := stamp + gap) > now
            ),
            *(moment for value in values for moment in _derived_deadlines(value) if moment > now),
        ),
        default=None,
    )


#: Published when a derived status's own inputs move: a wake-on (#2895).
WORK_INPUTS_TOPIC = "work_inputs"


def _deck_reviews_key(app: Any, snapshot: Any) -> tuple[tuple, tuple[int, int], tuple]:
    """The deck-wide part of every card's derived key, worked out once per pass (#4014).

    Every review chat on the board, the review history's size and newest row, and the
    review chats the deck already started a reviewer on: none is the card's own, and with
    thousands of review chats reading them once per card was half the web loop's CPU. The
    deck starts reviewers only after a pass built its cards, so the pass reads one answer.
    """

    def read() -> tuple[tuple, tuple[int, int], tuple]:
        chats = getattr(snapshot, "review_chats", None) or {}
        reviews = tuple(sorted(chats.items(), key=lambda item: item[0]))
        # The review history, which every review line reads (#3956): any new row or a pull
        # request's rows dropped moves it.
        history = getattr(snapshot, "review_events", None) or {}
        events = [event for rows in history.values() for event in rows]
        reviewed = (len(events), max((event.seq for event in events), default=0))
        endings = getattr(app.state, "work_endings", None)
        retried = tuple(
            number
            for number, _review in reviews
            if endings is not None and endings.review_started(number)
        )
        return reviews, reviewed, retried

    return _per_pass(
        ("deck_reviews", id(snapshot)), lambda: _kept(app, "work_deck_reviews_key", read())
    )


def _kept(app: Any, name: str, value: Any) -> Any:
    """``value``, or the equal object an earlier pass read, so each card's check ends at "the
    same object": it holds every review chat, and was compared card by card (#4639)."""
    before = getattr(app.state, name, None)
    if before is not None and before == value:
        return before
    setattr(app.state, name, value)
    return value


def _derived_key(app: Any, snapshot: Any, ref: WorkRef) -> tuple:
    """What a derived status reads beyond the chats, for the card cache (#2895 step 3)."""
    if not _switched(app, ref.repository):
        return ()
    from ..work_router import owner_of_issue

    owner = owner_of_issue(
        snapshot.state, ref.repository, ref.number, projection=getattr(snapshot, "projection", None)
    )
    wake_on = getattr(app.state, "wake_on", None)
    registry = getattr(wake_on, "registry", None)
    waits = tuple(registry.for_chat(owner[0])) if registry is not None and owner else ()
    reviews, reviewed, retried = _deck_reviews_key(app, snapshot)
    # The release's Ready for merge and the deck's one request for a next step (#2960).
    awaiting = tuple(sorted(_awaiting_merge(app, ref.work_id).items()))
    # Its place in the deck's merge queue (#3022).
    queued = tuple(_queue_places(app, ref.work_id))
    # What its own pull request waits for (#3097).
    held = _pr_hold(app, ref.work_id, ())
    endings = getattr(app.state, "work_endings", None)
    asked = endings.get(ref.work_id) if endings is not None else (None, None)
    handoffs = getattr(snapshot, "message_handoffs", None) or {}
    handed = (owner[0] in handoffs, handoffs.get(owner[0])) if owner else (False, None)
    # The check of its merged change in the live app (#3141).
    live = _live_state(app, ref.work_id)
    # The deck's own retry of a turn a full account stopped, while it is scheduled (#3305).
    pending = getattr(snapshot, "pending_message_ids", None) or frozenset()
    retrying = tuple(sorted(i for i in pending if i.startswith(QUOTA_RETRY_ID_PREFIX)))
    return (
        owner,
        waits,
        reviews,
        reviewed,
        awaiting,
        asked,
        retried,
        queued,
        handed,
        held,
        live,
        retrying,
        tuple(sorted((getattr(snapshot, "work_reviews", None) or {}).get(ref.work_id, {}).items())),
        # A restart nudge its chat registered, while it holds the Work (#5495).
        _restart_nudged(snapshot, owner[0]) if owner else None,
        _handed_over(app, ref.work_id),
        # Who tests it (#5109): a hand-over or take-back moves only a stored comment, or the
        # manifest's marker.
        _tester(app, ref),
        _design_reviews(app, snapshot).get(f"{ref.repository}#{ref.number}".lower()),
    )


def _restart_nudged(snapshot: Any, chat: str) -> datetime | None:
    """When ``chat`` registered the restart nudge that still holds its Work, else None (#5495).

    A chat waiting for the runtime restart itself registers a restart nudge (the waits guide);
    the runtime consumes the registry as it starts and wakes the chat. Until then, and for at
    most ``RESTART_NUDGE_HOLD``, that is the Work's next step. Read with the pass.
    """
    at = (getattr(snapshot, "restart_nudges", None) or {}).get(chat)
    if at is None:
        return None
    return at if datetime.now(UTC) < at + RESTART_NUDGE_HOLD else None


def _design_reviews(app: Any, snapshot: Any) -> dict[str, datetime]:
    """Issue to latest design wait start, shared by both card comparisons and status."""

    def read() -> dict[str, datetime]:
        evidence = getattr(snapshot, "designs", None) or design_waits.read(app)
        state = getattr(snapshot, "state", None)
        # The pass's own presentation, built once (``gather_pass``): a fresh one walks every
        # session, costly at thousands of them (#4756 review).
        presentation = getattr(snapshot, "presentation", None)

        def alive(token: str) -> bool | None:
            finder = getattr(state, "session_key_for_token", None)
            key = finder(token) if finder is not None else None
            session = state.sessions.get(key) if key else None
            if session is None:
                return None
            shown = presentation if presentation is not None else state.session_presentation()
            return bool(shown.display(session).thinking)

        found = design_waits.waits(evidence, time.time(), alive)
        if "*" in evidence.unknown:
            _degraded("design_reviews")
        return found

    return _per_pass(("design_reviews", id(snapshot)), read)


def own_rows(app, rows: list[FrontRow], theirs: set[str]) -> list[FrontRow]:
    """The rows this deck's own sections keep: none Other decks lists, and of a Work whose
    issue was handed over only a turn or a question still live here (#4450). Resting, finished
    or closed it is the other deck's, and Other decks drops it once its issue closes there."""
    from ..work_derived import HANDED_OVER_SHOWN

    def shown(row: FrontRow) -> bool:
        if row.card.work_id in theirs:
            return False
        if not _handed_over(app, row.card.work_id):
            return True
        derived = row.card.derived
        return derived is not None and derived.kind in HANDED_OVER_SHOWN

    return [row for row in rows if shown(row)]


def _handed_over(app: Any, work_id: str) -> bool:
    """Whether the router handed this Work's issue to another deck and stopped its agent
    (#3731): its ending is then nobody's next step here (#4450)."""
    from ..work_router import HANDED_OVER

    handed = getattr(getattr(app.state, "work_router", None), "handed_over", None)
    if handed is None:
        return False
    return _per_pass(("handed_over", work_id), lambda: f"{HANDED_OVER}{work_id}" in handed)


def _reads_closed(card: WorkCard) -> bool:
    """D7 rule 5, "Issue closed — finish it?": the issue closed and nobody signed it off yet.

    Once a person finished it (the sign-off cleared ``awaiting_finish``), never back to a
    finish question the Finish route would refuse (D15).
    """
    return card.awaiting_finish


def _still_finished(app: Any, work_id: str, card: WorkCard, session: Any) -> bool:
    """Finished: its issue closed, a person signed it off, and nothing is left open (D15).

    With every pull request settled it stays finished whatever its chat says later (#2944):
    a restart notice, the hand-over notice or a reply to a follow-up ends a turn too, and
    none of those is work. Only a running turn, or a question asked since the finish
    (#5040), shows over it.

    With a pull request still open, a turn that ended after the sign-off reads through D7
    again, so it shows what became of that pull request. The press time is the sign-off
    record's (#2510); a Work finished before sign-offs were recorded is measured from its
    issue's closing.
    """
    if card.finished_at is None or card.awaiting_finish:
        return False
    if all(output.settled for output in card.outputs):
        return True
    return not _moved_since_finish(app, work_id, card, session)


def _finish_time(app: Any, work_id: str, card: WorkCard) -> datetime | None:
    """When the person finished the Work: the sign-off record's press (#2510), else the
    issue's closing; None for a Work never finished."""
    control = getattr(app.state, "control_db", None)
    signed = None
    if control is not None:
        signed = (control.work_signoffs().get(work_id) or (None, None))[1]
    since = signed or card.finished_at
    return _aware(since) if since is not None else None


def _moved_since_finish(app: Any, work_id: str, card: WorkCard, session: Any) -> bool:
    """Whether the chat's last message is newer than the person's finish of the Work.

    A chat with no stamp, or a Work with no finish time, has not moved since.
    """
    since = _finish_time(app, work_id, card)
    ended = getattr(session, "last_message_at", None) if session is not None else None
    if ended is None or since is None:
        return False
    return _aware(ended) > since


def _asked_since_finish(
    app: Any, work_id: str, card: WorkCard, session: Any, asked_at: float
) -> bool:
    """Whether a finished Work's open question was asked after the person finished it
    (#5040). The runtime keeps an unanswered box for good, so one left open at the finish
    is no new question, whatever the chat said since.

    ``asked_at`` is the box's own ask time from the runtime. A runtime that does not say
    leaves the chat's last message to judge by: a box asked since came with a newer one.
    Unknown either way, it is a question, as before.
    """
    since = _finish_time(app, work_id, card)
    if since is None:
        return True
    if asked_at > 0:
        return datetime.fromtimestamp(asked_at, UTC) > since
    ended = getattr(session, "last_message_at", None) if session is not None else None
    return ended is None or _aware(ended) > since


def derived_for(
    app: Any, snapshot: Any, ref: WorkRef, card: WorkCard, jobs: Sequence[Any] = ()
) -> Any:
    """The derived status of a Work the deck runs itself, or ``None`` (#2895 step 3, D7).

    Only a Work in a repository a poller manifest declares. Read from the owning chat (its
    question box, turn, stall, failure and last text), its wake-ons, the open review chats and
    the card's own facts; nothing is stored.
    """
    from ..work_derived import QUESTION, DerivedInputs, derived_status
    from ..work_router import owner_of_issue

    if not _switched(app, ref.repository):
        (getattr(app.state, "work_ended_seen", None) or {}).pop(ref.work_id, None)
        return None
    state = snapshot.state
    projection = getattr(snapshot, "projection", None)
    owner = owner_of_issue(state, ref.repository, ref.number, projection=projection)
    # The issue closed with nothing left open, and its chat is in other Works too (#3964): the
    # chat went on to one of those, so its turn, question or stop is not this Work's. One chat
    # asked for v2 and v3 after v1 merged showed "Working" on all three cards.
    moved_on = False
    if owner is not None and card.finished_at is not None:
        if not any(output.is_open for output in card.outputs):
            works_for = getattr(projection or state.work_projection(), "works_for_chat", None)
            moved_on = works_for is not None and len(works_for(owner[0])) > 1
    session = None
    if owner is not None and not moved_on:
        chat = state.chat_by_id(owner[0])
        session = state.current_session_for_chat(chat) if chat is not None else None
        session = session or state.sessions.get(owner[0])
    question = ""
    question_ids: tuple[str, ...] = ()  # the box's questions, each by its own id (#5341)
    asked_at = 0.0
    assistant = getattr(app.state, "assistant", None)
    accounts = getattr(assistant, "accounts", None)
    if session is not None and accounts is not None:
        from ..providers import pending_interaction_for

        pending = pending_interaction_for(session, accounts)
        if pending is not None and pending.kind in _QUESTION_INTERACTIONS:
            asked = next((q.prompt for q in pending.questions if q.prompt.strip()), "")
            question = (asked or pending.message or pending.title or "a question").strip()
            question_ids = box_question_ids(getattr(session, "key", "") or owner[0], pending)
            asked_at = getattr(pending, "asked_at", 0.0) or 0.0
        elif pending is not None:
            # A permission the provider asks for even under bypass (``rm -rf *``, say) holds
            # the turn as surely as a question: it read as an ending and was filed as a bug
            # (#3138). Its title ("Allow Bash?") is the line; its message is the command.
            question = (pending.title or pending.message or "approve the agent's request").strip()
            question_ids = box_question_ids(getattr(session, "key", "") or owner[0], pending)
    # A turn or a helper agent, not a background command left running after the turn ended
    # (#683, #2783): the Work overview's own ``_leg_working``, plus a stalled turn, exactly as
    # the release's ``work_busy`` reads it. Only a live worker is ever marked stalled: the
    # provider sets the flag from the worker's real liveness (#2956).
    from ..work_overview import _leg_working

    stalled = bool(session is not None and session.stalled)
    running = bool(
        session is not None
        and (_leg_working(session, getattr(snapshot, "presentation", None)) or stalled)
    )
    # D7 rule 6, "no verdict at its head", and every other review line, read from each open
    # pull request's review history at the head the card holds (#3956): the newest event wins,
    # so a pass recorded a moment before its chat closes is answered, and a review asked for
    # again replaces an escalation. A ready pull request is in review while an ask or a review
    # chat about its head is newer than any verdict there; that chat's own live facts come
    # from the chat board by its number, and a chat the board saw close with no verdict ended
    # that review.
    chats = getattr(snapshot, "review_chats", None) or {}
    answers: list[tuple[Any, review_history.HeadReview]] = []
    review: Any = None
    from .. import final_review

    finals = []
    review_rev = review_reason = ""
    shared = (getattr(snapshot, "work_reviews", None) or {}).get(card.work_id)
    if shared and shared["began"] != (
        card.round_started_at.timestamp() if card.round_started_at else 0
    ):
        shared = None
    changed = len(card.outputs) > 1
    if shared:
        inputs = work_review.stored_inputs(shared)
        current = {f"{o.repository}#{o.number}".lower(): o for o in card.outputs}
        heads = work_review.head_identity({
            p: dict(state=o.state.upper(), head=o.head) for p,o in current.items()
        })
        changed = shared.get("stale") or set(inputs) != set(current)
        if not changed:
            for pull, output in current.items():
                item = inputs[pull]
                if output.settled:
                    continue
                if (
                    not output.is_open
                    or output.draft
                    or item.get("head") != output.head
                    or item["state"] != "OPEN"
                ):
                    changed = True
                    break
                if shared["verdict"] == "pass":
                    events = snapshot.review_events.get(pull, ())
                    verdict = review_history.standing_verdict(
                        review_history.at_head(events, output.head)
                    )
                    if (
                        not review_history.passed(verdict)
                        or verdict.data.get("request") != shared["token"]
                    ):
                        changed = True
                        break
    escalated: Any = None
    unstarted: tuple[int, str] | None = None
    for output in card.outputs:
        if output.settled:
            continue
        if not review_rev and (shared or len(card.outputs) == 1):
            pull = f"{output.repository}#{output.number}".lower()
            began = card.round_started_at
            events = (
                getattr(snapshot, "limit_events", None)
                or getattr(snapshot, "review_events", None)
                or {}
            ).get(pull, ())
            limit = work_review.owner_limit(shared, heads) if shared else review_limit.decision(
                events, began.timestamp() if began else 0
            )
            # The owner's revision follows the live heads, the final review the stored request.
            asked = work_review.decision(shared) if shared else limit
            candidate = final_review.current(events, asked)
            if limit.stopped and candidate.get("work") == ref.work_id and not candidate["grant"]:
                if (
                    candidate["source"] != final_review.identity(events, asked)
                    or output.draft
                    or candidate.get("head", output.head) != output.head
                ):
                    candidate = dict(candidate, offer="", status="Updating final review")
                finals.append(candidate)
            elif limit.stopped:
                review_rev = f"{pull}|{limit.revision}"
                reason = (
                    # No decision of the deck's covers these (#5670).
                    "its review history is lost; open a new pull request or merge on GitHub"
                    if limit.kind == "unknown"
                    or (shared and {
                        f"{o.repository}#{o.number}".lower()
                        for o in card.outputs
                        if o.is_open
                    } & set(shared.get("lost") or ()))
                    else "it changed after its last review; open a new pull request or merge on"
                    " GitHub"
                    if not shared and output.head and output.head != limit.head
                    else (
                        review_history.first_finding(limit.findings) or "waiting for your decision"
                    )
                )
                review_reason = reason[:180] if shared else f"{pull} · {reason[:180]}"
        found, lag = _head_review(snapshot, output)
        if changed or (shared and found.passed and shared["verdict"] != "pass"):
            found = review_history.HeadReview(
                review_since=found.review_since, review_chat=found.review_chat
            )
        if not lag:
            answers.append((output, found))
        if output.draft:
            continue
        if (
            escalated is None
            and found.verdict == review_history.ESCALATED
            and found.review_since is None
        ):
            escalated = (output, found)
        if unstarted is None and found.unstarted:
            unstarted = (output.number, output.head)
        number = _chat_number(found.review_chat)
        if review is None and found.review_since is not None:
            live = chats.get(number) if number is not None else None
            if number is None or number not in chats or live is not None:
                review = (output.number, found, number, live)
    # Every open pull request reviewed and tested, a person's Merge all that is missing: the
    # release's own answer, at the heads it was given for (#2960).
    ready = None if changed else _ready_for_merge(app, ref.work_id, card.outputs)
    if ready is not None and not any(output is ready and found.passed for output, found in answers):
        # The release's Ready predates a review asked for since: its pass no longer stands
        # (``standing_verdict``), so the Work is not Ready, whatever that review became.
        ready = None
    final_clear = not card.epic_release and _final_clear(finals, card.outputs)
    if final_clear:
        # Nothing is left to review here: Merge is all that is missing (#5738).
        ready = next(output for output in card.outputs if not output.settled)
        review = escalated = unstarted = None
    passed = next(
        (
            found
            for output, found in answers
            # A final offer's fixes had no review, whatever pass stands at that head (#5738).
            if output is ready and found.passed and not final_clear
        ),
        None,
    )
    ready_reviewed_at = _stamp(passed.verdict_at) if passed is not None else None
    # Handed to a person for testing (#5109): read while a pull request is open, so a question
    # or the tester's fix still holds back Merge when ready.
    tester = (
        _tester(app, ref) if any(output.is_open for output in card.outputs) else None
    )
    ready_review_chat = passed.verdict_chat if passed is not None else ""
    # Its place in the deck's merge queue (#3022): the open pull request nearest the front.
    queue_place, queued = None, None
    for place in sorted(_queue_places(app, ref.work_id), key=lambda row: row[1]):
        queued = next(
            (
                output
                for output in card.outputs
                if not output.settled
                and f"{output.repository}#{output.number}".lower() == place[0]
            ),
            None,
        )
        if queued is not None:
            queue_place = place
            break
    endings = getattr(app.state, "work_endings", None)
    nudged_at, nudged_for = endings.get(ref.work_id) if endings is not None else (None, None)
    waits: list[tuple[str, datetime | None]] = []
    registry = getattr(getattr(app.state, "wake_on", None), "registry", None)
    # A wait on the Work's own pull request merging is the Merge a Ready line asks for, so a
    # ready Work drops it rather than reading "Waiting on pull request …" (#3003). A wait on
    # anything else (a render, CI elsewhere) still comes first.
    # Any other wait on its own pull request says what that pull request waits for (#3097).
    # A CI wait on the head of a pull request the Ready covers is met by the same Ready: the release
    # calls that head tested (#3863: a duplicate drone wait, left open after CI went green,
    # read "Waiting" over Ready for merge).
    own_pulls = {(o.repository.casefold(), o.number) for o in card.outputs}
    # A pull request turned back to draft waits on no checklist (#5184): ``pre-review-done``
    # refuses a draft, and marking it ready again sends a new checklist.
    # A closed draft is no draft here: its hold stays as before.
    own_drafts = {
        (o.repository.casefold(), o.number) for o in card.outputs if o.draft and o.is_open
    }
    own_heads = {
        (o.repository.casefold(), o.head.lower())
        for o in card.outputs
        if not o.settled and not o.draft and o.head
    }
    pr_waits: list[tuple[str, datetime | None]] = []
    # When each of ``waits`` began, where known (#4562): a wait begun after a person's
    # message shows over a request to try the change; an older one does not.
    wait_starts: list[datetime] = []
    if registry is not None and owner is not None:
        # A chat that moved on to another Work (#3964) waits for that Work: only a wait that
        # names this Work's own pull request or head is still this Work's.
        all_heads = {
            (o.repository.casefold(), o.head.lower()) for o in card.outputs if o.head
        }
        # A wait tied to another Work is that Work's (#4272 review); one the deck cannot tie
        # to a single Work still reads on each, though it keeps none current.
        chat_waits = list(registry.for_chat(owner[0]))
        works_of = (
            _direct_works(projection or state.work_projection(), {owner[0]}) if chat_waits else {}
        )
        for wait in chat_waits:
            if wait.kind == KIND_WATCH:
                continue  # run by the deck after the Work finished: no step of it (#4466)
            if wait.kind == KIND_NEEDS_YOU:
                # About every Work, not this one, and it never ends (#4820): no step of it,
                # as ``waiting_work_ids`` already reads it.
                continue
            waited = wait_works(state, wait, works_of.get(owner[0], ()))
            if waited and ref.work_id not in waited:
                continue
            own = (
                wait.kind == KIND_PULL_REQUEST
                and (wait.repository.casefold(), wait.number) in own_pulls
            )
            if moved_on and not (
                (
                    wait.kind in {KIND_PULL_REQUEST, KIND_REVIEW}
                    and (wait.repository.casefold(), wait.number) in own_pulls
                )
                or _waits_on_own_head(wait, all_heads)
            ):
                continue
            if ready is not None and (own or _waits_on_own_head(wait, own_heads)):
                continue
            if (
                wait.kind in {KIND_PULL_REQUEST, KIND_REVIEW}
                and (wait.repository.casefold(), wait.number) in own_pulls
                and (wait.repository.casefold(), wait.number) not in own_drafts
                and _held_for_agent(app, wait.repository, wait.number)
            ):
                # Its review waits on the agent's own ``pre-review-done`` (#4575): nothing
                # moves that pull request until the agent acts, so a wait on its merge is no
                # next step. The Work reads as ended and its agent is asked within minutes,
                # where this wait read "Waiting" for three hours, then Needs retry.
                continue
            until = datetime.fromtimestamp(wait.deadline, UTC) if wait.deadline else None
            words = _wait_words(wait, own_pulls)
            if wait.kind == KIND_REVIEW:
                # The head its page shows, so an older head's blocker is not named.
                head = next(
                    (
                        o.head
                        for o in card.outputs
                        if (o.repository.casefold(), o.number)
                        == (wait.repository.casefold(), wait.number)
                        and o.head
                    ),
                    "",
                )
                words += _review_hold_words(app, wait.repository, wait.number, head)
            (pr_waits if own else waits).append((words, until))
            registered = getattr(wait, "registered_at", 0.0)
            if not own and registered:
                wait_starts.append(datetime.fromtimestamp(registered, UTC))
    verification = card.verification
    if verification is not None and getattr(verification, "status", "") in {"queued", "running"}:
        waits.append(("its tests", None))
    elif any(_open_deck_verification(job, ref.work_id) for job in jobs):
        # A deck-run Work has no Run, so its verification job never becomes the card's
        # ``verification`` (``run_verifications`` reads Run jobs only), and the agentdeck#2974
        # run read as an ending without a next step while it ran (#2965).
        waits.append(("its tests", None))
    if waits and waits[-1][0] == "its tests":
        # Its tests began when this Work's open verification job was queued (#4562 helper
        # checks): a run started after a person's message is the work that message asked for.
        wait_starts.extend(_verification_starts(jobs, ref.work_id, verification))
    designing = _design_reviews(app, snapshot).get(f"{ref.repository}#{ref.number}".lower())
    if designing is not None:
        # The design review the agent asked for (#4756): its verdict comes to the chat as a
        # message, so a turn that ends on the request has its next step. #4752 was asked for
        # one while its reviewer read the design.
        waits.append(("its design review", None))
        wait_starts.append(designing)
    # The chat waits for the runtime restart itself (#5495): the restart's own nudge wakes it.
    # #5483 was asked for a next step three minutes after it registered one. Its own rule reads
    # it after every hold, and it is no wait start: it supersedes no person's try (review).
    nudged = _restart_nudged(snapshot, owner[0]) if owner is not None and not moved_on else None
    waits.extend((job.label, None) for job in card.jobs)
    for job in card.jobs:
        begun = getattr(job, "queued", None) or job.since
        if begun is not None:
            wait_starts.append(_aware(begun))
    # A command the turn left running in the background wakes the chat when it exits (#3405):
    # the agent's own way to wait on a sweep or a build. Not work (#2783), but its next step,
    # held for ``BACKGROUND_HOLD`` (#2890): Claude stops a background command by then.
    from ..models import BACKGROUND_TASK_ACTIVITY

    ended_at = getattr(session, "last_message_at", None) if session is not None else None
    if (
        session is not None
        and ended_at is not None
        and getattr(session, "thinking", False)
        and getattr(session, "activity", None) == BACKGROUND_TASK_ACTIVITY
    ):
        hold = _aware(ended_at) + BACKGROUND_HOLD
        if datetime.now(UTC) < hold:
            waits.append(("its background command", hold))
            wait_starts.append(_aware(ended_at))
    # A message handed to the chat after its turn ended, a fired wake-on's among them: the
    # turn it starts is the Work's next step until it shows as running (#3084).
    from ..work_derived import HANDOFF_GRACE
    from ..work_endings import NUDGE_PREFIX

    handoffs = getattr(snapshot, "message_handoffs", None) or {}
    handed, handed_until = False, None
    if owner is not None and not moved_on and owner[0] in handoffs:
        handed_at = handoffs[owner[0]]
        # Or the handed message landing as the chat's last (#5000): its transcript stamp is
        # its landing, seconds after the handoff, and no turn has moved on it yet.
        if (
            ended_at is None
            or handed_at > _aware(ended_at)
            or (_landed_unanswered(session) and not getattr(session, "turn_cut_off", False))
        ):
            handed, handed_until = True, handed_at + HANDOFF_GRACE
    # The latest thing the agent said in this turn, else what the provider says it does
    # (#2944): "Using tools" alone says nothing, and is dropped.
    progress = ""
    if session is not None:
        spoke = getattr(session, "last_role", "") == "agent" and session.last_text
        progress = str(session.last_text if spoke else getattr(session, "activity", "") or "")
    # The pull request a Stopped line names: the open one, else the newest that landed.
    named = [o for o in card.outputs if not o.settled] or list(card.outputs)
    pr = named[-1] if named else None
    chat_path = getattr(state, "chat_path_for_session", None)
    chat_href = ""
    if session is not None and chat_path is not None:
        try:
            chat_href = str(chat_path(session.key) or "")
        except Exception:  # noqa: BLE001 -- the line stands without a link
            chat_href = ""
    pressed_at = None if pr_waits else _deck_merges(app, ref.work_id, card.outputs)
    if pressed_at is not None:
        # The deck's own wait for the merge a person pressed (#4753), bounded like the
        # agent's: quiet for ``PR_STALE`` since the press, it reads as stuck.
        pr_waits.append(("its pull request", None))
    pr_hold = _pr_hold(app, ref.work_id, answers) if pr_waits else _PrHold()
    moved = [
        _aware(at)
        for at in (ended_at, pr_hold.since, pr_hold.findings_at, pr_hold.passed_at, pressed_at)
        if at is not None
    ]
    # The chat marked itself waiting for a person and ended its turn (#3106): the Mac runner's
    # wrapper does, for a command only the boss's tap runs. That is its next step. The mark
    # expires with the next user turn; one with a detail is the runtime's own (the loop guard).
    waiting_on_you, approval_href = "", ""
    attention_for = getattr(state, "attention_report_for", None)
    report = attention_for(session.key) if session is not None and attention_for else None
    if (
        report is not None
        and report.state == "waiting"
        and not report.detail
        and not running
        and getattr(session, "last_role", "") == "agent"
    ):
        from ..mac_runner import approval_link

        waiting_on_you = str(session.last_text or "").strip() or "the agent is waiting for you"
        approval_href = approval_link(waiting_on_you)
    elif (
        report is None
        and session is not None
        and not running
        and getattr(session, "last_role", "") == "agent"
    ):
        # The mark expires with the next user turn, and a deck notice (a deploy wake-on, the
        # ask for a next step) is one (#5155). A reply that still links a Mac command whose
        # outcome never came back still waits on the boss's tap, mark or not.
        from ..mac_runner import awaited_run_link

        text = str(session.last_text or "").strip()
        approval_href = awaited_run_link(
            text, getattr(app.state, "control_db", None), int(getattr(state, "mac_waiting", 0) or 0)
        )
        if approval_href:
            waiting_on_you = text
    # A turn that failed on a full account or a lost connection, with the deck's own retry
    # scheduled for the reset (#3305): that retry continues it, so it is a wait, not a death.
    retry_at = getattr(session, "automatic_retry_at", None) if session is not None else None
    retry_cancelled = False
    if retry_at is not None and quota_retry_message_id(session) not in (
        getattr(snapshot, "pending_message_ids", None) or ()
    ):
        retry_at = None
        retry_cancelled = quota_retry_message_id(session) in (
            getattr(snapshot, "cancelled_retry_ids", None) or ()
        )
    # A turn the CLI failed at once because the account's sign-in expired (#3354): the deck
    # did nothing wrong, and only a person's sign-in brings the account back.
    login_expired = ""
    if (
        session is not None
        and session.turn_failed
        and getattr(session, "last_role", "") == "agent"
        and looks_like_auth_failure(session.last_text)
    ):
        account = str(getattr(session, "account_key", "") or "")
        login_expired = account.partition(":")[2] or account or "chat's"
    # A turn Codex refused because the account cannot use the chat's model (#5358): every
    # turn fails the same way, so only a person starting it on another model helps.
    model_refused = (
        str(getattr(session, "turn_refusal", "") or "")
        if session is not None and session.turn_failed and not running
        else ""
    )
    cut_off = bool(session is not None and getattr(session, "turn_cut_off", False) and not running)
    cut_off_at = getattr(session, "turn_cut_off_at", None) if cut_off else None
    pr_open = any(output.is_open for output in card.outputs)
    # Merged and nothing open (#3578): the live check is due whether or not the issue closed.
    merged = not pr_open and any(output.state == "merged" for output in card.outputs)
    live = (
        _live_state(app, ref.work_id, card.round_started_at)
        if card.awaiting_finish or merged or card.release_wait or card.finish_held
        else _LiveState()
    )
    live_superseded = _try_superseded(state, projection, ref, owner, live, wait_starts)
    spec = _posted_spec(app, ref, card, owner[0] if owner is not None else "")
    live_review = review[3] if review is not None else None
    review_since = _stamp(review[1].review_since) if review is not None else None
    unseen = review is not None and live_review is None and review_since is not None
    stuck_at = live_review.stuck_at if live_review is not None else None
    if unseen and review_since is not None:
        stuck_at = review_since + UNSEEN_REVIEW_GRACE
    finished = _still_finished(app, ref.work_id, card, session)
    if finished and question and not _asked_since_finish(
        app, ref.work_id, card, session, asked_at
    ):
        # A box left open when the person finished the Work is not a new question (#5040):
        # the runtime keeps an unanswered box for good, and reading it flipped a finished
        # Work to Needs answer, and told its epic's chat, each time the chat was read again.
        question = ""
        question_ids = ()
    inputs = DerivedInputs(
        question=question,
        running=running,
        stalled=stalled,
        progress=progress,
        handed=handed,
        handed_until=handed_until,
        last_progress=getattr(session, "last_progress", None) if session is not None else None,
        died=bool(session is not None and session.turn_failed and not running),
        died_at=getattr(session, "last_message_at", None) if session is not None else None,
        retry_at=retry_at,
        login_expired=login_expired,
        model_refused=model_refused,
        retry_cancelled=retry_cancelled,
        memory_stopped=stopped_by_memory(session) and not running,
        memory_wake=memory_wake_pending(
            session, getattr(snapshot, "pending_message_ids", None) or ()
        ),
        # A turn a runtime death cut off is not an ending (#3008): asking it for a next step
        # raced the runtime's own revival and read its lost question as none.
        cut_off=cut_off,
        cut_off_at=cut_off_at,
        reviving=bool(cut_off and getattr(session, "revival_due", False)),
        waiting_on_you=waiting_on_you,
        approval_href=approval_href,
        closed=_reads_closed(card),
        pr_open=pr_open,
        merged=merged,
        live_pending=live.pending,
        live_result=live.result,
        live_line=live.line,
        live_superseded=live_superseded,
        release_wait=card.release_wait,
        # A person finished it (D15): it stays finished until a message wakes its chat.
        finished=finished,
        review_pr=review[0] if review is not None else None,
        review_unstarted=unstarted,
        review_since=review_since,
        review_active=live_review.active_at if live_review is not None else review_since,
        review_stuck_at=stuck_at,
        review_chat=review[2] if review is not None else None,
        review_held=bool(live_review is not None and live_review.held),
        review_held_why=live_review.held_why if live_review is not None else "",
        review_stopped_by_ours=bool(live_review is not None and live_review.stopped_by_ours),
        review_reopen_until=live_review.reopen_until if live_review is not None else None,
        review_start_failed=live_review.start_failed if live_review is not None else "",
        review_retried=unseen
        or bool(
            review is not None
            and review[2] is not None
            and (
                (live_review is not None and live_review.stopped_by_ours)
                or (endings is not None and endings.review_started(review[2]))
            )
        ),
        final_reviews=tuple(finals),
        final_clear=final_clear,
        review_rev=review_rev,
        shared_review=bool(shared and review_rev),
        review_reason=review_reason,
        escalated_pr=escalated[0].number if escalated is not None else None,
        escalated_at=_stamp(escalated[1].verdict_at) if escalated is not None else None,
        escalated_chat=escalated[1].verdict_chat if escalated is not None else "",
        escalated_url=escalated[1].verdict_url if escalated is not None else "",
        waits=tuple(waits),
        pr_waits=tuple(pr_waits),
        restart_until=nudged + RESTART_NUDGE_HOLD if nudged is not None else None,
        pr_hold=pr_hold.words,
        pr_hold_person=pr_hold.person,
        pr_findings_at=pr_hold.findings_at,
        pr_findings_told=pr_hold.findings_told,
        pr_unreviewed=pr_hold.unreviewed,
        pr_quiet_since=max(moved, default=None),
        last_text=(
            str(session.last_text or "")
            if session is not None and getattr(session, "last_role", "") == "agent"
            else ""
        ),
        ended_at=ended_at,
        ready_pr=ready.number if ready is not None else None,
        ready_reviewed_at=ready_reviewed_at,
        ready_review_chat=ready_review_chat,
        tester=tester[0] if tester is not None else "",
        tester_since=tester[1] if tester is not None else None,
        queue_pr=queued.number if queued is not None else None,
        queue_place=queue_place[1] if queue_place else 0,
        queue_size=queue_place[2] if queue_place else 0,
        queue_round=queue_place[3] if queue_place else 0,
        nudged_at=nudged_at,
        nudged_for=nudged_for,
        unanswered=_landed_unanswered(session) and str(
            getattr(session, "last_prompt", "") or ""
        ).startswith(NUDGE_PREFIX),
        asks=endings is not None,
        pr=pr.number if pr is not None else None,
        chat_href=chat_href,
        scheduled=card.scheduled,
        parked=card.parked_label,
        handed_over=_handed_over(app, ref.work_id),
        spec_posted_at=spec[0] if spec is not None else None,
        spec_url=spec[1] if spec is not None else "",
        spec_rev=spec[2] if spec is not None else "",
        spec_note=spec[3] if spec is not None else "",
    )
    now = datetime.now(UTC)
    status = derived_status(inputs, now=now)
    if status.kind == QUESTION and question_ids:
        status = replace(status, question_ids=question_ids)
    if status is not None and owner is not None:
        status = replace(status, owner=owner[0])
    return _settle_ending(app, ref.work_id, status, now)


def _settle_ending(app: Any, work_id: str, status: Any, now: datetime) -> Any:
    """Give an ended Work its time to settle from when it was first seen ended (#4753).

    The deck asks ``ENDING_SETTLE`` after a turn ends with no next step. Counted from the
    turn's end, that time was long past for a Work that rested until now (Ready for merge
    until its Merge was pressed, In review until its pass), so it was asked at once, seconds
    before the deck's own next message: 47 of 77 such requests in a week followed a Merge
    press. The status's deadline is that time, so the Work refresher wakes for it; kept in
    this process's memory, so a restart only starts the time again.
    """
    from ..work_derived import ENDED, ENDING_SETTLE

    seen = getattr(app.state, "work_ended_seen", None)
    if seen is None:
        seen = app.state.work_ended_seen = {}
    if status is None or status.kind != ENDED or status.at is None:
        seen.pop(work_id, None)
        return status
    ended, since = seen.get(work_id, (None, None))
    if ended != status.at or since is None:
        since = max(status.at, now)
        seen[work_id] = (status.at, since)
    ask_at = since + ENDING_SETTLE
    return replace(status, ask_at=ask_at, deadline=ask_at if now < ask_at else None)


def _deck_merges(app: Any, work_id: str, outputs: Sequence[Any]) -> datetime | None:
    """Since when the deck holds this Work's merge itself, else ``None`` (#4753).

    Two cases, in both of which nothing is the agent's to do, so the Work rests as if its
    agent had registered a merge wait. A person pressed Merge and the release is merging: from
    the press. Or the release waits only on GitHub's checks at a reviewed and tested head,
    pressed or not (a project that merges on its own never is): from the press, else from when
    that hold began. Not when the release says the agent owes something (no test run started,
    a press held for a CI fix, any other hold): those keep the deck's request for a next step.
    Unreadable is no, and so is a press with no time (an old record) that nothing else dates.
    """
    from ..work_release import _held_for_fix

    store = getattr(getattr(app.state, "work_release", None), "store", None)
    if store is None or not any(not o.settled and not o.draft for o in outputs):
        return None
    try:
        entry = store.get(work_id)
    except Exception:  # noqa: BLE001 -- unreadable: no wait of the deck's is assumed
        return None
    if not isinstance(entry, Mapping) or entry.get("needs_verify") or _held_for_fix(dict(entry)):
        return None
    asked, hold = entry.get("asked"), entry.get("hold")
    at = asked.get("at") if isinstance(asked, Mapping) else None
    if entry.get("waiting_checks"):
        if _epoch(at) is None and isinstance(hold, Mapping):
            at = hold.get("since")
    elif hold:
        return None
    at = _epoch(at)
    return datetime.fromtimestamp(at, UTC) if at is not None else None


def _epoch(value: object) -> float | None:
    """``value`` as a time in seconds, else ``None``: a flag is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _posted_spec(
    app: Any, ref: WorkRef, card: WorkCard, chat_id: str
) -> tuple[datetime, str, str] | None:
    """``(posted at, url, revision)`` of a spec-only Work's spec waiting for approval, else
    ``None``.

    The issue carries its project's spec-only label, no pull request is open, and the owning
    chat's newest comment on the issue (``chat_notes``, the deck's own logins) is its spec,
    marked with ``SPEC_MARKER`` as its brief says, and known to be the issue's newest comment
    (``issue_latest_comment``): verified repeat evidence is ignored (#5612). Other replies leave the
    Work to the rules below as usual (#3247). ``(posted, url, rev, note)``: ``rev`` names
    the spec an Approve spec press approves (#5383). Once an approval's message row is
    waiting, being sent, sent or maybe sent (``spec_approval.standing``), or unreadable, the
    spec still waits, so no next-step ask is sent, but ``rev`` is empty (no button) and
    ``note`` says why, with the chat to look at.
    """
    from .. import spec_approval

    if not chat_id or any(output.is_open for output in card.outputs):
        return None

    def spec_only_label() -> str:
        policy = app.state.work_release.ports.policy(ref.repository)
        return str(getattr(policy, "spec_only_label", "") or "")

    # Reading a policy stats every poller manifest (#4639). A failed read is not remembered.
    try:
        label = _per_pass(("spec_only_label", ref.repository.lower()), spec_only_label)
    except Exception:  # noqa: BLE001 -- no policy read: no spec-only label known
        return None
    if not carries_label({"labels": list(card.labels)}, label):
        return None
    try:
        note = spec_approval.posted_note(app, ref, chat_id)
    except Exception:  # noqa: BLE001 -- no reliable spec
        return None
    if note is None:
        return None
    try:
        posted = datetime.fromisoformat(note.created_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    rev = spec_approval.revision(note.comment_id, note.body)
    try:
        load = spec_approval.loader(getattr(app.state, "scheduled_messages", None))
        standing = spec_approval.standing(load, ref.work_id, rev).state
    except Exception:  # noqa: BLE001 -- unread approvals: never offer the press again
        logger.warning("spec approvals of %s unread", ref.work_id, exc_info=True)
        return _aware(posted), note.url, "", "its approvals could not be read; look at the chat"
    if standing == spec_approval.APPROVED:
        return _aware(posted), note.url, "", "approved; its agent was told to build it"
    if standing == spec_approval.UNSURE:
        return _aware(posted), note.url, "", (
            "an approval may have reached its agent; look at the chat"
        )
    return _aware(posted), note.url, rev, ""


#: A hand-over's value: a plain email, as the project's board reads it (#5109).
_TESTER_EMAIL = re.compile(r"[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.ASCII)
#: The last hand-over each Work read (#5109): a failed read keeps it rather than reading as
#: taken back, which would ask the owner to merge a Work a person is testing.
_LAST_TESTER: dict[tuple[str, int], tuple[str, datetime | None] | None] = {}
_FENCED = re.compile(r"^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?^ {0,3}\1[^\n]*$", re.MULTILINE | re.DOTALL)


def _tester(app: Any, ref: WorkRef, depth: int = 0) -> tuple[str, datetime | None] | None:
    """``_read_tester``, once per pass for each Work: the card's cache key and its status read
    the same answer."""
    return _per_pass(
        ("tester", ref.repository.lower(), ref.number), lambda: _read_tester(app, ref, depth)
    )


def _read_tester(app: Any, ref: WorkRef, depth: int = 0) -> tuple[str, datetime | None] | None:
    """``(name, since)`` of the person the Work is handed to for testing, else ``None`` (#5109).

    The project's ``[testing] marker`` names the hand-over: the deck's own account posts
    ``<!-- <marker>=<email> -->`` on a line of its own on the issue, and the newest such line
    decides, so an empty value (or anything but a plain email) takes the Work back. The same
    rule the project's board applies, read from the deck's own comments (``chat_notes``): a
    marker in a code block, a quote or a sentence is no hand-over. The name is the email's
    first word (``kuutti.x@…`` reads **Kuutti**).

    An issue with no such line of its own reads its parent's: a hand-over on an epic covers its
    sub-issues, whose pull requests are what the tester tries (issues#1787 and #1793, #5109's
    live check). The nearest issue up the chain with a line decides.
    """

    def marker_name() -> str:
        policy = app.state.work_release.ports.policy(ref.repository)
        return str(getattr(policy, "testing_marker", "") or "")

    key = (ref.repository.lower(), ref.number)
    try:
        marker = _per_pass(("testing_marker", ref.repository.lower()), marker_name)
    except Exception:  # noqa: BLE001 -- no policy read: keep the last hand-over read
        _degraded("testing_marker")
        return _LAST_TESTER.get(key)
    store = getattr(app.state, "control_db", None)
    if not marker or store is None or not hasattr(store, "issue_notes_with"):
        return None
    try:
        notes = store.issue_notes_with(ref.repository, ref.number, f"{marker}=")
    except Exception:  # noqa: BLE001 -- unreadable: keep the last hand-over, or hold Merge
        _degraded("tester_notes")
        return _LAST_TESTER.get(key, ("someone", None))
    newest = _newest_hand_over(marker, notes)
    found = _tester_of(newest)
    if newest is None and depth < work_tree.MAX_DEPTH:
        try:
            parent = _parent_issue(app, ref)
        except Exception:  # noqa: BLE001 -- unreadable: keep the last hand-over, or hold Merge
            _degraded("tester_parent")
            return _LAST_TESTER.get(key, ("someone", None))
        if parent is not None:
            found = _tester(app, parent, depth + 1)
    if len(_LAST_TESTER) > 4096:
        _LAST_TESTER.clear()
    _LAST_TESTER[key] = found
    return found


def _parent_issue(app: Any, ref: WorkRef) -> WorkRef | None:
    """The issue ``ref``'s cached record names as its parent, else ``None``; no GitHub call."""
    cached = getattr(getattr(app.state, "issues", None), "cached_issues", None)
    if cached is None:
        return None
    record = cached([(ref.repository, ref.number)]).get((ref.repository, ref.number))
    parent = work_tree.parent_ref(record)
    return parent if parent is not None and parent.work_id != ref.work_id else None


def _newest_hand_over(marker: str, notes: Sequence[Any]) -> tuple[Any, str] | None:
    """``(note, value)`` of the newest real hand-over line among ``notes`` (newest first), or
    ``None`` when none has one: the issue says nothing either way."""
    line = re.compile(rf"^<!--\s*{re.escape(marker)}=(.*?)\s*-->[ \t]*\r?$", re.MULTILINE)
    for note in notes:  # newest first
        values = line.findall(_FENCED.sub(" ", note.body))
        if values:
            return note, values[-1].strip().lower()
    return None


def _tester_of(newest: tuple[Any, str] | None) -> tuple[str, datetime | None] | None:
    """The tester a hand-over line names, as ``_tester`` reads it; ``None`` when taken back."""
    if newest is None:
        return None
    note, email = newest
    if len(email) > 254 or not _TESTER_EMAIL.fullmatch(email):
        return None
    first = re.split(r"[._+-]", email.partition("@")[0])[0]
    try:
        since = _aware(datetime.fromisoformat(note.created_at.replace("Z", "+00:00")))
    except ValueError:
        since = None
    return (first[:1].upper() + first[1:]) or email, since


@dataclass(frozen=True)
class _PrHold:
    """What a Work's own open pull request waits for, as the release last said it (#3097)."""

    words: str = ""
    person: bool = False
    since: datetime | None = None
    findings_at: datetime | None = None
    findings_told: bool = False
    passed_at: datetime | None = None
    # The release holds it on a head no review passed, and no verdict came at any open pull
    # request's head (#4579): stuck that way for hours, no review ever started.
    unreviewed: bool = False


def _pr_hold(
    app: Any, work_id: str, answers: Sequence[tuple[Any, review_history.HeadReview]]
) -> _PrHold:
    """The release's last hold of this Work, a reviewer's findings since, and its last pass.

    ``answers`` is each open pull request's review at the head the card holds (#3956). A Work
    the release has not looked at since this was recorded reads from those alone: an open
    pull request with no pass at its head is not reviewed there, which is how a lost pass
    looked (#3097).
    """
    store = getattr(getattr(app.state, "work_release", None), "store", None)
    try:
        entry = store.get(work_id) if store is not None else {}
    except Exception:  # noqa: BLE001 -- unreadable: the wait stands without its reason
        return _PrHold()
    entry = entry if isinstance(entry, Mapping) else {}
    passes = [found for _output, found in answers if found.passed]
    passed_at = max((_stamp(found.verdict_at) for found in passes), default=None)
    hold = entry.get("hold") if isinstance(entry.get("hold"), Mapping) else {}
    since = _stamp(hold.get("since"))
    words, person = str(hold.get("words") or ""), bool(hold.get("person"))
    if len(answers) > 1 and words:
        # "Its pull request" names none of several (#4089).
        pressed = "Merge pressed; " if words.startswith("Merge pressed; ") else ""
        words = pressed + hold_line(hold)
    light = _light_line(app, answers)
    if hold and light and words:
        # Beside the hold, not only in its place (#4401 review): which review a held light
        # pull request takes is what the person reads it for.
        words = f"{words}. {light}"
    if not hold and entry.get("needs_verify"):
        words = "no test run started"
    elif not hold and light:
        words = light
    elif not hold and any(
        not output.draft and output.head and not found.passed
        for output, found in answers
    ):
        words = "not reviewed at its head"
    findings = max(
        (found for _output, found in answers if found.findings_at is not None),
        key=lambda found: found.findings_at or 0.0,
        default=None,
    )
    found_at = _stamp(findings.findings_at) if findings is not None else None
    if found_at is not None and since is not None and found_at < since:
        found_at = None  # answered since: the hold moved on
    return _PrHold(
        words=words,
        person=person,
        since=since,
        findings_at=found_at,
        findings_told=bool(found_at is not None and findings.findings_told),
        passed_at=passed_at,
        unreviewed=_never_reviewed(hold, answers),
    )


def _never_reviewed(
    hold: Mapping[str, Any], answers: Sequence[tuple[Any, review_history.HeadReview]]
) -> bool:
    """The release holds the Work on one pull request with green tests and no review at its
    head, and that head has no verdict, findings or review asked (#4579)."""
    named = unreviewed_at(str(hold.get("why") or ""))
    if named is None or hold.get("green") is not True:
        return False
    ref, head = named
    return any(
        f"{output.repository}#{output.number}".lower() == ref
        and str(output.head or "").lower().startswith(head)
        and not (found.verdict or found.findings_at or found.review_since)
        for output, found in answers
    )


def _light_line(app: Any, answers: Sequence[tuple[Any, review_history.HeadReview]]) -> str:
    """The lighter-review line of an open pull request at its head (#4399), "" for none.

    Rows exist only in repositories whose manifest entry says ``light_review``, so nowhere
    else shows it. A light head has no reviewer, so "not reviewed" would mislead there.
    """
    from ..light_review import STICKY_KINDS, line_for

    db = getattr(app.state, "db", None)
    if db is None:
        return ""
    events = getattr(getattr(app.state, "app_state", None), "review_events", None)
    for output, _found in answers:
        if output.draft or not output.head:
            continue
        pull = f"{output.repository}#{output.number}".lower()
        try:
            row = db.light_review_row(pull)
        except Exception:  # noqa: BLE001 -- unread: the line stands without it
            continue
        # As ``LightReview.view`` reads it: a review asked or answered makes it full.
        reviewed = False
        if row and events is not None:
            with contextlib.suppress(Exception):
                reviewed = any(event.kind in STICKY_KINDS for event in events(pull))
        line = (
            line_for(row, output.head, reviewed, command=_light_command(app, pull)) if row else None
        )
        if line:
            return str(line["text"])
    return ""


_LIGHT_POLICIES: dict[str, Any] = {}


def _light_command(app: Any, pull: str) -> str:
    """The command a light head of ``pull`` merges on (#5068), from the manifests, re-read only
    when one moves; ``bin/test.sh`` when they cannot be read."""
    import shlex

    from ..work_release import LIGHT_SCRIPT, Policies

    repository = pull.partition("#")[0]
    try:
        root = str(app.state.config.poller.root)
        policies = _LIGHT_POLICIES.get(root)
        if policies is None:
            policies = _LIGHT_POLICIES[root] = Policies(root)
        command = policies(repository).light_command(repository)
    except Exception:  # noqa: BLE001 -- unread: the default command names it
        command = LIGHT_SCRIPT
    return shlex.join(command)


def _stamp(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(value), UTC) if value else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _landed_unanswered(session: Any) -> bool:
    """The chat's last message is a user's, and no turn moved since it landed (#5000): no
    reply, no tool call, no reasoning (``last_progress``, which a text-less turn moves too)."""
    if session is None or getattr(session, "last_role", "") != "user":
        return False
    landed = getattr(session, "last_message_at", None)
    if landed is None:
        return False
    moved = getattr(session, "last_progress", None)
    return moved is None or _aware(moved) <= _aware(landed)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _open_deck_verification(job: Any, work_id: str) -> bool:
    """A queued or running verification job for this Work that no Run owns (#2965)."""
    return (
        isinstance(job, Mapping)
        and job.get("purpose") == "verification"
        and str(job.get("work_id") or "").casefold() == work_id.casefold()
        and not job.get("run_id")
        and job.get("state") in {"queued", "running"}
    )


def _verification_starts(jobs: Sequence[Any], work_id: str, verification: Any) -> list[datetime]:
    """When each of this Work's open verification jobs was queued (#4562).

    A Run's job is the card's ``verification``, named by its id; a deck-run Work's has none
    and is this Work's open verification job in the queue (``_open_deck_verification``).
    """
    run_job = str(getattr(verification, "job_id", "") or "")
    starts = []
    for job in jobs:
        if not isinstance(job, Mapping):
            continue
        ours = (run_job and str(job.get("id") or "") == run_job) or _open_deck_verification(
            job, work_id
        )
        stamp = job.get("submitted_at")
        if ours and isinstance(stamp, (int, float)) and stamp > 0:
            starts.append(datetime.fromtimestamp(float(stamp), UTC))
    return starts


def _waits_on_own_head(wait: Any, own_heads: set[tuple[str, str]]) -> bool:
    """Whether ``wait`` is a CI wait on the head of a pull request a Ready covers."""
    sha = str(wait.sha or "").lower()
    return (
        wait.kind == KIND_COMMIT
        and len(sha) >= 7
        and any(
            repository == wait.repository.casefold() and head.startswith(sha)
            for repository, head in own_heads
        )
    )


def _wait_words(wait: Any, own_pulls: set[tuple[str, int]]) -> str:
    """What a Work's line says it waits on, never naming a pull request (#3720)."""
    if wait.kind not in {KIND_PULL_REQUEST, KIND_REVIEW}:
        return wait.target
    own = (wait.repository.casefold(), wait.number) in own_pulls
    what = "its pull request" if own else "another pull request"
    return what if wait.kind == KIND_PULL_REQUEST else f"the review of {what}"


def _queue_places(app: Any, work_id: str) -> list[tuple[str, int, int, int]]:
    """``(pull, place, size, rounds)`` per pull request of this Work in a merge queue (#3022)."""
    store = getattr(getattr(app.state, "work_release", None), "store", None)
    if store is None:
        return []
    try:
        return sorted(store.place(work_id))
    except Exception:  # noqa: BLE001 -- unreadable: in no queue
        return []


def _shown_pulls(card: Any) -> list[tuple[str, str, bool]]:
    """The Work's pull requests as its page shows them, ``(ref, state, draft)``, for the
    release's Merge reads (#4172 review): the web cannot ask the services process for them."""
    return [
        (f"{output.repository}#{output.number}".lower(), output.state, output.draft)
        for output in card.outputs
    ]


def _release_read(release: Any, name: str, work_id: str, *args: Any) -> str:
    """One of the release's words about an early Merge (#3320); "" when it has none."""
    read = getattr(release, name, None)
    try:
        return str(read(work_id, *args) or "") if read is not None else ""
    except Exception:  # noqa: BLE001 -- unreadable: nothing offered
        return ""


def _shippable(snapshot: Any, card: Any) -> tuple[str, ...]:
    """The card's open pull requests whose head stands at findings or an escalation of its
    review, with no newer review running (#4212): what Ship now, fix later may ship. Also one
    whose Ship now press passed it but did not finish (#4212 review): its merge holds until a
    press finishes it. The router checks each head live again when pressed."""
    history = getattr(snapshot, "review_events", None) or {}
    state = getattr(snapshot, "state", None)
    found: list[str] = []
    split: list[tuple[str, str]] = []
    heads: set[str] = set()
    began = getattr(card, "round_started_at", None)
    since = began.timestamp() if began else 0
    for output in getattr(card, "outputs", ()):
        if not output.is_open or len(output.head or "") < 7:
            continue
        pull = f"{output.repository}#{output.number}".lower()
        events = history.get(pull, ())
        if review_history.shippable(events, output.head) is not None or _ship_unfinished(
            state, pull, _ship_head(events, output.head)
        ):
            found.append(pull)
            heads.add(output.head.lower())
        elif (
            earlier := review_history.split_head(events, output.head)
        ) and not review_limit.decision(events, since).stopped:
            # A stopped Work's newer commit is the owner's to merge on GitHub (#5670).
            split.append((pull, earlier))
    # A fix pushed on top of the findings and not yet answered: the reviewed commit may still
    # ship, in a pull request the deck opens for it (``pull@head``, #4212 review). Not once it
    # shipped, nor while that pull request is offered at it itself (a press to finish).
    found.extend(
        f"{pull}@{head}"
        for pull, head in split
        if head not in heads and not _split_shipped(state, card, head)
    )
    return tuple(found)


def _split_shipped(state: Any, card: Any, head: str) -> bool:
    """Whether this Work already shipped ``head`` in a pull request of its own (#4212).
    Unread is shipped: nothing is offered twice on a guess."""
    ref = WorkRef.from_work_id(getattr(card, "work_id", ""))
    if ref is None or state is None:
        return True
    try:
        records = state.shipped_by_work(f"{ref.repository}#{ref.number}".lower())
    except Exception:  # noqa: BLE001 - unread: not offered
        return True
    return any(record.head == head and record.shipped for record in records)


def _ship_head(events: Any, head: str) -> str:
    """The head a Ship now press passed, when ``head``'s standing verdict is that pass."""
    return review_history.ship_pass_head(events, head)


def _ship_unfinished(state: Any, pull: str, head: str) -> bool:
    """Whether the Ship now press that passed ``pull`` at ``head`` is not finished; the one
    rule the release holds the merge by (``AppState.ship_unfinished``). Unread is not."""
    if not head:
        return False
    try:
        return bool(state.ship_unfinished(pull, head))
    except Exception:  # noqa: BLE001 -- unreadable: nothing offered
        return False


def _ship_findings(
    snapshot: Any, card: Any, shippable: tuple[str, ...]
) -> tuple[tuple[str, str], ...]:
    """``(pull, first line)`` of the findings Ship now would leave, for every such pull
    request (#4212 D10 and review); a line is "" when the history kept no words."""
    history = getattr(snapshot, "review_events", None) or {}
    split = dict(entry.partition("@")[::2] for entry in shippable if "@" in entry)
    found = []
    for output in getattr(card, "outputs", ()):
        pull = f"{output.repository}#{output.number}".lower()
        if pull in shippable or pull in split:
            events = history.get(pull, ())
            head = split.get(pull) or _ship_head(events, output.head) or output.head
            text, _url = review_history.findings_text(events, head)
            found.append((pull, review_history.first_finding(text)))
    return tuple(found)


def _shipped_of(state: Any, ref: Any, card: Any = None) -> tuple[str, ...]:
    """This Work's pull requests shipped with findings left to fix in it (#4212 D12), but
    for those of an earlier round (#4585): history, never this round's status line.
    Unreadable is none."""
    try:
        records = state.shipped_by_work(f"{ref.repository}#{ref.number}")
    except Exception:  # noqa: BLE001 - the line is a note, never a reason to fail the page
        logger.warning("work page: shipped records unreadable for %s", ref.work_id, exc_info=True)
        return ()
    earlier = SimpleNamespace(
        earlier=frozenset(round_key(output) for output in getattr(card, "earlier_outputs", ()))
    )
    # One whose findings the owner left as shipped (#4797) has no fix to come.
    return tuple(
        record.pull
        for record in records
        if not work_rounds.is_earlier(record.pull, earlier)
        and record.fix != review_history.FIX_DECLINED
    )


def work_pulls(card: Any) -> list[str]:
    """``owner/repo#n`` of every pull request of the Work, this round's and earlier ones'."""
    outputs = (*getattr(card, "earlier_outputs", ()), *getattr(card, "outputs", ()))
    return list(dict.fromkeys(f"{o.repository}#{o.number}".lower() for o in outputs))


def design_verdicts(app: Any, ref: WorkRef) -> tuple[dict[str, str], dict[str, str]]:
    """The issue's design verdicts and their messages (#5049), from the deck's own record;
    none when this deck reviews no designs or the record is unreadable."""
    review = getattr(getattr(app.state, "config", None), "review", None)
    ledger = getattr(review, "ledger_path", None)
    if not ledger:
        return {}, {}
    issue = f"{ref.repository}#{ref.number}".lower()
    verdicts = design_review.Verdicts.beside(Path(ledger))
    return verdicts.of(issue), verdicts.texts(issue)


def work_review_findings(app: Any, ref: WorkRef, card: Any) -> review_findings.ReviewFindings:
    """Every review finding of the Work and what became of it (#5049): each pull request's
    kept and live history together, its Ship now records, and the design verdicts. Read from
    the deck's own database and files only; unreadable is none, never a failed page."""
    state = app.state.app_state
    try:
        # A head whose findings the owner left as shipped (#4797) has no fix to come.
        shipped = {
            (record.pull.lower(), record.head.lower(), record.fix == review_history.FIX_DECLINED)
            for record in state.shipped_by_work(f"{ref.repository}#{ref.number}")
        }
        code: list[review_findings.Finding] = []
        for pull in work_pulls(card):
            events = review_findings.merged(
                state.kept_review_events(pull), _work_history(app, state.review_events(pull))
            )
            heads = [head for name, head, left in shipped if name == pull and not left]
            kept = [head for name, head, left in shipped if name == pull and left]
            code.extend(review_findings.code_findings(pull, events, heads, kept))
        verdicts, texts = design_verdicts(app, ref)
        design = review_findings.design_findings(
            f"{ref.repository}#{ref.number}", verdicts, texts
        )
    except Exception:  # noqa: BLE001 - the section is history, never a reason to fail the page
        logger.warning("work page: review findings unreadable for %s", ref.work_id, exc_info=True)
        return review_findings.ReviewFindings()
    return review_findings.ReviewFindings(tuple(code), tuple(design))


def _release_line(app: Any, card: WorkCard) -> str:
    """Where an epic's release stands (#5269): not open yet and why, under review, ready for the
    press, or pressed. Read from the release's own row and the card, never from GitHub."""
    if not card.epic_release and not card.epic_merges:
        return ""
    entry = _release_entries(app).get(card.work_id) or {}
    number = card.work_id.rpartition("#")[2]
    why = str((entry.get(work_release.RELEASE_PREPARE) or {}).get("text") or "")
    members = (entry.get(work_release.RELEASE_SET) or {}).get("pulls") or ()
    opened = [
        output for output in card.outputs
        if output.is_open and f"{output.repository}#{output.number}".lower() in members
    ]
    # Named before the press, so a part labelled by mistake is seen in time (#5305). Not while
    # the release waits: the list is the last opened release's, and such a part may hold it now.
    left = () if why else (entry.get(work_release.RELEASE_SET) or {}).get("after") or ()
    after = work_release.after_text(left)
    if not opened:
        if why == work_release.ALREADY_RELEASED:
            return f"Release done: everything in epic/{number} is released."
        if (entry.get(work_release.RELEASE_PREPARE) or {}).get("over"):
            return f"Release done, but {why}."
        merged = {
            f"{output.repository}#{output.number}".lower()
            for output in card.outputs
            if output.state == "merged"
        }
        if not why and members and merged.issuperset(members):
            return "Release merged."  # until the deck's next look at the epic
        why = why or f"the deck opens it once every part is in epic/{number}"
        return f"Release not open yet: {why}."
    names = ", ".join(output.label for output in opened)
    if entry.get("asked"):
        once = "merge once every one is" if len(opened) > 1 else "merges once it is"
        return f"Release pressed: {names} {once} reviewed and green.{after}"
    if why:
        return f"Release open, but it waits: {why}. Nothing merges before that."
    if getattr(card.derived, "kind", "") in {"ready", "testing"} or getattr(
        card.derived, "ready_pr", None
    ):
        return f"Release ready: one press of Release merges {names}.{after}"
    return f"Release under review: {names}. Nothing merges until you press Release.{after}"


def _release_handles(release: Any, work_id: str) -> bool:
    """Does the deck release this Work? Unreadable is no."""
    try:
        return bool(release is not None and release.handles(work_id))
    except Exception:  # noqa: BLE001 - nothing offered on an unreadable release
        return False


def _review_hold_words(app: Any, repository: str, number: int, head: str = "") -> str:
    """`` (not started: <why>; next try 14:05)`` when the router kept the review start of
    ``repository#number`` back and said why (#5532); "" otherwise or unreadable."""
    from ..work_derived import clock

    read = getattr(getattr(app.state, "work_router", None), "review_hold", None)
    try:
        hold = read(f"{repository}#{number}".lower(), head) if read is not None else None
    except Exception:  # noqa: BLE001 -- unreadable: the wait reads as before
        logger.debug("review hold unreadable for %s#%s", repository, number, exc_info=True)
        return ""
    if not hold:
        return ""
    words = f" (not started: {str(hold['held']).rstrip('.')}"
    if hold.get("retry_at"):
        words += f"; next try {clock(datetime.fromtimestamp(hold['retry_at'], UTC))}"
    return words + ")"


def _held_for_agent(app: Any, repository: str, number: int) -> bool:
    """Whether ``repository#number``'s review waits on its agent's pre-review checklist
    (#3880); unreadable is no."""
    held = getattr(getattr(app.state, "work_router", None), "pre_review_held", None)
    if held is None:
        return False
    try:
        return bool(held(f"{repository}#{number}".lower()))
    except Exception:  # noqa: BLE001 -- unreadable: the wait stands as before
        logger.debug("pre-review hold unreadable for %s#%s", repository, number, exc_info=True)
        return False


def _design_waits(app: Any, work_id: str) -> bool | None:
    """Whether the Work's design review was asked for and has not answered (#4781,
    ``work_router.design_asked``), or waits on the owner at the series limit (#4800);
    None when managed history needs attention."""
    from .. import managed_design
    from ..work_router import design_asked

    config = getattr(app.state, "config", None)
    issue = work_id.removeprefix("github_issue:")
    try:
        if config is None or "#" not in issue:
            return False
        waiting = design_asked(
            config.github_webhook.path,
            config.review.ledger_path,
            issue,
            time.time(),
            managed_design.path(app),
        )
        return waiting
    except Exception:  # noqa: BLE001 -- suppress advice on unreadable managed history
        logger.debug("design review of %s unread", work_id, exc_info=True)
        return None if managed_design.path(app) is not None else False


def _pre_review_waits(
    app: Any, state: Any, work_id: str, projection: Any = None, drafts: Iterable[str] = ()
) -> str:
    """The line naming the Work's pull requests whose review waits on the agent's pre-review
    checklist (#3880), which has no time limit; "" when none does. ``drafts`` (lower-case
    ``owner/repo#n``) are open drafts, which wait on no checklist (#5184)."""
    from ..work_router import work_pulls

    held = getattr(getattr(app.state, "work_router", None), "pre_review_held", None)
    if held is None:
        return ""
    try:
        skip = {pull.lower() for pull in drafts}
        # Only the current round's (#4585): an earlier round's hold is no wait of this one.
        rounds = work_rounds.load(getattr(app.state, "control_db", None), [work_id])
        pulls = [
            pull
            for pull in work_rounds.current(
                work_pulls(state, work_id, projection), rounds.get(work_id)
            )
            if pull.lower() not in skip and held(pull)
        ]
    except Exception:  # noqa: BLE001 -- unreadable: the page stands without the line
        logger.debug("pre-review holds unreadable for %s", work_id, exc_info=True)
        return ""
    if not pulls:
        return ""
    waiting = _design_waits(app, work_id)
    if waiting is None:
        return ""
    if waiting:
        return (
            f"Pre-review: the review of {', '.join(pulls)} waits on the Work's design review;"
            " the agent goes through its checklist once the design passes."
        )
    return (
        f"Pre-review: waiting for the agent to go through its checklist on {', '.join(pulls)}."
        " The review starts once it has."
    )


def _awaiting_merge(app: Any, work_id: str) -> dict:
    """``pull -> head`` while the release waits only for a person's Merge (#2960)."""
    store = getattr(getattr(app.state, "work_release", None), "store", None)
    if store is None:
        return {}
    try:
        awaiting = store.get(work_id).get("awaiting_merge") or {}
    except Exception:  # noqa: BLE001 -- unreadable: nothing is ready
        return {}
    return awaiting if isinstance(awaiting, dict) else {}


@dataclass(frozen=True)
class _LiveState:
    """The live check of a merged Work (#3141): asked and not answered, or its answer."""

    pending: bool = False
    result: str = ""
    line: str = ""
    at: datetime | None = None  # when the agent recorded ``result``


def _try_superseded(
    state: Any,
    projection: Any,
    ref: Any,
    owner: Any,
    live: _LiveState,
    wait_starts: Sequence[datetime],
) -> bool:
    """Whether the Work went back to work after asking a person to try it (#4562).

    True when the check says ``needs_person``, a person wrote to the Work's owning chat or one
    of its side chats after it, and a wait began after that message. A reply that ends with
    no new wait stays Waiting for a try (#4210); so does one with only older waits.
    """
    if live.result != "needs_person" or live.at is None or owner is None:
        return False
    chats = {owner[0]}
    lookup = getattr(projection or state.work_projection(), "get", None)
    work = lookup(ref) if lookup is not None else None
    for membership in getattr(work, "memberships", ()):
        provenance = getattr(membership, "provenance", ())
        if any(p.evidence == WorkEvidence.SIDE_CHAT for p in provenance):
            chats.add(membership.chat_id)
    reader = getattr(state, "person_message_at", None)
    person_at = reader(chats) if reader is not None else None
    if person_at is None or _aware(person_at) <= live.at:
        return False
    return any(start > _aware(person_at) for start in wait_starts)


def start_follow_up_round(app: Any, card: Any) -> bool:
    """Start a new round of ``card``'s Work for a person's message, when its round is over.

    ``work_rounds.follow_up_due`` decides from the card, the release store and the live
    check; the release store is read here, never written: its keys of the old round are the
    services process's to drop (#4585). An unread store starts nothing."""
    control = getattr(app.state, "control_db", None)
    if card is None or control is None:
        return False
    store = getattr(getattr(app.state, "work_release", None), "store", None)
    try:
        merged_now = bool(store.get(card.work_id).get("merged_now")) if store else False
    except Exception:  # noqa: BLE001 -- unread: the release may be following a merge
        return False
    live = _live_state(app, card.work_id, card.round_started_at)
    if not work_rounds.follow_up_due(
        card.outputs,
        asked_pending=live.pending,
        merged_now=merged_now,
        result=live.result,
        checked_at=live.at,
    ):
        return False
    earlier = {round_key(output): output.state for output in card.outputs if output.settled}
    return work_rounds.start(control, card.work_id, earlier, work_rounds.FOLLOW_UP)


def _this_round(press: Any, since: datetime | None) -> Any:
    """``press``, or ``None`` when it was pressed before the current round (#4585): a
    Merge or Finish of an earlier round is no receipt for this one."""
    if since is None:
        return press
    try:
        at = datetime.fromisoformat(str(press.reserved_at))
    except ValueError:
        return press
    return press if _aware(at) >= _aware(since) else None


def _live_state(app: Any, work_id: str, since: datetime | None = None) -> _LiveState:
    """Whether the deck asked this Work's agent to check it live, and what it recorded.

    Pending from the ask until a result recorded after it; a result recorded before the ask
    was about an earlier merge. Unreadable is no ask, so the Finish line stands. ``since`` is
    when the Work's current round started (#4585): an ask or a result before it is an
    earlier round's, so it is neither pending nor shown.
    """
    store = getattr(getattr(app.state, "work_release", None), "store", None)
    asked_at, open_at, deferred = None, None, False
    if store is not None:
        try:
            entry = store.get(work_id)
            asked = entry.get("live_check_asked")
            deferred = bool(entry.get(epic_waits.DEFERRED))
            kept = entry.get(epic_waits.CHECK_OPEN)
        except Exception:  # noqa: BLE001 -- unreadable: nothing was asked
            asked = kept = None
        if isinstance(kept, dict) and isinstance(kept.get("at"), (int, float)):
            open_at = datetime.fromtimestamp(float(kept["at"]), UTC)
        if isinstance(asked, dict) and isinstance(asked.get("at"), (int, float)):
            asked_at = datetime.fromtimestamp(float(asked["at"]), UTC)
    control = getattr(app.state, "control_db", None)
    reader = getattr(control, "work_live_check", None)
    check = None
    if reader is not None:
        try:
            check = reader(work_id)
        except Exception:  # noqa: BLE001 -- unreadable: no answer yet
            check = None
    checked_at = _aware(check.checked_at) if check is not None and check.checked_at else None
    # A check a part was asked stays owed across rounds, and so does one held back by it
    # (#5269): neither is an earlier round's.
    owed = deferred or (open_at is not None and (checked_at is None or checked_at < open_at))
    if since is not None:
        since = _aware(since)
        if asked_at is not None and asked_at < since:
            asked_at = None
        if checked_at is None or checked_at < since:
            check, checked_at = None, None
    if owed or (asked_at is not None and (checked_at is None or checked_at < asked_at)):
        return _LiveState(pending=True)
    if check is None:
        return _LiveState()
    return _LiveState(result=check.result, line=check.line, at=checked_at)


def _waiting_on_tests(app: Any, work_id: str) -> bool:
    """Does the release hold this Work only for a verification nobody ran (#2999)?

    Its review passed and no job is running or failed at its head: a red run is the agent's
    to fix, never to run again.
    """
    store = getattr(getattr(app.state, "work_release", None), "store", None)
    if store is None:
        return False
    try:
        return bool(store.get(work_id).get("needs_verify"))
    except Exception:  # noqa: BLE001 -- unreadable: the full list of endings is asked
        return False


def _final_clear(finals: Sequence[dict], outputs: Sequence[Any]) -> bool:
    """Whether the final offer has every finding fixed (#5738) and is for exactly these pull
    requests at the heads the card holds now."""
    from .. import final_review

    if not final_review.clear(finals):
        return False
    members = finals[0]["members"]
    live = {f"{output.repository}#{output.number}".lower(): output for output in outputs}
    return set(members) == set(live) and all(
        output.settled
        or (members[ref]["head"] == output.head and not output.draft and not output.conflicting)
        for ref, output in live.items()
    )


def _ready_for_merge(app: Any, work_id: str, outputs: Sequence[Any]) -> Any:
    """The open pull request a Ready for merge line names, or ``None``.

    Ready only when the release's answer covers every open, ready pull request of the Work at
    the head the card holds now: a push since then is a new head nobody reviewed yet.
    """
    from ..work_release import same_commit

    awaiting = _awaiting_merge(app, work_id)
    offered = [output for output in outputs if not output.settled and not output.draft]
    if not awaiting or not offered:
        return None
    if any(output.conflicting for output in offered):
        # GitHub says one cannot merge as it is (#4217): never offered for Merge, even before
        # the release has read it and told the agent.
        return None
    for output in offered:
        head = awaiting.get(f"{output.repository}#{output.number}".lower())
        if not isinstance(head, str) or not same_commit(output.head, head):
            return None
    return offered[0]


def _card_inputs(
    app: Any,
    snapshot: _Pass,
    ref: WorkRef,
    work: Work | None,
    *,
    jobs: list[dict],
    claims: Any,
    facts: WorkFacts,
    costly: bool = True,
) -> tuple[tuple, tuple]:
    """What ``_card`` reads for one Work: ``(compared by value, compared by identity)``.

    ``costly=False`` leaves out the read that costs most of a pass (#3228): the derived
    status's own inputs. They change only with a topic that moves ``_card_gate``
    (``work_inputs``, ``reviews``) or a manifest edit, which the gate's ``FULL_CHECK_S``
    covers.

    The chats come in as their change numbers and their display copies, which the
    presentation reuses while a chat is unchanged (``AppState.session_presentation``), so a
    change to a chat in another Work leaves this tuple as it was.
    """
    state = snapshot.state
    memberships = work.memberships if work is not None else ()
    legs = tuple(
        leg
        for membership in memberships
        for leg in (snapshot.legs.get(membership.chat_id, ()) or (membership.chat_id,))
    )
    owned = tuple(snapshot.owned.get(ref.work_id, ()))
    owned_keys = tuple(getattr(insight, "session_key", "") for insight in owned)
    revision = getattr(state, "session_revision", None)
    can_send = _can_send(app)
    sessions = state.sessions
    presentation = snapshot.presentation
    display = presentation.display if presentation is not None else (lambda session: session)
    by_identity = tuple(
        display(session) if (session := sessions.get(key)) is not None else None
        for key in (*legs, *owned_keys)
    )
    # File-only transitions and handoffs can precede a topic change (#5470).
    issue = f"{ref.repository}#{ref.number}".lower()
    designing = _design_reviews(app, snapshot).get(issue)
    evidence = getattr(snapshot, "designs", None)
    unknown = evidence is not None and (issue in evidence.unknown or "*" in evidence.unknown)
    handoffs = getattr(snapshot, "message_handoffs", None) or {}
    by_value = (
        designing, unknown, evidence.attempts.get(issue) if evidence else None,
        tuple(handoffs.get(m.chat_id) for m in memberships),
        tuple(_restart_nudged(snapshot, m.chat_id) for m in memberships),
        ref,
        work,
        tuple(tuple(sorted(row.items())) if isinstance(row, dict) else row for row in jobs),
        claims if claims is None else tuple(claims),
        facts,
        tuple(revision(key) for key in (*legs, *owned_keys)) if revision else None,
        tuple(len(snapshot.projection.works_for_chat(m.chat_id)) for m in memberships),
        tuple(can_send(key) for key in legs),
        owned,
        tuple(snapshot.insight_states.get(key) for key in owned_keys),
        tuple(
            (
                quota_retry_message_id(session) in snapshot.pending_message_ids,
                quota_retry_message_id(session) in snapshot.cancelled_retry_ids,
                memory_wake_pending(session, snapshot.pending_message_ids),
            )
            if session is not None
            else False
            for key in owned_keys
            for session in (sessions.get(key),)
        ),
        snapshot.titles.get(ref.work_id, ""),
        snapshot.agent_titles.get(ref.work_id, ""),
        start_chat_title(snapshot, ref.work_id),
        snapshot.backlog.issue(ref.repository, ref.number) if snapshot.backlog else None,
        work_project(ref.repository, snapshot.board),
    )
    if costly:
        by_value = (*by_value, _derived_key(app, snapshot, ref))
    return by_value, by_identity


# A pass re-reads every Work's inputs at least this often (#3228), even when no change named
# it: the one net under an input that moved without announcing itself. Not a clock: it only
# decides how much of a pass that runs anyway is checked.
FULL_CHECK_S = 60.0


def _card_gate(app: Any, snapshot: _Pass, cheap: tuple[tuple, tuple]) -> tuple:
    """When ``_cached_card`` may skip the costly part of a Work's inputs (#3228).

    ``cheap`` is ``_card_inputs(costly=False)``: everything the card reads but the derived
    status's inputs. Those move only with a topic in
    ``WorkOverviewService.TOPICS`` other than ``sessions`` (a chat write is in ``cheap``
    already, by its change number), so the gate carries those topics' revisions, and a
    ``FULL_CHECK_S`` bucket as the net under a manifest edit. A pass a chat write started
    reads them only for that chat's Works.
    """
    by_value, by_identity = cheap
    bus = getattr(app.state.app_state, "bus", None)
    unscoped = (
        bus.revision(*(t for t in WorkOverviewService.TOPICS if t != "sessions"))
        if bus is not None and hasattr(bus, "revision")
        else None
    )
    # By identity, as the full comparison does: the cache entry holds every one of these
    # objects (its ``by_identity``), so none of their ids can be reused while it is compared.
    return (
        unscoped,
        int(time.monotonic() // FULL_CHECK_S),
        by_value,
        tuple(id(item) for item in (*by_identity, snapshot.board)),
        snapshot.chat_reviews,
    )


def _cached_card(
    app: Any,
    snapshot: _Pass,
    ref: WorkRef,
    work: Work | None,
    *,
    hydrated: bool,
    now: datetime,
    **kwargs: Any,
) -> tuple[WorkCard, tuple[WorkChat, ...]]:
    """``_card``, reusing the last one built for this Work while nothing it reads moved.

    A pass still walks every Work; it only stops rebuilding the cards whose chats, facts
    and jobs are as they were, so one chat changing builds the cards of its own Works
    and no others (ADR 0007). Counted as ``work_counter.WORK_CARD`` per build.
    """
    cache = getattr(app.state, "work_card_cache", None)
    if cache is None:
        cache = app.state.work_card_cache = {}
    key = (ref.work_id, hydrated)
    inputs = {
        "jobs": kwargs["jobs"],
        "claims": kwargs.get("claims"),
        "facts": kwargs["facts"],
    }
    entry = cache.get(key)
    gate = _card_gate(
        app, snapshot, _card_inputs(app, snapshot, ref, work, costly=False, **inputs)
    )
    if (
        entry is not None
        and entry[5] == gate
        and (entry[3] is None or now < entry[3])
    ):
        return entry[4]
    work_counter.count(work_counter.WORK_CARD_CHECK)
    by_value, by_identity = _card_inputs(app, snapshot, ref, work, **inputs)
    # The board by identity: ``read_board`` hands back the same object while its files
    # have not moved, and comparing a whole board per card would cost more than the card.
    by_identity = (*by_identity, snapshot.board)
    shared = snapshot.chat_reviews
    if (
        entry is not None
        and entry[0] == by_value
        and len(entry[1]) == len(by_identity)
        and all(a is b for a, b in zip(entry[1], by_identity, strict=True))
        # The same object first: a mapping compares itself entry by entry (#4639).
        and (entry[2] is shared or entry[2] == shared)
        and (entry[3] is None or now < entry[3])
    ):
        cache[key] = (*entry[:5], gate)
        return entry[4]
    work_counter.count(work_counter.WORK_CARD)
    built = _card(app, snapshot, ref, work, **kwargs)
    cache[key] = (
        by_value,
        by_identity,
        shared,
        time_deadline(now, built[0], kwargs["facts"]),
        built,
        gate,
    )
    return built


def _card(
    app: Any,
    snapshot: _Pass,
    ref: WorkRef,
    work: Work | None,
    *,
    jobs: list[dict],
    claims: list[WorkspaceClaim] | None,
    facts: WorkFacts,
    workspace: WorkWorkspace | None = None,
) -> tuple[WorkCard, tuple[WorkChat, ...]]:
    """One Work's card and its chats.

    ``facts`` are the Work's facts from ``gather_facts``, the one pass both pages read, so
    the two cannot disagree about a Work's outputs or finish (#2229)."""
    issue_record = facts.record
    chats = work_chats(
        snapshot.state,
        work,
        snapshot.projection,
        chats=snapshot.chats,
        legs_by_chat=snapshot.legs,
        presentation=snapshot.presentation,
    )
    title, issue_state = work_title(
        ref,
        backlog=snapshot.backlog,
        chats=chats,
        record=issue_record,
        custom=snapshot.titles.get(ref.work_id, ""),
        agent=snapshot.agent_titles.get(ref.work_id, ""),
        chat=start_chat_title(snapshot, ref.work_id),
    )
    backlog_issue = (
        snapshot.backlog.issue(ref.repository, ref.number) if snapshot.backlog else None
    )
    updated = str((issue_record or {}).get("updatedAt") or "") or str(
        getattr(backlog_issue, "updated_at", "") or ""
    )
    issue = work.issue if work is not None else None
    built = build_work_card(
        ref,
        issue=issue,
        title=title,
        issue_state=issue_state,
        facts=facts,
        claims=claims,
        verifications=run_verifications(jobs, ref.work_id),
        workspace=workspace,
        attention=_attention(
            app, snapshot.owned.get(ref.work_id, ()), snapshot.presentation,
            snapshot.insight_states, snapshot.pending_message_ids,
        ),
        chats=chats,
        issue_updated_at=updated,
        project=work_project(issue.repository if issue is not None else ref.repository,
                             snapshot.board),
        chat_reviews=snapshot.chat_reviews,
        jobs=work_jobs(jobs, chats),
    )
    opening = opening_chat(message_target(built, chats, _can_send(app)), chats)
    if opening is not None:
        built = replace(built, chat_href=opening[1], chat_key=opening[0])
    # A Work no agent works on yet has no chat to derive a status from (#3558).
    derived = None if built.start_label else derived_for(app, snapshot, ref, built, jobs)
    if derived is not None:
        built = replace(built, derived=derived)
    return built, chats


# The rescans ``_publish_live_works`` starts, held so none is collected mid-flight.
_LIVE_SCANS: set[asyncio.Task] = set()


def _publish_live_works(
    app: Any,
    snapshot: _Pass,
    facts: Mapping[str, Any],
    candidates: Sequence[Any] = (),
    *,
    now: datetime | None = None,
) -> None:
    """Tell the live window which chats are in Works still going and which in finished
    ones (#2841): the first stay live whatever their age, the second are let go.

    A Work's chats are its members the deck holds plus every chat registered to its
    issue, each with all of its legs, so a chat the window let go is found again once
    its Work is going. A Work whose issue closed but which still waits for a person to
    finish it is still going: its page asks for a Finish or a follow-up in its chat, and
    a chat let go left that page with no chat to open or message (#2990). So is one finished
    with a pull request still open: its release places that pull request through the chat
    that registered it, and a chat let go left a clean review's verdict naming no pull
    request of the Work (#3125).

    A recently finished Work is remembered as this pass built it, with its chats
    (``app.state.let_go_works``), so it stays built after the window lets its chats go. Without
    that the Work left the pass, its chats left ``finished``, the next scan loaded them again
    and the one after let them go: every finished Work of an account flipped in and out of the
    front page and its status log with each scan (#3189). A Work that finished before
    ``RECENT_WORK`` but that a chat carried on in since is shown by that chat's activity
    (``continued_at``), which only a held chat has, so its chats are kept like a Work going.
    """
    state = snapshot.state
    window = getattr(state, "live_window", None)
    if window is None or not window.enabled:
        return
    remembered: dict[str, tuple[Any, frozenset[str]]] = getattr(
        app.state, "let_go_works", None
    ) or {}
    chats = snapshot.chats
    keys: dict[str, set[str]] = {}
    for key, refs in list(state.session_issues.items()):
        for ref in refs:
            keys.setdefault(work_id_for(ref), set()).add(key)
    for work in snapshot.projection.works:
        found = keys.setdefault(work.work_id, set())
        for chat_id in work.chat_ids:
            found.update(snapshot.legs.get(chat_id, ()))
    for work_id, (_, saved) in remembered.items():
        keys.setdefault(work_id, set()).update(saved)
    by_id = {item.ref.work_id: item for item in candidates}
    now = now or datetime.now(UTC)
    pinned: set[str] = set()
    finished: set[str] = set()
    kept: dict[str, tuple[Any, frozenset[str]]] = {}
    for work_id, item in facts.items():
        done = (
            item.finished_at is not None
            and not item.awaiting_finish
            and all(output.settled for output in getattr(item, "outputs", ()))
        )
        candidate = by_id.get(work_id)
        target = finished if done and not _continued(item, candidate, now) else pinned
        chat_keys: set[str] = set()
        for key in keys.get(work_id, ()):
            chat_keys.update(state.chat_session_keys(key, chats))
        target.update(chat_keys)
        if (
            done
            and candidate is not None
            and candidate.work is not None
            and now - item.finished_at <= RECENT_WORK
        ):
            kept[work_id] = (candidate, frozenset(chat_keys))
    app.state.let_go_works = kept
    added = window.set_works(pinned=pinned, finished=finished)
    # A chat newly kept for a Work still going, that the deck does not hold, is listed
    # by its account's next full scan; ask for that scan now rather than in up to five
    # minutes. This is what brings them in after a restart, whose first scan ran before
    # any Work was known. Only on a change, so a chat no scan can find costs one scan.
    missing = {key.rsplit(":", 1)[0] for key in added if key not in state.sessions}
    collector = getattr(app.state, "collector", None)
    scan_now = getattr(collector, "scan_now", None)
    if missing and scan_now is not None:
        for account_key in sorted(missing):
            task = asyncio.create_task(scan_now(account_key), name=f"live-window-{account_key}")
            _LIVE_SCANS.add(task)
            task.add_done_callback(_LIVE_SCANS.discard)


def _registrations(
    snapshot: _Pass, work: Work | None, placed: Mapping[str, Sequence[str]]
) -> tuple[Registration, ...]:
    """The pull requests the Work's chats registered — the ones its Work page lists under
    each chat — and whether each chat is in this Work alone. ``placed`` adds those the release
    holds for it through a leg no loaded session names (#4125)."""
    if work is None:
        return ()
    found: dict[str, Registration] = {}
    for membership in work.memberships:
        alone = len(snapshot.projection.works_for_chat(membership.chat_id)) == 1
        for leg in snapshot.legs.get(membership.chat_id, ()) or (membership.chat_id,):
            for pull in snapshot.state.session_pull_requests.get(leg, ()):
                held = found.get(pull.url.lower())
                named = pull.work_id.lower() == work.ref.work_id.lower()
                found[pull.url.lower()] = Registration(
                    held.url if held else pull.url,
                    alone or (held is not None and held.exclusive),
                    named or (held is not None and held.named),
                )
    for pull in placed.get(f"{work.ref.repository}#{work.ref.number}".lower(), ()):
        repository, _, number = pull.rpartition("#")
        url = f"https://github.com/{repository}/pull/{number}"
        found.setdefault(url, Registration(url, False))
    return tuple(found.values())


def _wanted_counts(
    snapshot: _Pass, inputs: Sequence[tuple], candidates: Sequence[Any], rows: Mapping
) -> list[row_counts.Wanted]:
    """Each open pull request these Works show, with the cwds of its Work's chats, for the
    comment-free count (#4812). From rows and sessions already read: no new read."""
    found: dict[str, row_counts.Wanted] = {}
    for item, work_input in zip(candidates, inputs, strict=True):
        work = getattr(item, "work", None)
        cwds: list[str] = []
        for membership in work.memberships if work is not None else ():
            for leg in snapshot.legs.get(membership.chat_id, ()) or (membership.chat_id,):
                session = snapshot.state.sessions.get(leg)
                cwd = getattr(session, "cwd", None)
                if cwd and str(cwd) not in cwds:
                    cwds.append(str(cwd))
        for url in discovery_urls(*work_input):
            row = rows.get(url.lower())
            where = pull_identity(url)
            if not isinstance(row, Mapping) or where is None:
                continue
            head = row.get("headRefOid")
            if str(row.get("state", "")).upper() != "OPEN" or not isinstance(head, str) or not head:
                continue
            base = row.get("baseRefOid")
            held = found.get(url.lower())
            checkouts = tuple(dict.fromkeys((*(held.checkouts if held else ()), *cwds)))
            found[url.lower()] = row_counts.Wanted(
                where[0],
                where[1],
                base if isinstance(base, str) and base else None,
                head,
                checkouts,
            )
    return list(found.values())


def _placed_pulls(
    snapshot: _Pass, candidates: Sequence[Any], *, strict: bool
) -> dict[str, tuple[str, ...]]:
    """Each Work's pull requests as the release places them (#4125), for these candidates:
    the ones their chats registered and the open list joined to them.

    Unreadable, the branch rules in ``work_facts`` stand alone, except on a ``strict`` pass.
    """
    from ..work_router import pulls_by_work

    state = snapshot.state
    try:
        chats = {
            membership.chat_id
            for item in candidates
            for membership in getattr(getattr(item, "work", None), "memberships", ())
        }
        wanted = {
            ref.identity
            for leg, refs in tuple(state.session_pull_requests.items())
            if state.chat_identity_key(leg, snapshot.chats) in chats
            for ref in refs
        }
        for item in candidates:
            key = f"{item.ref.repository}#{item.ref.number}".lower()
            for pull in snapshot.open_pulls.get(key, ()):
                where = pull_identity(str(pull.get("url") or ""))
                if where is not None:
                    wanted.add((where[0].lower(), where[1]))
        return pulls_by_work(state, snapshot.projection, wanted)
    except Exception:  # noqa: BLE001 -- the page stands on what its chats registered
        if strict:
            raise
        logger.debug("pull request placement unreadable for the Work pages", exc_info=True)
        return {}


def _cached_merge_checks(app: Any, rows: Mapping[str, Mapping[str, Any]]) -> dict[str, dict]:
    """The cached ``merge_checks`` row of every open pull request among ``rows``, by
    lowercased URL (#2275, #2332). One local read; a pull request not yet checked has no row.
    Only armed ones are ever fetched for their checks, and only Merge candidates for their
    merge answer (``merge_watch_pulls``); a row for anything else is simply absent."""
    issues = getattr(app.state, "issues", None)
    lookup = getattr(issues, "cached_merge_checks", None)
    wanted = {}
    for url, row in rows.items():
        identity = pull_identity(url)
        if identity is not None and pull_state(row) == "open":
            wanted[identity] = url
    if lookup is None or not wanted:
        return {}
    try:
        records = lookup(wanted)
    except Exception:  # noqa: BLE001 -- a check we cannot read is never reported as missing
        logger.debug("merge check cache unreadable for the Work overview", exc_info=True)
        _degraded("merge_checks")
        return {}
    return {wanted[ref]: record for ref, record in records.items() if ref in wanted}


def _staging_sites(app: Any, repositories: Iterable[str]) -> dict[str, Any]:
    """Each repository's ``StagingSite`` from its manifest's ``[staging]`` (#3180), by
    lowercased ``owner/repo``; a repository that deploys into no staging copy is absent."""
    ports = getattr(getattr(app.state, "work_release", None), "ports", None)
    policy = getattr(ports, "policy", None)
    if policy is None:
        return {}
    found = {}
    for repository in {name.lower() for name in repositories if name}:
        try:
            rules = policy(repository)
        except Exception:  # noqa: BLE001 -- an unreadable manifest shows no staging copy
            continue
        site = getattr(rules, "staging", None)
        if site is not None and repository in getattr(rules, "staging_repos", ()):
            found[repository] = site
    return found


def _staging(app: Any, found: dict[str, WorkFacts]) -> dict[str, WorkFacts]:
    """``found`` with each Work's staging copy (#3180): one cache read for the whole pass."""
    service = getattr(app.state, "staging_deploys", None)
    if service is None:
        return found
    sites = _staging_sites(
        app, (output.repository for facts in found.values() for output in facts.outputs)
    )
    if not sites:
        return found
    heads = {
        (output.repository, output.head)
        for facts in found.values()
        for output in facts.outputs
        if output.head and output.state == "open" and output.repository.lower() in sites
    }
    try:
        deployed = service.lookup(heads)
    except Exception:  # noqa: BLE001 -- a copy we cannot read is never called ready
        logger.debug("staging deploys unreadable for the Work overview", exc_info=True)
        _degraded("staging_deploys")
        return found
    for work_id, facts in found.items():
        copy = staging_copy(facts.outputs, sites, deployed)
        if copy is not None:
            found[work_id] = replace(facts, staging=copy)
    return found


def gather_facts(
    app: Any,
    snapshot: _Pass,
    candidates: Sequence[Any],
    *,
    strict: bool = False,
) -> dict[str, WorkFacts]:
    """Every candidate's ``WorkFacts``, from three local cache reads for the whole pass.

    The one place a Work's issue record, open pull requests, chat registrations and cached
    pull request rows are joined (#2229). The front page and the Work page both read
    a Work through this, and it never calls GitHub.

    Each Work's emoji (#4969) is only read here; the overview's pass gives new ones out
    (``give_emojis``) once its tree parents joined it.

    ``strict`` (the overview's pass) raises when the issue or pull request cache cannot be
    read: without them every closed or merged Work reads as open and stopped, so the
    pass keeps the last overview and retries rather than show, log or report that (#3553).
    """
    records = _cached_issues(app, candidates, strict=strict)
    now = datetime.now(UTC)
    placed = _placed_pulls(snapshot, candidates, strict=strict)
    homes = {pull: work for work, pulls in placed.items() for pull in pulls}
    inputs = []
    for item in candidates:
        ref = item.ref
        open_pulls = snapshot.open_pulls.get(f"{ref.repository}#{ref.number}".lower(), ())
        registered = _registrations(snapshot, getattr(item, "work", None), placed)
        inputs.append((ref, open_pulls, registered))
    urls = [url for item in inputs for url in discovery_urls(*item)]
    rows = _cached_pulls(app, urls, strict=strict)
    wanted = _PASS_COUNTS.get()
    if wanted is not None:
        wanted.extend(_wanted_counts(snapshot, inputs, candidates, rows))
    checks = _cached_merge_checks(app, rows)
    cutoff, signoffs = signoff_inputs(app)
    starred = starred_ids(app)
    try_checks = try_wait_checks(app)
    for_person = person_steps_labels(app)
    unstarted = unstarted_issues(
        snapshot.backlog, now=now, mine=getattr(app.state, "deck_claims", None)
    )
    finished_maps = _finished_maps(app, records, signoffs, cutoff)
    # One read for the pass (#4585); unread is no round, so everything counts as before.
    rounds = work_rounds.load(
        getattr(app.state, "control_db", None), [ref.work_id for ref, _, _ in inputs]
    )
    kept = _release_entries(app)
    found = {}
    for (ref, open_pulls, registered), item in zip(inputs, candidates, strict=True):
        facts = work_facts(
            ref,
            record=records.get(ref.work_id),
            rows=rows,
            open_pulls=open_pulls,
            registered=registered,
            checks=checks,
            homes=homes,
            round_=rounds.get(ref.work_id),
        )
        signed = signoffs.get(ref.work_id)
        if awaiting_finish(
            facts.finished_at, signed[1] if signed else None, cutoff
        ) and not _finishes_by_itself(facts, finished_maps):
            facts = replace(facts, awaiting_finish=True)
        facts = _release_facts(app, facts, ref.work_id, kept.get(ref.work_id))
        if ref.work_id.casefold() in starred:
            facts = replace(facts, starred=True)
        checked = try_checks.get(ref.work_id)
        began = facts.round_started_at
        # A reopened issue with no round is left out, as ``deployed_set`` does: the pass
        # cannot tell a reopen before the check from one after (#5325 helper checks).
        if (
            checked is not None
            and facts.finished_at is None
            and (
                _aware(checked) >= _aware(began)
                if began is not None
                else not _reopened(facts.record)
            )
        ):
            facts = replace(facts, try_wait=True)
        if ref.work_id.casefold() in for_person and facts.finished_at is None:
            # A finished Work waits on nobody: a list its agent never cleared shows no more.
            label, count = for_person[ref.work_id.casefold()]
            facts = replace(facts, for_person=label, for_person_count=count)
        if ref in unstarted and getattr(item, "work", None) is None:
            # No agent works on it yet (#3558): the label that would start one.
            labels = snapshot.backlog.board.ownership_labels(ref.repository)
            facts = replace(facts, start_label=labels[0])
        found[ref.work_id] = facts
    emojis = work_emojis(app, found, (), give=False)
    for work_id, emoji in emojis.items():
        found[work_id] = replace(found[work_id], emoji=emoji)
    return _staging(app, found)


def _release_entries(app: Any) -> Mapping[str, dict]:
    """The release store's rows, in one read for a pass; unread is none."""
    store = getattr(getattr(app.state, "work_release", None), "store", None)
    try:
        works = getattr(store, "works", None)
    except Exception:  # noqa: BLE001 -- unreadable: no wait shown
        logger.debug("release rows unreadable for the Work overview", exc_info=True)
        return {}
    return works if isinstance(works, Mapping) else {}


def _release_facts(app: Any, facts: WorkFacts, work_id: str, entry: Any) -> WorkFacts:
    """``facts`` with what an epic's release means for this Work (#5269): the release a merged
    part waits for, why its Finish is held, and whether its own merge button is Release, which it
    is unless no release is left to make or what it has open is not its release (#5317)."""
    entry = entry if isinstance(entry, Mapping) else {}
    branch = epic_waits.waits_for(entry)
    held = f"it waits for the release of {branch} and a live check after it" if branch else ""
    if not held and (entry.get(epic_waits.CHECK_OPEN) or entry.get(epic_waits.DEFERRED)):
        # The check itself still has to be answered; a recorded result lets Finish back.
        if _live_state(app, work_id, facts.round_started_at).pending:
            held = "its live check has no answer yet"
    epic = carries_label(facts.record, epic_branch.LABEL)
    if not held and not epic:
        return facts
    # With the release off here nothing would ever end the wait, so it holds nothing.
    if not _release_handles(getattr(app.state, "work_release", None), work_id):
        return facts
    epic = epic and facts.finished_at is None
    merges = ""
    if epic and (entry.get(work_release.RELEASE_PREPARE) or {}).get("over"):
        merges = "the epic's release is done; a later pull request merges by Merge."
    elif epic:
        # The press refuses beside another open pull request, and the deck opens no release
        # until that one is in. One whose branch is unread may be the release: Release stays.
        branches = {output.head_branch for output in facts.outputs if not output.settled}
        if branches and not branches & {"", epic_branch.branch_name(facts.ref.number)}:
            merges = "its open pull request is not its release; it merges by Merge first."
    return replace(
        facts,
        release_wait=branch,
        finish_held=held,
        epic_release=epic and not merges,
        epic_merges=merges,
    )


# Try requests recorded before this are left off the front page once their chats are a week
# quiet (#5325): the owner chose not to bring back the ones that had already dropped off it,
# and every request still listed when the fix shipped was recorded after this.
TRY_WAITS_KEPT_SINCE = datetime(2026, 12, 5, tzinfo=UTC)


def try_wait_checks(app: Any) -> dict[str, datetime]:
    """When each Work's agent asked a person to try it, since ``TRY_WAITS_KEPT_SINCE``
    (#5325), in one control-DB read.

    Unread is none, and the pass is marked degraded: a Work quiet for a week then misses
    one pass rather than the pass failing."""
    control = getattr(app.state, "control_db", None)
    reader = getattr(control, "try_wait_checks", None)
    if reader is None:
        return {}
    try:
        found = reader()
    except Exception:  # noqa: BLE001 -- unread: no Work is kept for its try this pass
        logger.debug("try waits unreadable for the Work overview", exc_info=True)
        _degraded("try_waits")
        return {}
    return {
        work_id: when for work_id, when in found.items() if _aware(when) >= TRY_WAITS_KEPT_SINCE
    }


def person_steps_label(steps: int, questions: int) -> str:
    """"2 steps, 1 question": what a Work's agent left for a person (#5039)."""
    parts = []
    if steps:
        parts.append(f"{steps} step{'s' if steps != 1 else ''}")
    if questions:
        parts.append(f"{questions} question{'s' if questions != 1 else ''}")
    return ", ".join(parts)


def person_steps_labels(app: Any) -> dict[str, tuple[str, int]]:
    """Each Work's ``person_steps_label`` and item count by casefolded id (#5039), in one
    control-DB read."""
    control = getattr(app.state, "control_db", None)
    reader = getattr(control, "person_steps", None)
    if reader is None:
        return {}
    try:
        found = reader()
    except Exception:  # noqa: BLE001 -- unread shows no count; the row says the rest
        logger.debug("person steps unreadable for the Work overview", exc_info=True)
        return {}
    return {
        work_id.casefold(): (
            person_steps_label(len(steps), len(questions)),
            len(steps) + len(questions),
        )
        for work_id, (steps, questions) in found.items()
        if steps or questions
    }


def starred_works(app: Any) -> frozenset[str]:
    """The Works a person starred (#3116), in one control-DB read."""
    control = getattr(app.state, "control_db", None)
    return frozenset() if control is None else frozenset(control.starred_works())


def work_emojis(
    app: Any, ids: Iterable[str], open_ids: Iterable[str], *, give: bool
) -> dict[str, str]:
    """Each Work's front-page emoji (#4969); ``give`` as ``Db.work_emojis``."""
    control = getattr(app.state, "control_db", None)
    reader = getattr(control, "work_emojis", None)
    return {} if reader is None else reader(ids, open_ids, give=give)


def give_emojis(app: Any, facts: dict[str, WorkFacts]) -> None:
    """Give each open Work in the overview's pass without an emoji its own (#4969), in place.

    Only this pass gives them out: its ``facts`` hold every open Work, candidates and the tree
    parents a row folds into alike, so the pick knows every emoji an open Work holds. Any
    other read of facts only reads them (``gather_facts``)."""
    open_ids = [work_id for work_id, item in facts.items() if item.finished_at is None]
    for work_id, emoji in work_emojis(app, open_ids, open_ids, give=True).items():
        if facts[work_id].emoji != emoji:
            facts[work_id] = replace(facts[work_id], emoji=emoji)


def starred_ids(app: Any) -> frozenset[str]:
    """``starred_works``, casefolded for comparing with an id however it was spelled."""
    return frozenset(work_id.casefold() for work_id in starred_works(app))


# The ``work_backfills`` row whose summary holds when this deck began asking a person to finish
# each Work whose issue closed (#2510). Written once; every close before it counts as signed off.
SIGNOFF_CUTOFF = "work_signoff_v1"


def start_signoff_cutoff(control: Any) -> None:
    """Record when this deck began asking a person to finish each closed Work (#2510).

    Called once at startup, so viewing Works never writes. A marker already there is kept: the
    cutoff is the first start of the code that asks, and every close before it is signed off.
    """
    if control is None or not control.keeps_work_backfills():
        return
    if control.work_backfill(SIGNOFF_CUTOFF) is None:
        stamp = datetime.now(UTC).isoformat()
        control.record_work_backfill(SIGNOFF_CUTOFF, json.dumps({"cutoff": stamp}))


def _labels(facts: WorkFacts) -> list:
    record = facts.record
    labels = record.get("labels") if isinstance(record, Mapping) else None
    return labels if isinstance(labels, list) else []


def _finished_maps(
    app: Any,
    records: Mapping[str, Any],
    signoffs: Mapping[str, tuple[datetime, datetime | None]],
    cutoff: datetime | None,
) -> frozenset[str]:
    """The casefolded ids of the wayfinder maps, among the closed records' parents, that a
    person has finished (#3770). A parent the deck builds no Work for right now is read from
    the issue cache all the same, in one more local read, so a child finishes with its map
    on the front page and on its own page alike. A parent with no record finishes nothing."""
    parents = {}
    for record in records.values():
        parent = work_tree.parent_ref(record) if work_finished_at(record) else None
        if parent is not None:
            parents[parent.work_id] = parent
    missing = [
        SimpleNamespace(ref=ref) for work_id, ref in parents.items() if work_id not in records
    ]
    found = {**_cached_issues(app, missing), **records} if missing else records
    signed_by_id = {key.casefold(): value for key, value in signoffs.items()}
    finished = set()
    for work_id in parents:
        record = found.get(work_id)
        labels = record.get("labels") if isinstance(record, Mapping) else None
        closed = work_finished_at(record)
        signed = signed_by_id.get(work_id.casefold())
        if (
            closed is not None
            and wayfinder_map.is_map(labels if isinstance(labels, list) else ())
            and not awaiting_finish(closed, signed[1] if signed else None, cutoff)
        ):
            finished.add(work_id.casefold())
    return frozenset(finished)


def _finishes_by_itself(facts: WorkFacts, finished_maps: Collection[str] = ()) -> bool:
    """A closed wayfinder ticket needs no Finish (#3675): its answer is already on its map,
    and the owner signs the whole map off at its destination. Any other closed sub-issue of a
    map (a build issue filed under it) finishes with the map's own Finish (#3770), so one press
    ends the whole map. One closed with a pull request still open, or one whose state the deck
    has not read yet, waits as any Work does, so that pull request is not forgotten (#3187)."""
    if not all(output.settled for output in facts.outputs):
        return False
    if wayfinder_map.is_ticket(_labels(facts)):
        return True
    parent = work_tree.parent_ref(facts.record)
    return parent is not None and parent.work_id.casefold() in finished_maps


def signoff_inputs(
    app: Any,
) -> tuple[datetime | None, dict[str, tuple[datetime, datetime | None]]]:
    """This deck's sign-off cutoff and every stored sign-off (#2510).

    No control store, or no cutoff on record, means every Work finishes when its issue closes,
    as it did before, rather than all of them waiting at once.
    """
    control = getattr(app.state, "control_db", None)
    if control is None:
        return None, {}
    summary = control.work_backfill(SIGNOFF_CUTOFF)
    cutoff = None
    try:
        value = json.loads(summary)["cutoff"] if summary else None
        cutoff = datetime.fromisoformat(value) if isinstance(value, str) else None
    except (ValueError, KeyError, TypeError):
        logger.warning("work sign-off cutoff unreadable: %r", summary)
        _degraded("signoff_cutoff")
    if cutoff is not None and cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=UTC)
    return cutoff, control.work_signoffs()


def awaiting_work_ids(app: Any) -> frozenset[str]:
    """Works the deck saw close and that no person has finished since (#2510)."""
    control = getattr(app.state, "control_db", None)
    if control is None:
        return frozenset()
    return frozenset(
        work_id
        for work_id, (closed, finished) in control.work_signoffs().items()
        if finished is None or finished < closed - FINISH_SLACK
    )


def _note_awaiting(app: Any, facts: Mapping[str, WorkFacts]) -> None:
    """Store every Work this pass found waiting for Finish, so it stays a candidate (#2510)."""
    control = getattr(app.state, "control_db", None)
    if control is None:
        return
    waiting = [
        (work_id, item.finished_at)
        for work_id, item in facts.items()
        if item.awaiting_finish and item.finished_at is not None
    ]
    if not waiting:
        return
    stored = control.work_signoffs()
    for work_id, closed in waiting:
        known = stored.get(work_id)
        if known is None or known[0] < closed:  # written once per close, not every pass
            control.note_work_closed(work_id, closed)


# --- the dashboard --------------------------------------------------------------------------


def _hidden_works(app: Any, cards: dict[str, WorkCard]) -> dict[str, HiddenWork]:
    """The hides that still hold for these Works, expiring the ones that no longer do (#2238).

    A hide ends when the Work's issue has a newer comment, its Poller card moved, or a chat
    carried on in the finished Work after it was archived (``work_hidden.still_hidden``);
    the row is deleted here, so the Work is classified normally from this pass on. A hide
    taken while the comment count was not known yet
    records the first count seen, and a lower count (a deleted comment) becomes the new
    baseline, so the next new comment still ends the hide. A hide for a Work not among
    ``cards`` is left as it is.
    """
    control = getattr(app.state, "control_db", None)
    if control is None:
        return {}
    now = datetime.now(UTC)
    kept: dict[str, HiddenWork] = {}
    for work_id, hidden in control.hidden_works().items():
        card = cards.get(work_id)
        if card is None:
            continue
        continued = continued_at(card.finished_at, card.last_activity)
        if not still_hidden(hidden, card.comments, continued, now=now, asked=asked_now(card)):
            logger.info("hidden Work %s came back: its time, issue, question or chat", work_id)
            # Only the hide this pass read (#5341): a Later pressed meanwhile stands.
            control.unhide_work(work_id, hidden.hidden_at)
            continue
        seen = card.comments
        if seen is not None and (hidden.comments is None or seen < hidden.comments):
            # A deleted comment lowers the baseline, so the next new one still counts.
            control.note_hidden_comments(work_id, card.comments, hidden.hidden_at)
        kept[work_id] = hidden
    return kept

def _mark_stops(
    app: Any,
    rows: Sequence[FrontRow],
    now: datetime,
    changed_since: datetime | None = None,
) -> list[FrontRow]:
    """Each Needs you row with when it stopped and whether it is unseen (#2283).

    Records the pass's classification first (``work_stops.track_stops``): a Work that entered
    a category gets a stop dated now, one that left keeps a row with no category. On the
    first pass, the Works already waiting are counted as seen, so turning this on does not
    mark every old question new; that pass is recorded even when nothing waits, so a later
    stop is always new.

    ``changed_since`` is when the first change since the previous pass arrived. The overview
    is not rebuilt while nobody watches (#2865), so a Work that stopped in that gap is dated
    by its own last activity inside the gap, not by when a page next connected. While a page
    watches, the gap is one debounce and the date is as before.
    """
    control = getattr(app.state, "control_db", None)
    if control is None:
        return list(rows)
    present = {
        row.card.work_id: (
            (row.attention.category if row.attention is not None else NEEDS_YOU)
            if row.section == NEEDS_YOU
            else ""
        )
        for row in rows
    }
    previous = control.work_stops()
    bootstrap = control.work_stops_started() is None
    changed = track_stops(
        previous,
        present,
        now=now,
        seed={row.card.work_id: row.card.last_activity for row in rows},
        bootstrap=bootstrap,
        marks={row.card.work_id: facts_mark(row.card) for row in rows},
        changed_since=changed_since,
    )
    control.save_work_stops(changed.values(), forget_before=now - FORGET_AFTER)
    if bootstrap:
        seen = [work_id for work_id, stop in changed.items() if stop.category]
        if seen:
            control.note_work_opened(seen, now)
        control.start_work_stops(now)
    stops = {**previous, **changed}
    opened = control.works_opened()
    marked = []
    for row in rows:
        stop = stops.get(row.card.work_id)
        if row.section == NEEDS_YOU and stop is not None and stop.category:
            row = replace(
                row,
                stopped_at=stop.stopped_at,
                unseen=is_unseen(stop, opened.get(row.card.work_id)),
            )
        marked.append(row)
    return marked


# How long a build waits for a starting process's first scans before it gives up this time.
SCAN_WAIT_S = 60.0


async def sessions_scanned(app: Any) -> bool:
    """Wait until every account has had its first scan, so the chats Works are found by are
    loaded; False when that did not happen within ``SCAN_WAIT_S``.

    A Work with no Poller card or current fact is built from its chats (``work_candidates``),
    so a pass before then leaves out every finished Work whose chats are not scanned yet:
    each web restart dropped hundreds from Finished for a few seconds (#2760).
    """
    wait = getattr(getattr(app.state, "collector", None), "wait_initial_scans", None)
    return wait is None or bool(await wait(SCAN_WAIT_S))


def _log_status(
    app: Any,
    rows: Sequence[FrontRow],
    now: datetime,
    *,
    hidden: frozenset[str],
    degraded: Sequence[str],
) -> list[StatusPoint]:
    """Append every Work whose front-page status this pass changed to the status log (#2751).

    The pass compares with the newest status this process logged for each Work, read from the
    log itself the first time, so a restart does not log every Work again. A Work the pass no
    longer builds is logged once as gone.
    """
    control = getattr(app.state, "control_db", None)
    if control is None:
        return []
    last: dict[str, StatusPoint] | None = getattr(app.state, "work_status_points", None)
    if last is None:
        last = control.latest_work_status_points()
        app.state.work_status_points = last
    found = changes(
        last,
        rows,
        now=now,
        hidden=hidden,
        degraded=degraded,
        pid=os.getpid(),
        revision=getattr(app.state, "revision", None),
    )
    if found:
        control.append_work_status_log(found)
        for item in found:
            last[item.work_id] = item
    return found


def _report_bugs(
    app: Any, rows: Sequence[FrontRow], board: Any, now: datetime, degraded: Sequence[str]
) -> None:
    """Hand the Works that stopped on an AgentDeck bug to its Poller (#2888)."""
    sent = getattr(app.state, "work_bugs_sent", None)
    if sent is None:
        sent = app.state.work_bugs_sent = set()
    entered = getattr(app.state, "work_retry_since", None)
    if entered is None:
        entered = app.state.work_retry_since = {}
    try:
        work_bugs.report(
            rows, board, now=now, degraded=degraded,
            revision=getattr(app.state, "revision", None), sent=sent,
            since=work_bugs.track_entries(
                getattr(app.state, "work_status_points", None), entered
            ),
        )
    except Exception:  # noqa: BLE001 - a report must never cost the overview its pass
        logger.exception("work bug reports failed")


@dataclass(frozen=True)
class WorkOverview:
    cards: tuple[WorkCard, ...] = ()
    hidden: int = 0  # unused since #2219: sections bound themselves (``FrontSections``)
    other: tuple[OtherChat, ...] = ()
    other_hidden: int = 0
    # Issues another deck works, listed read only in their own folded group (#3834).
    other_decks: tuple[OtherDeckWork, ...] = ()
    # The front page's sections (#2219): every card above in exactly one of them.
    front: FrontSections = FrontSections()
    # Issues whose cached record cannot say whether or when the Work finished, newest
    # activity first: the service re-reads a few per minute (#2226). Not part of equality,
    # so the list alone never republishes the cards.
    unresolved: tuple[tuple[str, int], ...] = field(default=(), compare=False)
    # Listed Works' pull requests whose cached row predates the size fields, Needs you first:
    # the same backfill re-reads them, so the row can show ``+a/−d · N files`` (#2236).
    unsized: tuple[tuple[str, int, str], ...] = field(default=(), compare=False)
    # Listed Works' open pull requests, each with its head: the same backfill re-reads one
    # whose cached row has not been rewritten for a while, so a merge no webhook delivered
    # still settles it (#3217).
    open_rows: tuple[tuple[str, int, str], ...] = field(default=(), compare=False)
    # Listed Works' open pull requests with auto-merge on: the service keeps their required
    # checks read, so one whose check never ran leaves Working now (#2275).
    merge_watch: tuple[tuple[str, int], ...] = field(default=(), compare=False)
    # Every chat some Work owns (#2256): the chat list leaves these out. Compared, so a chat
    # joining a Work republishes and the list drops it without waiting for a session change.
    work_chat_ids: frozenset[str] = frozenset()
    # The grouping the cards were built from, so a chat page loaded on its own can name the
    # Work it belongs to without building one (#2346). Not part of equality.
    projection: Any = field(default=None, compare=False, repr=False)
    # Each Work's parent Work id, for parents whose issue is open (#5028): a sub-issue's Work
    # that needs the person tells its epic's own chat. Not part of equality.
    open_parents: Mapping[str, str] = field(default_factory=dict, compare=False, repr=False)
    # Each Work's parent Work id, for parents whose issue is read and closed, so a refusal
    # can say the parent is closed (#5136). Not part of equality.
    closed_parents: Mapping[str, str] = field(default_factory=dict, compare=False, repr=False)
    # The sub-issues whose question the person hears only through their epic's chat
    # (``epic_asks``, #5110). Not part of equality.
    epic_asked: frozenset[str] = field(default=frozenset(), compare=False, repr=False)
    # The reads this pass failed, so the refresher asks no Work for a next step from it
    # (#3031). Not part of equality.
    degraded: tuple[str, ...] = field(default=(), compare=False)
    design_unknown: frozenset[str] = field(default=frozenset(), compare=False)
    # When the next Work put off with Later comes back (#5341): the refresher wakes then, with
    # nobody watching too, so it comes back on a quiet night. Not part of equality.
    hidden_until: datetime | None = field(default=None, compare=False)


def owned_chat_ids(projection: Any) -> frozenset[str]:
    """The chats any Work in ``projection`` counts as a member."""
    return frozenset(chat_id for work in projection.works for chat_id in work.chat_ids)


def work_chat_ids(app: Any) -> frozenset[str]:
    """Chats some Work owns, for the chat list to leave out (#2256).

    Read from the refresher's snapshot, so a list render builds no projection of its own;
    only before the first snapshot exists is the projection built here.
    """
    service = getattr(app.state, "work_overview", None)
    overview = getattr(service, "overview", None)
    if overview is not None:
        return overview.work_chat_ids
    return owned_chat_ids(app.state.app_state.work_projection())


def chat_work_id(
    app: Any, chat_id: str, *, session_key: str = "", wanted: str = ""
) -> str | None:
    """The one Work that owns ``chat_id``, or None (#2346).

    A chat page loaded on its own puts this Work beside it, the way opening the chat from
    that Work does, and links up to it (#2512). A chat several Works share names the one it
    was opened from (``wanted``, from its address), else the one its latest Run was for,
    and only one it is still part of (#2567). With neither it names none — the same rule
    the cards use for a shared chat's problems.
    """
    service = getattr(app.state, "work_overview", None)
    overview = getattr(service, "overview", None)
    projection = getattr(overview, "projection", None)
    if projection is None:
        projection = app.state.app_state.work_projection()
    works = {ref.work_id for ref in projection.works_for_chat(chat_id)}
    named = WorkRef.from_work_id(wanted.strip())
    if named is not None and named.work_id in works:
        return named.work_id
    if len(works) == 1:
        return next(iter(works))
    latest_run = getattr(getattr(app.state.app_state, "db", None), "latest_session_run", None)
    binding = latest_run(session_key) if session_key and latest_run is not None else None
    if binding is not None and binding.work_id in works:
        return binding.work_id
    return None


def chat_work_actions(
    app: Any, work_id: str | None, chat_paths: Sequence[str] = ()
) -> tuple[WorkCard | None, tuple[ActionButton, ...]]:
    """The chat's Work and the buttons its Work page offers now, for the chat page (#2972).

    Read once from the refresher's snapshot when the page loads, so it builds nothing. Inspect
    is left out (the chat's header already links to the Work), and so is a link that only
    opens this same chat, named by ``chat_paths``. Answer links to the Work page's message box.
    """
    service = getattr(app.state, "work_overview", None)
    overview = getattr(service, "overview", None)
    if work_id is None or overview is None:
        return None, ()
    card = next((c for c in overview.cards if c.work_id == work_id), None)
    if card is None:
        return None, ()
    hidden = any(row.card.work_id == work_id for row in overview.front.hidden)
    status = work_status(card)
    attention = operator_attention(card, waiting_story(card, status))
    found = [
        button
        for button in buttons(card, attention, status.where_href, hidden=hidden)
        if button.action != "inspect"
        and not (button.href and button.href.split("?", 1)[0] in chat_paths)
    ]
    if hidden:
        found.append(BRING_BACK)
    return card, tuple(found)


async def chat_final_review(
    app: Any, templates: Any, chat_id: str, work_id: str | None
) -> str | None:
    """The final review of the Work a chat page was opened for, or "" (#5683).

    The Work page's own partial, for the page load and its stream alike: from the refresher's
    snapshot, or from the Work page's own shared build for a Work the front page has dropped,
    built only when a final review is stored for it. ``None`` when that build failed, so a
    stream leaves its page as it is. A chat that has left ``work_id`` shows nothing, never
    another Work's.
    """
    overview = getattr(getattr(app.state, "work_overview", None), "overview", None)
    if not work_id or overview is None or chat_work_id(app, chat_id, wanted=work_id) != work_id:
        return ""
    card = next((c for c in overview.cards if c.work_id == work_id), None)
    if card is None:
        from .routes_works import work_page_builds

        try:
            if not await asyncio.to_thread(app.state.db.has_final_review, work_id):
                return ""
            ref = WorkRef.from_work_id(work_id)
            build = await work_page_builds(app).current(app, ref, templates)
        except Exception:
            logger.exception("final review of %s could not be read", work_id)
            return None
        card = build.card if build is not None else None
    if card is None or not card.derived or not card.derived.final_reviews:
        return ""
    partial = templates.get_template("partials/work_final_review.html")
    return partial.render(card=card, review_place="chat").strip()


def note_work_opened(app: Any, work_id: str, at: datetime | None = None) -> bool:
    """The operator looked at this Work: it is no longer new on the front page (#2283).

    Opening its page counts, and so does opening the chat it opens into, which a phone's
    front-page row does instead of the page (#2512).

    The front page is rebuilt at once only when it shows this Work as new. Every open used
    to rebuild it, and that rebuild shares the one event loop the Work page itself is
    served from, so opening Works in turn slowed each other down (#2422). A Work that
    became new since the last build loses its mark at the next regular one.

    ``at`` is when it counts as opened, now by default: the deck chat's mark (#4928) gives
    the stop the owner was told of, so a stop after it stays new. False when nothing was
    recorded.
    """
    control = getattr(app.state, "control_db", None)
    if control is None or not control.note_work_opened([work_id], at or datetime.now(UTC)):
        return False
    service = getattr(app.state, "work_overview", None)
    if service is None or not hasattr(service, "refresh_soon"):
        return True
    overview = getattr(service, "overview", None)
    if overview is not None and not _shown_as_new(overview, work_id):
        return True
    service.refresh_soon()
    return True


def note_work_visited(app: Any, work_id: str) -> bool:
    """A person opened this Work, its page or a chat it opens into: Recently opened (#4962).

    Unlike ``note_work_opened`` nothing rebuilds the front page: the group is read fresh each
    time it is drawn (``opened_rows``). A visit that puts a new Work first asks the open
    front pages to redraw from the overview they have, so one still showing beside the Work
    (the columns layout) lists it at once; opening the same Work again sends nothing.
    """
    control = getattr(app.state, "control_db", None)
    writer = getattr(control, "note_work_visited", None)
    if writer is None:
        return False
    newest = control.works_visited(limit=1)
    if not writer(work_id, datetime.now(UTC)):
        return False
    if not newest or newest[0][0].casefold() != work_id.casefold():
        state = getattr(app.state, "app_state", None)
        bus = getattr(state, "bus", None)
        if bus is not None:
            bus.publish(WORKS_TOPIC)
    return True


def opened_rows(app: Any, overview: WorkOverview | None) -> tuple[FrontRow, ...]:
    """The front page's Recently opened rows (#4962), from one control-DB read."""
    control = getattr(app.state, "control_db", None)
    reader = getattr(control, "works_visited", None)
    if overview is None or reader is None:
        return ()
    # Every kept visit: a visited Work the page does not list is skipped, so however many of
    # the newest ones those are, an older visit to a listed Work still fills the group.
    visited = [work_id for work_id, _ in reader(limit=getattr(control, "WORK_VISITS_KEPT", 100))]
    return overview.front.opened(visited)


def _shown_as_new(overview: WorkOverview, work_id: str) -> bool:
    front = overview.front
    return any(
        row.unseen and row.card.work_id == work_id
        for row in (*front.needs_you, *front.needs_you_works, *front.stopped, *front.hidden)
    )


# How many Works the top bar's list shows before "+N more" (#3239).
NEEDS_YOU_MENU_LIMIT = 8
_EPOCH = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True)
class NeedsYouMenu:
    """The top bar's list (#3239): Needs you Works stopped since their page was last opened.

    The same rows as the front page's unseen marks, so the icon and the front page agree;
    a hidden Work (#2238) is not in Needs you and so not here either. A Work whose issue
    closed and only waits for a Finish is left out, here and on the phone (#3368): nothing is
    urgent about it, and the front page still lists it.
    """

    rows: tuple[FrontRow, ...] = ()
    new: int = 0  # every new Work, also the ones past ``NEEDS_YOU_MENU_LIMIT``
    total: int = 0  # everything in Needs you, for the footer link
    ids: tuple[str, ...] = ()  # every new Work's id, for "Mark all read" (#3246)
    # The Inbox link's count (#5349): the front page's Needs you rows, a folded parent once.
    inbox: int = 0

    @property
    def more(self) -> int:
        return self.new - len(self.rows)

    @property
    def signature(self) -> tuple:
        """What the list shows: a push is due only when this moved."""
        return (
            self.new,
            self.total,
            self.inbox,
            self.ids,
            tuple(
                (
                    row.card.work_id,
                    row.card.title,
                    row.attention.category if row.attention is not None else "",
                    row.stopped_at,
                )
                for row in self.rows
            ),
        )


def needs_you_menu(overview: WorkOverview | None, seen: Iterable[str] = ()) -> NeedsYouMenu:
    """The new Needs you Works, the most recent stop first (#3239).

    ``seen`` are Works just marked read from the list itself (#3246): the overview still
    shows them as new until its rebuild, so the reply to that press leaves them out.
    """
    if overview is None:
        return NeedsYouMenu()
    new = _new_needs_you(overview, set(seen))
    return NeedsYouMenu(
        tuple(new[:NEEDS_YOU_MENU_LIMIT]),
        len(new),
        len(overview.front.needs_you_works),
        tuple(row.card.work_id for row in new),
        len(overview.front.needs_you),
    )


def epic_asks(
    overview: WorkOverview,
    owner: Callable[[str], str | None],
    reachable: Callable[[str], bool],
    identity: Callable[[str], str] = lambda key: key,
) -> frozenset[str]:
    """The Works whose question reaches the person only through their epic (#5110): each
    stop the epic relay tells (``work_keeper.relay_chat``, the relay's own test): a
    sub-issue in Needs answer with a recorded stop that really asks (a box, or its chat's
    reply ending on a question, ``asked_questions``), under an open parent Work whose owning
    chat (``owner``, the chat ``epic_needs_messages`` tells, #5028) takes a message now
    (``reachable``) and is not one of the sub-issue's own chats (by durable ``identity``).
    That chat is told the question and asks the person itself, so the envelope, the phone,
    the deck chat's Needs you list and a needs-you wake-on leave the sub-issue out
    (``epic_asked``). Its own Work page and the front page's folded row still show it. A
    sub-issue whose epic has no chat that can be told is kept, so no question goes unseen."""
    from ..work_keeper import relay_chat

    parents = {child.casefold(): parent for child, parent in overview.open_parents.items()}
    if not parents:
        return frozenset()
    return frozenset(
        stop.work_id
        for stop in needs_you_stops(overview, identity)
        if (chat := relay_chat(stop, parents, owner, identity)[1]) and reachable(chat)
    )


def epic_asked(overview: Any) -> frozenset[str]:
    """The sub-issues an overview's epics ask the person about (``epic_asks``), if any."""
    return getattr(overview, "epic_asked", None) or frozenset()


def _new_needs_you(overview: WorkOverview, skip: set[str]) -> list[FrontRow]:
    skip = skip | epic_asked(overview)
    return sorted(
        (
            row for row in overview.front.needs_you_works
            if row.unseen and row.card.work_id not in skip and not _awaits_finish(row)
        ),
        key=lambda row: row.stopped_at or _EPOCH,
        reverse=True,
    )


def _awaits_finish(row: FrontRow) -> bool:
    return row.attention is not None and row.attention.category == ISSUE_CLOSED


# How many Works one pass pushes one by one; the rest go in one summary (#3348).
NEEDS_YOU_PUSH_LIMIT = 3
# How long a stop stays in the list before the phone is told (#4998): a Work that clears by
# itself within it (a turn ending as the next one starts) buzzes nobody. The owner's pick.
NEEDS_YOU_PUSH_HOLD = timedelta(seconds=10)


@dataclass(frozen=True)
class NeedsYouPush:
    """One phone notification: the top bar's row for a Work, or the summary past the limit."""

    title: str
    body: str
    url: str
    tag: str
    works: tuple[str, ...] = ()  # the Works it names: cleared once all left the list (#3365)


def needs_you_pushes(
    overview: WorkOverview,
    sent: set[tuple[str, str]] | None,
    *,
    muted: Callable[[str], bool] = lambda key: False,
    held: Collection[tuple[str, str]] = (),
) -> tuple[list[NeedsYouPush], set[tuple[str, str]]]:
    """The notifications owed for the top bar's list, and the stops to remember as told (#3348).

    A stop is a Work and when it entered its category: a Work new in the list since ``sent``
    is pushed once, and pushed again only when it stops anew. ``sent`` None is the first pass
    ever, which records the list unsent rather than buzz about every Work already in it. A
    Work whose chat holds a mute lease is remembered without a push. A degraded overview may
    have dropped Works for a pass, so it forgets none: one coming back is not news. A stop in
    ``held`` is still in its hold (#4998): neither pushed nor remembered, so a later pass that
    still lists it pushes it then.
    """
    stops = _needs_you_stops_by_key(overview)
    if sent is not None:
        stops = {stop: row for stop, row in stops.items() if stop in sent or stop not in held}
    kept = set(stops)
    if overview.degraded and sent is not None:
        kept |= sent
    if sent is None:
        return [], kept
    fresh = [
        row for stop, row in stops.items()
        if stop not in sent and not (row.card.chat_key and muted(row.card.chat_key))
    ]
    maps = wayfinder_maps(overview.front)
    pushes = [_needs_you_push(row, maps) for row in fresh[:NEEDS_YOU_PUSH_LIMIT]]
    if more := len(fresh) - len(pushes):
        title = "1 more Work needs you" if more == 1 else f"{more} more Works need you"
        rest = tuple(row.card.work_id for row in fresh[NEEDS_YOU_PUSH_LIMIT:])
        pushes.append(NeedsYouPush(title, "", "/", NEEDS_YOU_SUMMARY_TAG, rest))
    return pushes, kept


NEEDS_YOU_SUMMARY_TAG = "needs-you"


def _needs_you_stops_by_key(overview: WorkOverview) -> dict[tuple[str, str], FrontRow]:
    """The top bar's list by stop: a Work and when it entered its category (#3348)."""
    return {
        (row.card.work_id, row.stopped_at.isoformat() if row.stopped_at else ""): row
        for row in _new_needs_you(overview, set())
    }


def needs_you_holds(
    overview: WorkOverview,
    seen: dict[tuple[str, str], datetime],
    sent: Collection[tuple[str, str]] | None,
    now: datetime,
    hold: timedelta = NEEDS_YOU_PUSH_HOLD,
) -> tuple[set[tuple[str, str]], datetime | None]:
    """The list's stops still in their push hold, and when the first of them ends (#4998).

    ``seen`` holds when this process first saw each stop in the list, and is updated in
    place: a stop that left the list is dropped, so one coming back is held afresh. A stop
    already told about is never held. Kept in memory: a restart holds a stop at most once more.
    """
    current = set(_needs_you_stops_by_key(overview))
    if not overview.degraded:
        for stop in set(seen) - current:
            del seen[stop]
    held: set[tuple[str, str]] = set()
    for stop in current:
        if sent is not None and stop in sent:
            continue
        first = seen.setdefault(stop, now)
        if now < first + hold:
            held.add(stop)
    ends = [seen[stop] + hold for stop in held]
    if overview.degraded:
        # A stop the degraded pass dropped, not told yet, is looked at again a hold later:
        # its hold may have ended on this pass, which could not push it.
        missing = set(seen) - current - set(sent or ())
        ends += [now + hold for _ in missing][:1]
    return held, min(ends, default=None)


def _needs_you_push(row: FrontRow, maps: Sequence[wayfinder_map.Progress]) -> NeedsYouPush:
    """One Work's push. A wayfinder ticket's question names its map and the question, and
    opens the ticket's chat at its form (#3696); every other stop says its category."""
    card = row.card
    plan = map_for(maps, card.work_id)
    ticket = plan is not None and plan.work_id != card.work_id
    asked = wayfinder_map.question(row) if ticket else None
    if plan is not None and asked is not None:
        return NeedsYouPush(
            f"{plan.title} asks", asked.line, asked.href, f"work:{card.work_id}", (card.work_id,)
        )
    return NeedsYouPush(
        card.title,
        f"{row.attention.label if row.attention else 'Needs you'} · {row.source}",
        card.chat_href or card.href,
        f"work:{card.work_id}",
        (card.work_id,),
    )


def wayfinder_maps(front: Any) -> tuple[wayfinder_map.Progress, ...]:
    """Every wayfinder map's progress the front page holds (#3696), from its folded rows."""
    if front is None:
        return ()
    found: dict[str, wayfinder_map.Progress] = {}
    for row in front.rows:
        plan = getattr(row, "map", None)
        if plan is not None:
            found.setdefault(plan.work_id, plan)
    return tuple(found.values())


def map_for(
    maps: Sequence[wayfinder_map.Progress], work_id: str
) -> wayfinder_map.Progress | None:
    """The map a Work is, or is a ticket of, or None."""
    return next((plan for plan in maps if plan.holds(work_id)), None)


@dataclass(frozen=True)
class MapStrip:
    """What a wayfinder ticket's chat page shows of its map (#3696): the map, and the
    question Submit leads on to, None when this was the last one."""

    map: wayfinder_map.Progress
    next: wayfinder_map.Question | None


def chat_map_strip(app: Any, work_id: str | None) -> MapStrip | None:
    """The chat page's map strip for a ticket's chat, from the refresher's last overview; None
    for a chat whose Work is not a map's ticket, or before the first overview."""
    service = getattr(app.state, "work_overview", None)
    overview = getattr(service, "overview", None)
    if work_id is None or overview is None:
        return None
    plan = map_for(wayfinder_maps(getattr(overview, "front", None)), work_id)
    if plan is None or plan.work_id == work_id:
        return None
    return MapStrip(plan, plan.next_after(work_id))


def owner_in_chat(state: Any, request: WakeRequest) -> bool:
    """Whether the owner is in the chat a wait wakes (#3464): a page of it is open.

    The chat page holds its chat's topics only while shown, or while hidden in voice mode:
    ``base.html`` closes its streams once the page is hidden otherwise.
    """
    key = request.session_key
    return chat_has_page(state, (request.chat_id, key))


def chat_has_page(state: Any, keys: Iterable[str]) -> bool:
    """Whether a page of the chat any of ``keys`` names is open: shown, or hidden in
    voice mode (#3464). A chat ID, a session key or a leg's key all name it."""
    names = {name for key in keys if key for name in (key, state.chat_identity_key(key))}
    return any(state.bus.subscribers(chat_topic(each)) for each in names)


def voice_mode_on(state: Any, keys: Iterable[str]) -> bool:
    """Whether a page of the chat ``keys`` name has voice mode on (#3875): it said so
    with ``/api/voice/warm`` and not ``/end``, and a page of the chat is still open,
    so a tab closed without turning it off stops counting."""
    keys = tuple(key for key in keys if key)
    chat = {state.chat_identity_key(key) for key in keys}
    on = voice_helper.voice_on_keys()
    if not any(key in keys or state.chat_identity_key(key) in chat for key in on):
        return False
    return chat_has_page(state, keys)


def needs_you_stops(
    overview: WorkOverview, identity: Callable[[str], str] = lambda key: key
) -> list[NeedsYouStop]:
    """Every Work in Needs you, as a needs-you wake-on tells it (#3446).

    All of Needs you, not only the top bar's unseen rows: a chat relaying what needs the owner
    must hear of a Work the owner happened to open already. A row with no recorded stop has no
    time it entered, so it never counts as new. The reason is the chat's own question when one
    asks (a single waiting question leaves the row's words empty), and ``identity`` turns each
    of the Work's chat legs into the durable chat a registration is keyed by.
    """
    stops = []
    for row in overview.front.needs_you_works:
        if row.attention is None:
            continue
        card = row.card
        waiting = waiting_attention(card)
        asked = next((item.question for item in waiting if item.asks and item.question), "")
        questions = []
        if row.attention.category == NEEDS_ANSWER:
            questions = asked_questions(card, waiting, identity)
        asks, question, name, asker = questions[0] if questions else ("", "", "", "")
        legs = {card.chat_key or "", *(item.session_key for item in card.attention)} - {""}
        stop = NeedsYouStop(
            work_id=card.work_id,
            category=row.attention.category,
            label=row.attention.label,
            title=card.title,
            issue=card.source_label,
            issue_url=card.source_url,
            page=card.href,
            # A question is told in its own words or none: the others may be another chat's
            # (#5535 review 17).
            reason=question
            if asks
            else asked or card.question or row.attention.reason or row.reason,
            stopped_at=row.stopped_at.timestamp() if row.stopped_at is not None else 0.0,
            chats=tuple(sorted({identity(leg) for leg in legs})),
            asks=asks,
            question_key=name,
            asker=asker,
        )
        others = (
            replace(stop, asks=how, reason=words, question_key=key, asker=chat)
            for how, words, key, chat in questions[1:]
        )
        stops.append(replace(stop, also_asking=tuple(others)))
    return stops


def _question_name(item: Any) -> str:
    """The one name a chat's question is told by (#5535 review 9): its box's questions by
    their own ids, as the Work's own box names them, or its record's id for a question in its
    text. "" for one with no record yet (the next sweep of its chat stores it) and for a box
    the deck cannot read now, known only from the transcript: either would be told a second
    time once the record or the box is read."""
    key = item.question_key
    if not key or (key.startswith("chat:") and ":interaction:" in key):
        return ""
    return ",".join(item.question_ids) or key


def asked_questions(
    card: WorkCard, waiting: Sequence[Any], identity: Callable[[str], str] = lambda key: key
) -> list[tuple[str, str, str, str]]:
    """Each question a Work in Needs answer asks the person, as ``(asks, question, name,
    asker)``, the one its own stop tells first (``NeedsYouStop``). How it asks, its words, its
    name and its chat come from the same question (#5535 review 10), and each is told by
    itself (review 11).

    ``asks`` (#5060) is ``"box"`` for a question box that waits and ``"chat"`` for an open
    question a chat's last reply ends on. A chat's question with no name yet
    (``_question_name``) is left out: the person sees it on the front page until it has one.
    The name is never the time the Work stopped, so a stop re-dated by a flicker out of Needs
    answer is the same question; "" when only its words are known, for the owning chat's own
    question alone: a needs-you wait tells it, the epic relay does not (review 18).

    The Work's status (``card.derived``) speaks for its owning chat alone; every other chat's
    question stands beside it, whatever that status is."""
    from ..work_derived import asked_question

    derived = card.derived
    owner = identity(getattr(derived, "owner", "") or "")
    own: list[tuple[str, str, str, str]] = []
    others: list[tuple[str, str, str, str]] = []
    own_asks = False
    for item in waiting:
        if not item.asks:
            continue
        asker = identity(item.session_key)
        mine = bool(owner) and asker == owner
        own_asks = own_asks or mine
        if name := _question_name(item):
            asks = "chat" if item.answered_by_message else "box"
            (own if mine else others).append((asks, item.question, name, asker))
    if derived is None:
        # A chat's approval or other wait: ``card.question`` is only a sentence of its reply.
        return others
    if derived.kind == "asked_in_chat":
        # Its chat's card may hold the same question by its record: told by this name only.
        # ``at`` and the words come from the same reply, so the same words in a later turn are
        # a new question; with no time nothing tells the two apart, so it has no name.
        text, at = asked_question(derived.summary), getattr(derived, "at", None)
        timed = bool(text) and isinstance(at, datetime)
        name = f"text:{card.work_id}:{at.timestamp():.3f}:{text}" if timed else ""
        own = [("chat", text, name, owner)]
    elif derived.kind != "question" or getattr(derived, "approval_href", ""):
        # A Mac command waits on approval, a spec to approve or a failed live check on the
        # person's decision: the stop itself asks nothing.
        own = [("", "", "", "")]
    elif ids := ",".join(getattr(derived, "question_ids", ())):
        words = next((text for _, text, name, _ in own if name == ids), "")
        # Never ``card.question``: it is the last chat's to speak, not surely this one's.
        own = [("box", words or derived.summary, ids, owner)]
    elif not own_asks:
        own = [("box", derived.summary, "", owner)]  # the deck's own question to the person
    return own + [each for each in others if each[2] not in {name for _, _, name, _ in own}]


def needs_you_where(overview: WorkOverview) -> Callable[[str], str]:
    """Where each Work is now, by Work id, in a few words (#4358): its status line and its
    pull requests, for the note that tells a needs-you wait's chat a Work no longer needs the
    owner. "" for a Work the overview does not hold."""
    cards = {card.work_id: card for card in overview.cards}

    def where(work_id: str) -> str:
        card = cards.get(work_id)
        if card is None:
            return ""
        status = work_status(card)
        words = status.headline.strip()
        if status.summary.strip():
            words = f"{words} — {status.summary.strip()}" if words else status.summary.strip()
        pulls = ", ".join(
            f"#{output.number} {output.state or 'state unknown'}"
            + (" draft" if output.draft and output.is_open else "")
            for output in card.outputs
        )
        return f"{words}; pull requests {pulls}" if pulls else words

    return where


def needs_you_clears(
    overview: WorkOverview, showing: dict[str, set[str]], sent: Iterable[NeedsYouPush] = ()
) -> tuple[list[str], dict[str, set[str]]]:
    """The notifications to clear on every device, and the ones still showing (#3365).

    ``showing`` is what earlier passes sent, by tag, plus this pass's ``sent``: a newer push
    replaces its tag's notification, and a summary also keeps naming the Works it named
    before. A tag none of whose Works is new in the top bar's list any more — opened or
    marked read on any device, or out of Needs you — is cleared once and forgotten. Only a
    notification really sent is ever cleared: a push that closes nothing can make a phone
    show its own notice. A degraded pass may have dropped Works, so it clears none.
    """
    showing = {tag: set(works) for tag, works in showing.items()}
    for item in sent:
        kept = showing.get(item.tag, set()) if item.tag == NEEDS_YOU_SUMMARY_TAG else set()
        showing[item.tag] = kept | set(item.works)
    if overview.degraded:
        return [], showing
    new = {row.card.work_id for row in _new_needs_you(overview, set())}
    clears = sorted(tag for tag, works in showing.items() if not works & new)
    return clears, {tag: works for tag, works in showing.items() if tag not in clears}


# What ``population_rows`` calls a section; a Needs you row's bucket is its category instead.
POPULATION_SECTIONS = {
    "needs_you": "Needs you",
    "hidden": "Hidden",
    "active": "Active",
    "waiting": "Waiting",
    "live": "Live checking",
    "trying": "Waiting for a try",
    "testing": "In testing",
    "idle": "Starred, quiet",
    "finished": "Recently finished",
    "parked": "Parked",
    "folded": "Under its parent",
    "unlisted": "Not listed",
}


def needs_you_rows(
    overview: WorkOverview,
    repo: str | None = None,
    *,
    finish: bool = True,
    since: datetime | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """The front page's Needs you section as short rows to answer "do you need me?" from
    (#3773): one call for the deck chat, in the page's order, hidden Works left out.

    ``question`` is the card's own short line on a ``Needs answer`` row, never the whole
    question box. ``repo`` keeps one repository, compared case-insensitively.
    ``finish=False`` leaves out the rows that wait only for Finish (``Issue closed — finish
    it?``), which the deck chat does not read out (#4832).

    A parent row folded over a leading child (#3622) shows the child's attention, so the
    row names the child (``item.actor``, the Work its controls act on) and its parent as
    ``under``: a follow-up read of ``ref``'s question box then reads the right Work.

    ``since`` leaves out the rows that entered their current Needs you category before it
    (#4996: the deck chat names only what started waiting lately) and counts them instead:
    the second value is that count, 0 with no ``since``. A row whose stop is not known yet
    is kept, so nothing new is hidden for want of a date. With ``since`` a folded row is
    unfolded into its waiting Works, the one it shows first, each judged by its own stop:
    a child that started waiting today is listed even when the row shows an older one.
    """
    wanted = (repo or "").strip().lower()
    rows: list[dict[str, Any]] = []
    older = 0
    hidden = epic_asked(overview)
    for row_item in overview.front.needs_you:
        # A folded row led by a sub-issue its epic asks for (#5110) is unfolded, so the
        # parent's own stop, if any, is still listed.
        unfold = since is not None or row_item.actor.work_id in hidden
        for item, actor in _needs_you_members(row_item, unfold=unfold):
            if actor.work_id in hidden:
                continue
            ref = WorkRef.from_work_id(actor.work_id)
            if wanted and (ref is None or ref.repository != wanted):
                continue
            op = item.attention
            if not finish and op is not None and op.category == ISSUE_CLOSED:
                continue
            stopped = getattr(item, "stopped_at", None)
            if since is not None and stopped is not None and _utc(stopped) < _utc(since):
                older += 1
                continue
            row = {
                "ref": ref.source_key if ref is not None else actor.work_id,
                "title": actor.title,
                "waits_for": op.label if op is not None else item.status.headline,
            }
            if actor.work_id != row_item.card.work_id:
                parent = WorkRef.from_work_id(row_item.card.work_id)
                row["under"] = parent.source_key if parent is not None else row_item.card.work_id
            if op is not None and op.category == NEEDS_ANSWER and op.reason:
                row["question"] = op.reason
            rows.append(row)
    return rows, older


def _needs_you_members(row: Any, *, unfold: bool) -> list[tuple[Any, Any]]:
    """``(row, the Work it names)`` for one Needs you row: the row and its actor, or with
    ``unfold`` a folded row's own waiting Works (as ``needs_you_works`` picks them), the one
    it shows first (#4996)."""
    own = getattr(row, "own", None)
    if not unfold or own is None:
        return [(row, row.actor)]
    held = getattr(row, "held", frozenset())
    waiting = [
        member
        for member in (own, *getattr(row, "children", ()))
        if member.section == NEEDS_YOU and member.card.work_id not in held
    ]
    if not waiting:
        return [(row, row.actor)]
    lead = row.actor.work_id
    waiting.sort(key=lambda member: member.card.work_id != lead)
    return [(member, member.card) for member in waiting]


def envelope_rows(
    overview: WorkOverview | None, opened: dict[str, datetime] | None = None
) -> list[dict[str, Any]]:
    """The top bar's envelope as short rows for the deck chat (#4928): the new Needs you
    Works the owner has not opened since they stopped, newest first, every one of them (the
    list itself shows eight). Built by ``needs_you_menu``'s own filter over the same
    overview, so the two agree; reading them marks nothing seen.

    ``opened`` is the live opened record: a Work marked read since the overview was built
    is left out at once, as the top bar leaves out what its own Mark read just marked.

    Each row is one Work, as in the envelope: ``needs_you_works`` unfolds a parent's
    folded children (#3622), so a child that waits is its own row under its own id.
    ``waits_for`` is the row's own label, ``question`` the short line on a Needs answer row,
    and ``arrived_at`` when the Work stopped (UTC ISO), absent when no stop is known.
    ``work_id`` (what marking the row read writes) and ``stopped`` (the stop it marks read
    up to) are not for the reply.
    """
    rows: list[dict[str, Any]] = []
    opened = opened or {}
    for row in _new_needs_you(overview, set()) if overview is not None else ():
        card, op = row.card, row.attention
        seen_at = opened.get(card.work_id)
        if row.stopped_at is not None and seen_at is not None:
            if _utc(seen_at) >= _utc(row.stopped_at):
                continue
        ref = WorkRef.from_work_id(card.work_id)
        item: dict[str, Any] = {
            "ref": ref.source_key if ref is not None else card.work_id,
            "title": card.title,
            "waits_for": op.label if op is not None else "Needs you",
        }
        if op is not None and op.category == NEEDS_ANSWER and op.reason:
            item["question"] = op.reason
        if row.stopped_at is not None:
            item["arrived_at"] = _utc(row.stopped_at).isoformat()
        item["work_id"] = card.work_id
        item["stopped"] = row.stopped_at
        rows.append(item)
    return rows


def _utc(when: datetime) -> datetime:
    return when.astimezone(UTC) if when.tzinfo is not None else when.replace(tzinfo=UTC)


def population_rows(overview: WorkOverview) -> list[dict[str, Any]]:
    """One row per Work in an overview already built, as the front page shows it (#2250).

    Nothing is computed here: the section, the operator's category and actions, and the
    reason line are the ones the front-page row renders (``partials/work_front.html``). A
    Work the overview holds but no section lists (past a section's limit, or quiet) is a
    ``Not listed`` row, so a Work leaving the front page still shows in a comparison.
    """
    rows: list[dict[str, Any]] = []
    listed: set[str] = set()
    front = overview.front
    for section, items in (
        ("needs_you", front.needs_you),
        ("hidden", front.hidden),
        ("active", front.active),
        ("waiting", front.waiting),
        ("live", front.live),
        ("trying", front.trying),
        ("testing", front.testing),
        ("idle", front.idle),
        ("finished", front.finished),
        ("parked", front.parked),
    ):
        for item in items:
            op = item.attention
            listed.add(item.card.work_id)
            rows.append(
                {
                    "work_id": item.card.work_id,
                    "title": item.card.title,
                    "section": section,
                    "bucket": (
                        op.label if op is not None and section == "needs_you"
                        else POPULATION_SECTIONS[section]
                    ),
                    "attention": op.category if op is not None else "",
                    "headline": op.label if op is not None else item.status.headline,
                    "reason": op.reason if op is not None else item.reason,
                    "line": item.line,
                    # A Waiting for a try or In testing row's own buttons (#4210, #5225).
                    "actions": (
                        list(op.actions) if op is not None
                        else [button.action for button in item.tried]
                        if section in {"trying", "testing"} else []
                    ),
                }
            )
            # A sub-issue's Work folded into this parent row (#3622): listed under it.
            for child in item.children:
                if child.card.work_id in listed:
                    continue
                listed.add(child.card.work_id)
                rows.append(
                    {
                        "work_id": child.card.work_id,
                        "title": child.card.title,
                        "section": "folded",
                        "bucket": f"{POPULATION_SECTIONS['folded']} {item.card.work_id}",
                        "attention": (
                            child.attention.category if child.attention is not None else ""
                        ),
                        "headline": child.status.headline,
                        "reason": child.reason,
                        "line": child.line,
                        "actions": [],
                    }
                )
    for card in overview.cards:
        if card.work_id in listed:
            continue
        listed.add(card.work_id)
        rows.append(
            {
                "work_id": card.work_id,
                "title": card.title,
                "section": "unlisted",
                "bucket": POPULATION_SECTIONS["unlisted"],
                "attention": "",
                "headline": "",
                "reason": "",
                "line": "",
                "actions": [],
            }
        )
    return sorted(rows, key=lambda row: row["work_id"])


def unsized_pulls(cards: Sequence[WorkCard]) -> tuple[tuple[str, int, str], ...]:
    """Pull requests the deck holds a row for that does not carry the size yet (#2236), each
    with its head: a push drops the row's file list (#2331), and the backfill's once-an-hour
    retry is per head, so the next push is read again rather than waiting out the hour."""
    found = (
        (output.repository, output.number, output.head)
        for card in cards
        for output in card.outputs
        if output.state and output.repository and not output.file_list
    )
    return tuple(dict.fromkeys(found))


def other_deck_pulls(items: Sequence[OtherDeckWork]) -> tuple[tuple[str, int, str], ...]:
    """Another deck's pull requests whose row has no size yet, or no row at all (#3855).

    No chat of this deck registered them, so nothing else ever reads their row: the backfill
    reads it once, and again only when a push dropped its file list.
    """
    found = (
        (output.repository, output.number, output.head)
        for item in items
        for output in item.outputs
        if output.repository and not output.settled and not output.file_list
    )
    return tuple(dict.fromkeys(found))


def open_pull_rows(cards: Sequence[WorkCard]) -> tuple[tuple[str, int, str], ...]:
    """Listed Works' open pull requests, each with its head (#3217).

    Nothing else reads a Work's pull request again once its chat went quiet: a merge whose
    webhook never arrived (the repository's hook came later, a delivery was dropped) left the
    row open for good, and a finished Work with an open pull request reads its chat's next
    ending as one without a next step.
    """
    found = (
        (output.repository, output.number, output.head)
        for card in cards
        for output in card.outputs
        if output.is_open and output.repository
    )
    return tuple(dict.fromkeys(found))


def merge_watch_pulls(cards: Sequence[WorkCard]) -> tuple[tuple[str, int], ...]:
    """Open pull requests whose ``merge_checks`` row is worth reading: those with auto-merge
    on, for their required checks (#2275), and those a person may be offered Merge on — reviewed
    clean at their head, or at a head a review passed — for GitHub's merge answer (#2332)."""
    found = (
        (output.repository, output.number)
        for card in cards
        for output in card.outputs
        if output.repository and not output.settled and _merge_watched(card, output)
    )
    return tuple(dict.fromkeys(found))


def _merge_watched(card: WorkCard, output: Any) -> bool:
    if output.auto_merge:
        return True
    # A Work the deck runs itself is offered Merge by its own release (#3199): without this
    # none of its pull requests ever had a row.
    from ..work_derived import READY

    # A question over a ready pull request offers that Merge too (#4294).
    derived = card.derived
    offered = getattr(derived, "kind", "") == READY or getattr(derived, "ready_pr", None)
    return bool(offered) and bool(output.head)


def unresolved_issues(
    candidates: Sequence[Any], records: dict[str, dict], backlog: Any
) -> tuple[tuple[str, int], ...]:
    """Works whose issue record is closed without ``closedAt``, or missing for a Work no
    cached open-issue list vouches for (#2226)."""
    found = []
    for item in candidates:
        record = records.get(item.ref.work_id)
        if record is not None:
            if record.get("is_pr") or record.get("state") != "closed" or record.get("closedAt"):
                continue
        elif backlog is not None and backlog.issue(item.ref.repository, item.ref.number):
            continue
        found.append((item.ref.repository, item.ref.number))
    return tuple(found)


# The derived kinds of a deck-run Work whose chat has ended and nothing else is under way.
_ENDED_KINDS = frozenset(
    {"ended", "nudged", "unfinished", "review_queued", "review_stuck", "live_done"}
)
# The kinds a Work properly rests in (#2960): one of them clears the deck's request for a next
# step, so the next ending without one is asked about afresh. A running, stalled or died turn
# clears nothing: the answer to the request is still under way.
_RESTING_KINDS = frozenset(
    {
        "question",
        "waiting",
        "queued",
        "review",
        "ready",
        "closed",
        "finished",
        "scheduled",
        "pr_held",
        "pr_stuck",
        "live_failed",
        "not_live",
        "reviews_not_passed",
        "review_escalated",
        "spec_wait",
        "parked",
        "asked_in_chat",
        "testing",
    }
)


async def start_quiet_reviews(app: Any, cards: Sequence[WorkCard]) -> int:
    """Start a reviewer once on each review chat no reviewer ran on (#2960, part 2).

    The Agent review button, pressed by the deck: every ready head is reviewed by itself, so a
    quiet chat is not the owner's to notice. Once per chat; if that reviewer also leaves it
    quiet, the Work reads Needs retry and is reported as a bug. Returns how many started.

    At most one reviewer starts per pass, so the pass's own starts never refuse each other on
    "a new session is already starting" (#2967); the rest start on later passes.
    """
    from ..review_fallback import busy_refusal

    endings = getattr(app.state, "work_endings", None)
    fallback = getattr(app.state, "review_fallback", None)
    board = chat_board_service(app.state)
    if endings is None or fallback is None or board is None:
        return 0
    for card in cards:
        derived = getattr(card, "derived", None)
        chat = getattr(derived, "review_chat", None)
        if derived is None or derived.kind != "review_queued" or chat is None:
            continue
        if endings.review_started(chat):
            continue
        row = board.board.rows.get(chat)
        if row is None:
            continue
        # Written first: a crash between the two loses the retry, never doubles it.
        endings.record_review(chat)
        try:
            # The cap holds: the deck's retry is not a person's press.
            ok, note = await fallback.start_on(row, by_person=False)
        except Exception:  # noqa: BLE001 -- the Work then reads Needs retry, as a bug
            # It may have launched before failing, so the retry stays spent and nothing else
            # starts this pass.
            logger.warning(
                "work %s quiet review #%s: start failed", card.work_id, chat, exc_info=True
            )
            break
        if not ok and busy_refusal(note):
            # Only waiting for room, or for another start of that account to finish (#2964):
            # the next pass asks again, and the one retry is kept for a review that is really
            # quiet.
            endings.forget_review(chat)
            logger.info("work %s quiet review #%s: not yet (%s)", card.work_id, chat, note)
            continue
        if not ok:
            logger.info("work %s quiet review #%s: not started (%s)", card.work_id, chat, note)
            continue
        logger.info("work %s quiet review #%s: started a %s reviewer", card.work_id, chat, note)
        return 1
    return 0


# How many failed reads of an ended Work's issue hold it from being asked (#3144 review).
ENDING_REREAD_TRIES = 3
ENDING_REREAD_RETRY_S = 60.0


async def reread_ended_issues(
    app: Any, cards: Sequence[WorkCard], *, degraded: Sequence[str] = ()
) -> frozenset[str]:
    """Re-read the issue of each Work whose turn ended without a next step, once per ending
    (#3143); the Works read, which this pass must not ask or report.

    An errand Work produces no pull request, so nothing else re-reads it (#2947), and an agent
    that closed its issue as its last act reads as ended with a dropped ``closed`` delivery:
    it was asked for a next step, said the issue was closed, and was reported as a bug. One
    forced read per turn end; the next pass, which the publish starts, sees the close. A read
    that fails or reads nothing holds the Work too and is tried again on a later pass, up to
    ``ENDING_REREAD_TRIES`` times, so a GitHub outage cannot hold it for good (#3144 review).
    """
    refresh = getattr(getattr(app.state, "issues", None), "refresh_issue_records", None)
    if degraded or refresh is None:
        return frozenset()
    done = getattr(app.state, "work_ending_rereads", None)
    if done is None:
        done = app.state.work_ending_rereads = {}
    read: set[str] = set()
    for card in cards:
        derived = getattr(card, "derived", None)
        if derived is None or derived.at is None or card.work_state == "done":
            continue
        if derived.kind not in {"ended", "live_done"} and not (
            derived.kind == "unfinished" and derived.bug
        ):
            continue
        ref = WorkRef.from_work_id(card.work_id)
        if ref is None:
            continue
        # A merge checked live is read as its wait for the close starts, and once more before
        # the deck asks (#5033): a read right after the agent's close may not show it yet.
        ending = (derived.at, derived.kind == "live_done")
        at, failed = done.get(card.work_id, (None, 0))
        if at == ending and failed < 0:
            continue  # read for this turn end
        failed = failed if at == ending else 0
        if failed >= ENDING_REREAD_TRIES:
            continue  # asked from the cache as it is
        try:
            refreshed = await refresh([(ref.repository, ref.number)], limit=1)
        except Exception:  # noqa: BLE001 -- held, and tried again on a later pass
            logger.warning("work %s issue re-read failed", card.work_id, exc_info=True)
            refreshed = 0
        # Nothing read (no ``gh``, a failed fetch, another process's lease) is a failure too.
        done[card.work_id] = (ending, -1 if refreshed else failed + 1)
        read.add(card.work_id)
    if read:
        app.state.app_state.bus.publish(WORK_INPUTS_TOPIC)
    return frozenset(read)


def ask_for_next_steps(
    app: Any,
    cards: Sequence[WorkCard],
    *,
    degraded: Sequence[str] = (),
    held: Collection[str] = (),
) -> int:
    """Ask each deck-run Work whose turn ended without a next step for one, once (#2960).

    The ledger is written before the message is scheduled, and the message's id is the Work
    and turn end, so a pass repeated, or a crash in between, never asks twice. Returns how
    many were asked.

    A pass that failed a read (``degraded``) asks nothing, as ``work_bugs.report`` reports
    nothing: a timed-out job queue read gives no rows, so a Work whose tests are queued or
    running reads as ended, and four Works were asked at once that way (#3031). A restarting
    runtime shows no open question, so a Work waiting on one reads as ended too (#3487). The next
    pass, with its reads answered, asks any Work that really ended. A Work in ``held`` just
    had its issue re-read (``reread_ended_issues``), and waits for the pass that sees it.
    """
    if degraded:
        return 0
    from ..scheduled_messages import ScheduledMessage
    from ..work_derived import ENDING_SETTLE
    from ..work_endings import message_id
    from ..work_router import owner_of_issue

    endings = getattr(app.state, "work_endings", None)
    messages = getattr(app.state, "scheduled_messages", None)
    if endings is None or messages is None:
        return 0
    state = app.state.app_state
    asked = 0
    resting = []
    for card in cards:
        derived = getattr(card, "derived", None)
        if derived is None:
            continue
        if derived.kind in _RESTING_KINDS:
            resting.append(card.work_id)
            continue
        if derived.kind == "review_stuck":
            if derived.review_failed:
                asked += _tell_review_stuck(app, card, derived, messages)
            continue
        if derived.kind != "ended" or derived.at is None:
            continue
        if card.work_id in held:
            continue
        if datetime.now(UTC) < (getattr(derived, "ask_at", None) or derived.at + ENDING_SETTLE):
            # A person who stopped the turn may still be typing (#2965), and the deck's own
            # next message to a Work that rested until now may still be on its way (#4753).
            continue
        ref = WorkRef.from_work_id(card.work_id)
        owner = owner_of_issue(state, ref.repository, ref.number) if ref is not None else None
        if owner is None:
            continue
        try:
            text = _nudge_text(app, card, owner[1])
            if not text:
                continue
            endings.record(card.work_id, derived.at)
            key = message_id(card.work_id, derived.at)
            if not messages.exists(key):
                now = datetime.now(UTC)
                messages.schedule(
                    ScheduledMessage(
                        id=key,
                        chat_id=owner[0],
                        text=text,
                        due_at=now,
                        created_at=now,
                    )
                )
        except Exception:  # noqa: BLE001 -- the next pass, or the grace, covers it
            logger.warning("work %s next-step request failed", card.work_id, exc_info=True)
            continue
        asked += 1
        logger.info("work %s ended without a next step; asked its agent once", card.work_id)
    try:
        endings.forget(resting)
    except Exception:  # noqa: BLE001 -- forgotten on a later pass
        logger.warning("work endings ledger unwritable", exc_info=True)
    if asked:
        app.state.app_state.bus.publish(WORK_INPUTS_TOPIC)
    return asked


def _nudge_text(app: Any, card: WorkCard, ref: str) -> str:
    """The request a Work that ended without a next step is sent: the one ending that applies
    when the deck knows it (#2999, #4575), else the whole list."""
    from ..work_endings import (
        DESIGN_WAIT_NUDGE_TEXT,
        NUDGE_TEXT,
        PRE_REVIEW_NUDGE_TEXT,
        REVIEW_PASSED_NUDGE_TEXT,
    )

    held = [
        f"{output.repository}#{output.number}"
        for output in card.outputs
        # A draft waits on no checklist (#5184): ``pre-review-done`` would refuse it, and an
        # agent that turned it back on the owner's word was told to start its review.
        if not output.settled
        and not (output.draft and output.is_open)
        and _held_for_agent(app, output.repository, output.number)
    ]
    if held:
        bodies = " or ".join(f'`{{"pull_request": "{pull}"}}`' for pull in held)
        waiting = _design_waits(app, card.work_id)
        if waiting is None:
            return ""
        text = DESIGN_WAIT_NUDGE_TEXT if waiting else PRE_REVIEW_NUDGE_TEXT
        return text.format(ref=ref, pulls=", ".join(held), bodies=bodies)
    if _waiting_on_tests(app, card.work_id):
        return REVIEW_PASSED_NUDGE_TEXT.format(ref=ref)
    return NUDGE_TEXT.format(ref=ref)


def _tell_review_stuck(app: Any, card: WorkCard, derived: Any, messages: Any) -> int:
    """Tell the Work's chat once that its review stopped with no verdict, and why (#3356).

    The deck already spent its own reviewer on the chat, so nothing else starts one; without
    this the Work chat waited on a verdict that was never coming. Keyed by the review chat, so
    a repeated pass, or a crash after scheduling, never tells twice. Returns 1 when told.
    """
    from ..scheduled_messages import ScheduledMessage
    from ..work_endings import REVIEW_STUCK_TEXT, review_stuck_id, review_stuck_reasons
    from ..work_router import owner_of_issue

    chat = getattr(derived, "review_chat", None)
    ref = WorkRef.from_work_id(card.work_id)
    if chat is None or ref is None:
        return 0
    owner = owner_of_issue(app.state.app_state, ref.repository, ref.number)
    if owner is None:
        return 0
    key = review_stuck_id(card.work_id, chat)
    try:
        if messages.exists(key):
            return 0
        service = chat_board_service(app.state)
        reasons = service.board.block_reasons(chat) if service is not None else ()
        row = service.board.rows.get(chat) if service is not None else None
        now = datetime.now(UTC)
        messages.schedule(
            ScheduledMessage(
                id=key,
                chat_id=owner[0],
                text=REVIEW_STUCK_TEXT.format(
                    pr=derived.pr,
                    ref=owner[1],
                    chat=(row.url if row is not None and row.url else f"#{chat}"),
                    reasons=review_stuck_reasons(reasons),
                ),
                due_at=now,
                created_at=now,
            )
        )
    except Exception:  # noqa: BLE001 -- the next pass tells it
        logger.warning("work %s stuck-review message failed", card.work_id, exc_info=True)
        return 0
    logger.info("work %s review #%s stopped with no verdict; told its agent", card.work_id, chat)
    return 1


def stopped_open_issues(
    cards: Sequence[WorkCard], facts: Mapping[str, WorkFacts]
) -> tuple[tuple[str, int], ...]:
    """Deck-run Works whose chat stopped while their cached issue still reads open (#2960).

    The deck hears a close only from the ``issues`` ``closed`` delivery; one that never came
    left a Work its agent had closed in Needs you as Stopped. The overview's backfill re-reads
    these, each at most once per ``BACKFILL_RETRY_S``, so a missed close corrects itself
    without a page being opened (#2947 covers only an opened page with every PR settled).
    """
    found = []
    for card in cards:
        derived = getattr(card, "derived", None)
        if derived is None or derived.kind not in _ENDED_KINDS:
            continue
        record = getattr(facts.get(card.work_id), "record", None)
        if not record or record.get("is_pr") or record.get("state") != "open":
            continue
        ref = WorkRef.from_work_id(card.work_id)
        if ref is not None:
            found.append((ref.repository, ref.number))
    return tuple(found)


async def _tree_parents(
    app: Any,
    snapshot: _Pass,
    shown: Sequence[WorkCandidate],
    candidates: Sequence[WorkCandidate],
    facts: dict[str, WorkFacts],
) -> tuple[dict[str, str], tuple[WorkCandidate, ...]]:
    """Each Work's parent Work id, and the parents to build only for their children (#3622).

    A shown Work's ancestors join the pass however quiet they are, so its row has a parent
    row to fold into: a candidate the front page did not pick, else one built from its issue
    alone, whose facts are gathered here and added to ``facts``. Walked a level per round,
    since a parent's own parent is known only from its record. No GitHub call.
    """
    by_id = {item.ref.work_id: item for item in candidates}
    listed = {item.ref.work_id for item in shown}
    parents = work_tree.parents_of(
        {work_id: item.record for work_id, item in facts.items() if item.record}
    )
    added: dict[str, WorkCandidate] = {}
    for _ in range(work_tree.MAX_DEPTH):
        wanted = {
            ancestor
            for work_id in (*listed, *added)
            for ancestor in work_tree.ancestors(work_id, parents)
            if ancestor not in listed and ancestor not in added
        }
        if not wanted:
            break
        fresh = []
        for work_id in sorted(wanted):
            item = by_id.get(work_id)
            if item is None:
                ref = parse_work_id(work_id)
                if ref is None:
                    continue
                item = WorkCandidate(ref, None, None, False)
                fresh.append(item)
            added[work_id] = item
        if fresh:
            more = await asyncio.to_thread(
                functools.partial(gather_facts, app, snapshot, fresh, strict=True)
            )
            facts.update(more)
            parents.update(
                work_tree.parents_of(
                    {work_id: item.record for work_id, item in more.items() if item.record}
                )
            )
    return parents, tuple(added.values())


def _tree_record_ids(
    shown: Sequence[WorkCandidate], parents: Mapping[str, str], facts: Mapping[str, WorkFacts]
) -> set[str]:
    """The issues whose records a tree on the front page reads (#3622): every shown Work's
    ancestors, and every shown Work with sub-issues of its own, whose count a closed child
    moves even when none of its children is listed."""
    found = {
        ancestor for item in shown for ancestor in work_tree.ancestors(item.ref.work_id, parents)
    }
    for item in shown:
        held = facts.get(item.ref.work_id)
        if held is not None and work_tree.sub_issue_counts(held.record) is not None:
            found.add(item.ref.work_id)
    return found


# At most this many parent issues are read from GitHub per overview pass (#3622).
TREE_REFRESH_LIMIT = 10


def _refresh_tree_records(app: Any, work_ids: Collection[str]) -> None:
    """Read the parent issues' records that are missing or stale, off the pass (#3622).

    A parent first named by a child's record has none until something reads it, and its
    sub-issue counts move only when it is read again after a child closes. Read on the open
    TTL even when closed (``refresh_tree_records``): live, a read seconds after a link got
    GitHub's old count. Each costs at most one read per open TTL; a read rebuilds the
    overview. One at a time.
    """
    refresh = getattr(getattr(app.state, "issues", None), "refresh_tree_records", None)
    running = getattr(app.state, "tree_refresh", None)
    if refresh is None or not work_ids or (running is not None and not running.done()):
        return
    refs = [
        (ref.repository, ref.number)
        for ref in (parse_work_id(work_id) for work_id in sorted(work_ids))
        if ref is not None
    ]

    async def run() -> None:
        try:
            read = await refresh(refs, limit=TREE_REFRESH_LIMIT)
        except Exception:  # noqa: BLE001 -- the rows draw from the cache as it is
            logger.warning("parent issue records could not be refreshed", exc_info=True)
            return
        if read:
            app.state.app_state.bus.publish(WORK_INPUTS_TOPIC)

    app.state.tree_refresh = asyncio.get_running_loop().create_task(run())


def _parse_time(value: str | None) -> datetime | None:
    try:
        when = datetime.fromisoformat(value) if value else None
    except ValueError:
        return None
    return when.replace(tzinfo=UTC) if when is not None and when.tzinfo is None else when


def _end_hides(
    app: Any, hidden: frozenset[str], ended: frozenset[str], read: Mapping[str, str]
) -> frozenset[str]:
    """End the hides of parent rows a child newly needs the owner in (#3622).

    Only the hide this pass read ends (``read``: its ``hidden_at``): a Later pressed since
    is the person's newer choice and stays (#5341).
    """
    control = getattr(app.state, "control_db", None)
    for work_id in ended:
        logger.info("hidden Work %s came back: a sub-issue's Work needs you", work_id)
        if control is not None:
            control.unhide_work(work_id, read.get(work_id))
    return hidden - ended


async def _work_candidates(app: Any, snapshot: _Pass, queue: Sequence[dict]) -> Sequence[Any]:
    """Every Work the dashboard builds this pass, the front page's and ``pull_work``'s alike."""
    return work_candidates(
        snapshot.state,
        snapshot.projection,
        owned_insights=snapshot.owned,
        legs_by_chat=snapshot.legs,
        current_work_ids=(
            await current_work_ids(app, queue)
            | waiting_work_ids(
                app,
                snapshot.projection,
                waits=getattr(snapshot, "waits", None),
                chats=snapshot.chats,
            )
        ),
        # A starred Work stays built, like one waiting for Finish, so it stays on the Starred
        # list however long it sits quiet (#4121). So does one asking a person to try it, as
        # Waiting for a try has no time limit (#4210, #5325); a closed one is left out later.
        awaiting_work_ids=(
            await asyncio.to_thread(awaiting_work_ids, app)
            | await asyncio.to_thread(starred_works, app)
            | frozenset(await asyncio.to_thread(try_wait_checks, app))
        ),
        presentation=snapshot.presentation,
        let_go=_let_go_works(app),
        # Read off the loop with the pass: ``deck_claims`` reads files (#4845).
        unstarted=(
            snapshot.unstarted
            if getattr(snapshot, "unstarted", None) is not None
            else await asyncio.to_thread(
                unstarted_issues,
                snapshot.backlog,
                now=datetime.now(UTC),
                mine=getattr(app.state, "deck_claims", None),
            )
        ),
    )


def _continued(item: Any, candidate: Any, now: datetime) -> bool:
    """A Work that finished before ``RECENT_WORK`` and is shown because a chat carried on in it
    since, within ``RECENT_WORK`` (``front_page_works``)."""
    if candidate is None or item.finished_at is None or now - item.finished_at <= RECENT_WORK:
        return False
    continued = continued_at(item.finished_at, candidate.last_activity)
    return continued is not None and now - continued <= RECENT_WORK


def _let_go_works(app: Any) -> dict[str, Any]:
    """The recently finished Works whose chats the live window may have let go, as the last
    pass built them (#3189); ``_publish_live_works`` keeps them."""
    remembered = getattr(app.state, "let_go_works", None) or {}
    return {work_id: candidate for work_id, (candidate, _) in remembered.items()}


async def pull_work(app: Any, repository: str, number: int) -> tuple[str, tuple[str, ...]] | None:
    """The one Work whose outputs include this pull request, as its issue and open pull
    requests (``owner/repo#n``), or None when no Work — or more than one — claims it (#2640).

    The poller's review path asks this for a pull request GitHub links to no issue: one that
    says ``Part of owner/issues#530`` belongs to that Work on the deck (its card's pull request,
    or a chat's registration) and nowhere on GitHub. The pull requests are the ones the Work
    page's review button passes, so both reviews list the same Work. The issue is spelt the
    way GitHub spells it when the deck holds its record, because it titles the chat.

    A review asked for by the Work's issue itself finds that Work too (#2684), so a chat opened
    with `agentdeck chat-review owner/issues#530` lists the pull requests the Work's chats
    registered, not only the ones GitHub links to the issue.
    """
    snapshot = gather_pass(app)
    candidates = await _work_candidates(app, snapshot, await runtime_queue(app))
    facts = await asyncio.to_thread(gather_facts, app, snapshot, candidates)
    wanted = (repository.lower(), number)
    found = [
        item
        for item in facts.values()
        if item.ref is not None
        and (
            (item.ref.repository.lower(), item.ref.number) == wanted
            or any((o.repository.lower(), o.number) == wanted for o in item.outputs)
        )
    ]
    if len(found) != 1:
        return None
    item = found[0]
    issue = f"{item.ref.repository}#{item.ref.number}"
    try:
        spelt = review_refs.normalise(str((item.record or {}).get("url") or ""))
    except review_refs.ReviewError:
        spelt = None
    if spelt is not None and f"{spelt[0]}#{spelt[1]}".lower() == issue.lower():
        issue = f"{spelt[0]}#{spelt[1]}"
    pulls = tuple(f"{o.repository}#{o.number}" for o in item.outputs if not o.settled)
    return issue, pulls


def _note_interactions_unknown(app: Any) -> None:
    """Mark the pass degraded while any account's runtime cannot say what it asks (#3487).

    A restarting runtime answers no open question for any chat, so each Work waiting on
    one read as ended and was asked for a next step, which cut its question off. Checked
    for the whole pass, not per card, since a card cached from an earlier pass is not
    rebuilt; before the cards and after them, as the runtime can go down in between.
    """
    from ..providers import PROVIDERS

    for account in getattr(getattr(app.state, "assistant", None), "accounts", None) or ():
        provider = PROVIDERS.get(account.provider_id)
        if provider is not None and provider.interactions_unknown(account):
            _degraded("runtime_interactions")
            return


async def load_work_overview(
    app: Any, *, now: datetime | None = None, changed_since: datetime | None = None
) -> WorkOverview:
    """Every dashboard Work card and the chats outside every Work, from one pass."""
    degraded: list[str] = []
    token = _DEGRADED.set(degraded)
    repos = _PASS_REPOS.set({})
    wanted: list[row_counts.Wanted] = []
    counts = _PASS_COUNTS.set(wanted)
    try:
        overview = await _load_work_overview(
            app, now=now or datetime.now(UTC), degraded=degraded, changed_since=changed_since
        )
    finally:
        _PASS_COUNTS.reset(counts)
        _PASS_REPOS.reset(repos)
        _DEGRADED.reset(token)
    # Counted in the background; a count that lands rebuilds the overview (#4812).
    row_counts.ROW_COUNTS.offer(app, wanted)
    return overview


async def _kept_tries(
    app: Any,
    snapshot: _Pass,
    selection: Any,
    tries: frozenset[str],
    facts: Mapping[str, WorkFacts],
    queue_rows: Any,
    *,
    now: datetime,
) -> tuple[Any, ...]:
    """``selection``'s Works, less each one shown only for its try that no longer waits for one.

    Waiting for a try has no time limit (#4210, #5325), so a Work whose live check asks a person
    to try it is built however long its chats are quiet. Its card's status decides whether it
    still waits: one that moved on (a new question, a reopen with no merge this round) goes
    back to being archived rather than standing in another group weeks later.
    """
    archived = {item.ref.work_id for item in selection.buckets.archived}
    kept = []
    for item in selection.shown:
        work_id = item.ref.work_id
        if work_id in tries and work_id in archived:
            card, _ = _cached_card(
                app,
                snapshot,
                item.ref,
                item.work,
                hydrated=False,
                now=now,
                jobs=queue_rows.for_work(work_id),
                claims=(),
                facts=facts[work_id],
            )
            if getattr(card.derived, "kind", "") != TRY_WAIT:
                continue
            await asyncio.sleep(0)
        kept.append(item)
    return tuple(kept)


async def _load_work_overview(
    app: Any, *, now: datetime, degraded: list[str], changed_since: datetime | None = None
) -> WorkOverview:
    snapshot = await gather_pass_off_loop(app)
    _note_interactions_unknown(app)
    queue = await runtime_queue(app)
    candidates = await _work_candidates(app, snapshot, queue)
    facts = await asyncio.to_thread(
        functools.partial(gather_facts, app, snapshot, candidates, strict=True)
    )
    await asyncio.to_thread(_note_awaiting, app, facts)
    _publish_live_works(app, snapshot, facts, candidates, now=now)
    finished_at = {
        work_id: item.finished_at for work_id, item in facts.items() if item.finished_at is not None
    }
    awaiting = frozenset(
        work_id
        for work_id, item in facts.items()
        if item.awaiting_finish or item.starred
    )
    tries = frozenset(work_id for work_id, item in facts.items() if item.try_wait)
    selection = front_page_works(
        candidates, now=now, finished_at=finished_at, awaiting=awaiting | tries
    )
    # Each queue row by its Work, from one walk of the queue (#2841): the whole queue scanned
    # again for every card was much of a pass's time on a deck with a long job history.
    queue_rows = WorkRows(queue)
    shown = await _kept_tries(
        app, snapshot, selection, tries - awaiting, facts, queue_rows, now=now
    )
    # The parent issues the shown Works fold into (#3622): each is built too, and the ones
    # listed only for their children (``tree_only``) are kept out of everything per-Work.
    parents, tree_only = await _tree_parents(app, snapshot, shown, candidates, facts)
    await asyncio.to_thread(give_emojis, app, facts)
    _refresh_tree_records(app, _tree_record_ids(shown, parents, facts))
    shown = (*shown, *tree_only)
    tree_ids = frozenset(item.ref.work_id for item in tree_only)
    counts = {
        work_id: found
        for work_id, item in facts.items()
        if (found := work_tree.sub_issue_counts(item.record)) is not None
    }
    db_path = _db_path(app)

    # 1. Classify every sectioned Work cheaply (#2219): candidate facts, owned attention,
    #    finish times and the live queue. No workspace claims per Work, and no retained job
    #    evidence: neither moves a Work between sections.

    def light(item: Any) -> tuple[WorkCard, FrontRow]:
        card, _ = _cached_card(
            app,
            snapshot,
            item.ref,
            item.work,
            hydrated=False,
            now=now,
            jobs=queue_rows.for_work(item.ref.work_id),
            claims=(),
            facts=facts[item.ref.work_id],
        )
        return card, front_row(card, current=item.live)

    built: dict[str, tuple[WorkCard, FrontRow]] = {}
    for item in shown:
        built[item.ref.work_id] = light(item)
        # Let a waiting page request in between cards: a pass is pure work on the event loop,
        # and one long run of it held every request behind it for up to a second (#2841).
        await asyncio.sleep(0)
    hides = await asyncio.to_thread(
        _hidden_works, app, {work_id: card for work_id, (card, _) in built.items()}
    )
    hidden = frozenset(hides)

    def folded(rows: Sequence[FrontRow]) -> list[FrontRow]:
        return work_tree.fold(
            rows, parents=parents, counts=counts, hidden=hidden, tree_only=tree_ids
        )

    classified = front_sections(
        folded([row for _, row in built.values()]),
        now=now,
        max_active=MAX_DASHBOARD_WORKS,
        hidden=hidden,
    )
    # 2. The section policy decides what is listed: every Needs you row, Active and Recently
    #    finished up to their limits. 3. Only those rows are hydrated with their claims and
    #    their retained evidence (#2148).
    listed = list(
        dict.fromkeys(
            item.card.work_id
            for row in (
                *classified.needs_you,
                *classified.hidden,
                *classified.active,
                *classified.idle,
                *classified.finished,
            )
            # A parent row draws its children's state, so they are hydrated with it (#3622).
            for item in (row, *row.children)
        )
    )
    jobs = WorkRows(await runtime_jobs(app, listed, queue=queue))
    stores = await asyncio.to_thread(_read_claims, db_path, listed)
    by_id = {item.ref.work_id: item for item in shown}
    for work_id in listed:
        item = by_id[work_id]
        card, _ = _cached_card(
            app,
            snapshot,
            item.ref,
            item.work,
            hydrated=True,
            now=now,
            jobs=jobs.for_work(work_id),
            claims=stores.get(work_id, []),
            facts=facts[work_id],
        )
        built[work_id] = (card, front_row(card, current=item.live))
        await asyncio.sleep(0)
    cards = [built[item.ref.work_id][0] for item in shown if item.ref.work_id not in tree_ids]
    # A Work this pass no longer builds keeps no card in the cache (#2865).
    card_cache = getattr(app.state, "work_card_cache", None)
    if card_cache:
        for key in [key for key in card_cache if key[0] not in built]:
            del card_cache[key]
    await start_quiet_reviews(
        app, [built[work_id][0] for work_id in built if work_id not in tree_ids]
    )
    rows = await asyncio.to_thread(
        _mark_stops,
        app,
        [built[item.ref.work_id][1] for item in shown if item.ref.work_id not in tree_ids],
        now,
        changed_since,
    )
    tree_rows = [built[work_id][1] for work_id in tree_ids]
    # Another deck's Works (#3834), this deck's own former ones among them: one whose issue
    # went to another deck while its chat ran here leaves this deck's own sections for that
    # list, as its Work page shows it read only (#4450). Kept in Needs you, it could be
    # neither answered nor hidden there, and its stopped chat read as a bug.
    elsewhere = tuple(
        other_deck_works(snapshot.backlog, now=now, mine=getattr(app.state, "deck_claims", None))
    )
    theirs = {item.work_id for item in elsewhere}
    rows = own_rows(app, rows, theirs)
    tree_rows = own_rows(app, tree_rows, theirs)
    # A child that newly needs the owner brings back the parent row hiding it (#3622).
    ended = work_tree.hides_ended(
        [*rows, *tree_rows],
        parents=parents,
        hidden_at={work_id: _parse_time(item.hidden_at) for work_id, item in hides.items()},
    )
    if ended:
        read = {work_id: item.hidden_at for work_id, item in hides.items()}
        hidden = await asyncio.to_thread(_end_hides, app, hidden, ended, read)
    board = snapshot.board
    if board is not None and not getattr(board, "complete", True):
        _degraded("board_incomplete")
    _note_interactions_unknown(app)  # again: the runtime may have gone during the pass
    await asyncio.to_thread(
        _log_status, app, rows, now, hidden=hidden, degraded=tuple(degraded)
    )
    designs = getattr(snapshot, "designs", None)
    uncertain = frozenset(
        f"github_issue:{issue}" for issue in (designs.unknown if designs else ())
    )
    known = [row for row in rows if row.card.work_id not in uncertain] if uncertain else rows
    await asyncio.to_thread(_report_bugs, app, known, board, now, tuple(degraded))
    states = snapshot.insight_states
    other, other_hidden = other_activity(
        snapshot.state,
        snapshot.projection,
        now=now,
        attention_keys={
            insight.session_key: states.get(insight.session_key, insight.kind)
            for insight in snapshot.insights
        },
        chats=snapshot.chats,
        presentation=snapshot.presentation,
    )
    records = {work_id: item.record for work_id, item in facts.items() if item.record is not None}
    other_decks = dress_other_decks(app, elsewhere, snapshot.backlog)
    listed_cards = [built[work_id][0] for work_id in listed]
    overview = WorkOverview(
        tuple(cards),
        0,
        other,
        other_hidden,
        other_decks=other_decks,
        front=front_sections(
            folded([*rows, *tree_rows]), now=now, max_active=MAX_DASHBOARD_WORKS, hidden=hidden
        ),
        unresolved=(
            *unresolved_issues(candidates, records, snapshot.backlog),
            *stopped_open_issues(cards, facts),
        ),
        # Another deck's pull requests are sized and kept current like your own (#3855), but
        # never merge-watched: this deck merges none of them.
        unsized=tuple(
            dict.fromkeys((*unsized_pulls(listed_cards), *other_deck_pulls(other_decks)))
        ),
        open_rows=open_pull_rows([*listed_cards, *other_decks]),
        merge_watch=merge_watch_pulls(listed_cards),
        work_chat_ids=owned_chat_ids(snapshot.projection),
        projection=snapshot.projection,
        degraded=tuple(degraded),
        design_unknown=uncertain,
        open_parents=open_parents(parents, facts),
        closed_parents=open_parents(parents, facts, state="closed"),
        hidden_until=soonest_until(
            (item for work_id, item in hides.items() if work_id in hidden), now
        ),
    )
    # A Work put off with Later says on its Hidden row when it comes back (#5341); the time
    # is on the row so that its revision, and with it every cache and stub, follows it.
    back_at = {
        work_id: moment
        for work_id, item in hides.items()
        if work_id in hidden and (moment := item.until_time()) is not None
    }
    if back_at:
        rows = tuple(
            replace(row, back_at=back_at[row.card.work_id])
            if row.card.work_id in back_at
            else row
            for row in overview.front.hidden
        )
        overview = replace(overview, front=replace(overview.front, hidden=rows))
    return replace(overview, epic_asked=_epic_asked_now(app, overview, snapshot.projection))


def _epic_asked_now(app: Any, overview: WorkOverview, projection: Any) -> frozenset[str]:
    """``epic_asks`` with this deck's chats: the owner the epic relay tells, and whether
    its current leg takes a message now. A failure hides nothing."""
    from ..work_router import owner_of_issue

    state = app.state.app_state
    can_send = _can_send(app)

    def owner(work_id: str) -> str | None:
        ref = parse_work_id(work_id)
        found = owner_of_issue(state, ref.repository, ref.number, projection) if ref else None
        return found[0] if found else None

    def reachable(chat_id: str) -> bool:
        chat = state.chat_by_id(chat_id)
        session = state.current_session_for_chat(chat) if chat is not None else None
        session = session or state.sessions.get(chat_id)
        return session is not None and can_send(session.key)

    try:
        return epic_asks(
            overview, owner, reachable, getattr(state, "chat_identity_key", None) or str
        )
    except Exception:  # noqa: BLE001 -- shown on its own rather than lost
        logger.warning("epic-asked sub-issues failed", exc_info=True)
        return frozenset()


def open_parents(
    parents: Mapping[str, str], facts: Mapping[str, Any], state: str = "open"
) -> dict[str, str]:
    """Each Work's parent, where the parent's issue record is read and open (#5028), or in
    the ``state`` given: a parent whose record is not read is in neither (#5136)."""
    found = {}
    for work_id, parent in parents.items():
        record = getattr(facts.get(parent), "record", None)
        if isinstance(record, Mapping) and str(record.get("state") or "").lower() == state:
            found[work_id] = parent
    return found


class WorkOverviewService:
    """Keeps the dashboard's Work overview current and says when it changed.

    Event-driven (ADR 0007, #2865): a pass runs when something a card reads changed —
    a chat (``sessions``), Deckhand (``assistant``), the poller board (``board``), the
    runtime's Runs and queue (``runtime``, ``jobs``), a review verdict (``reviews``) or the
    chat board — or when a card's clock-derived state falls due (``time_deadline``). And
    only while a dashboard is connected to ``works``: with nobody watching, a change just
    marks the overview stale, and the next page that connects or loads gets it rebuilt.
    """

    # The changes a card can read; see the class docstring.
    TOPICS = (
        "sessions",
        "assistant",
        "attention_reports",  # a chat marking itself waiting for a person (#3106)
        "mac_runner",  # the Mac's waiting count, a mark-less wait's evidence (#5155)
        "jobs",
        BOARD_TOPIC,
        RUNTIME_TOPIC,
        REVIEWS_TOPIC,
        CHAT_BOARD_TOPIC,
        WORK_INPUTS_TOPIC,
        CHAT_NOTES_TOPIC,  # the agent's own comment, a spec-only Work's posted spec (#3247)
    )
    # The issue-record backfill (#2226): at most this many GitHub reads per this many
    # seconds, so thousands of records cached before ``closedAt`` never become a burst.
    BACKFILL_MAX = 4
    BACKFILL_EVERY_S = 60.0
    # An issue tried once waits this long before it is tried again, so one that cannot be
    # read never holds the few slots against the rest.
    BACKFILL_RETRY_S = 3600.0
    # An open pull request's cached row older than this is read again by the same backfill
    # (#3217): a webhook rewrites a moving one within seconds, so only a missed one ages out.
    OPEN_ROW_STALE_S = 3600.0
    DEBOUNCE_S = 1.0  # a burst of session changes becomes one rebuild
    # A working chat publishes on every write; the cards need at most one pass per this.
    MIN_INTERVAL_S = 3.0
    # A failed rebuild is tried again after this long, doubling up to the cap, while a
    # dashboard is open; with none open the kept stale marker makes the next connect retry.
    RETRY_MIN_S = 5.0
    RETRY_MAX_S = 300.0
    # With only a phone push listening, a card's clock-derived state rebuilds at most this
    # often (#3348): enough to buzz on a timed stop, without a page's every-change rate.
    PHONE_CLOCK_MIN_S = 300.0

    def __init__(self, app: Any) -> None:
        self._app = app
        self.overview: WorkOverview | None = None
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        # Deployed Works waiting for a try, which unblock what they block (#4384).
        self.try_waits = TryWaits(app, self._lock)
        self._backfilled_at: float | None = None
        # ``("issue" | "pull", (repository, number))`` -> when it was last tried.
        self._backfill_tried: dict[tuple[str, tuple[str, int]], float] = {}
        self._merges_checked_at: float | None = None
        # The conflicting heads each Work's release was last asked about (#4217).
        self._conflicts_told: dict[str, tuple[str, ...]] = {}
        self._soon: asyncio.Task | None = None
        # A rebuild was asked for while ``_soon`` ran (#3328): that one owes another pass.
        self._again = False
        # Something a card reads changed since the overview was built.
        self._stale = True
        # When the first change since the last build arrived (wall clock), so a Work that
        # stopped while nobody watched is dated inside that gap, not at the next connect.
        self._stale_since: datetime | None = None
        # When the built overview's clock-derived states next move (``time_deadline``).
        self._deadline: datetime | None = None
        # Set when a dashboard connects: the refresher may be sleeping with no deadline
        # from a pass nobody watched, and must now arm the one it skipped (#2865).
        self._rearm = asyncio.Event()
        # The newest turn end the last pass saw (``_turn_ended``, #2960).
        self._seen_end = 0.0
        # The next derived deadline (``_derived_deadlines``), kept with nobody watching.
        self._work_deadline: datetime | None = None
        # When a waiting chat's keep-warm ping next falls due (#4737): a pass runs then,
        # watched or not, and decides from a fresh build.
        self._keep_warm_at: datetime | None = None
        # What the top bar's list showed at the last ``needs_you`` publication (#3239).
        self._needs_you = NeedsYouMenu().signature
        # The list's stops the phone was told about (#3348), read from the store once, and
        # the notifications it may still show (#3365).
        self._pushed: set[tuple[str, str]] | None = None
        self._showing: dict[str, set[str]] = {}
        self._push_lock = asyncio.Lock()  # one pass's sends and clears at a time, in order
        self._pushed_read = False
        self._push_tasks: set[asyncio.Task] = set()
        self._phone_checked: tuple[float, bool] | None = None
        # When this process first saw each stop in the list, and when the first one still in
        # its push hold ends (#4998): a pass runs then, watched or not, to push or drop it.
        self._needs_you_seen: dict[tuple[str, str], datetime] = {}
        self._push_hold_at: datetime | None = None
        self._hold_ended = False  # the loop spent a hold: the next completed pass pushes
        # When the first sub-issue stop an epic's or keeper's chat waits to be told settles
        # (#5060, ``work_keeper.settled``): a pass runs then, watched or not.
        self._relay_at: datetime | None = None
        # A stop was still settling on the last complete pass: a degraded pass keeps a retry.
        self._relay_owed = False

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="work-overview")

    async def stop(self) -> None:
        await self.try_waits.close()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    def _due(self) -> bool:
        return (
            self.overview is None
            or self._stale
            or (self._deadline is not None and datetime.now(UTC) >= self._deadline)
        )

    def _watched(self) -> bool:
        # A page showing the top bar's Needs you list watches too (#3239): a phone left on a
        # chat would otherwise show a count from whenever the front page was last open.
        bus = self._app.state.app_state.bus
        if bus.subscribers(WORKS_TOPIC) + bus.subscribers(NEEDS_YOU_TOPIC) > 0:
            return True
        # A chat waiting to hear of Works that need the owner watches too (#3446).
        wake_on = getattr(self._app.state, "wake_on", None)
        try:
            return wake_on is not None and wake_on.needs_you_waited()
        except Exception:  # noqa: BLE001 -- an unreadable registry: nobody waiting
            return False

    def _phone_listening(self) -> bool:
        """A phone would be pushed the list's new Works (#3348). Read from the store at most
        once a minute: the refresher asks on every change it wakes for."""
        now = time.monotonic()
        if self._phone_checked is not None and now - self._phone_checked[0] < 60.0:
            return self._phone_checked[1]
        push = getattr(self._app.state, "push", None)
        try:
            listening = push is not None and push.has_subscriptions()
        except Exception:  # noqa: BLE001 -- unreadable subscriptions: nobody listening
            listening = False
        self._phone_checked = (now, listening)
        return listening

    def phone_changed(self) -> None:
        """A push subscription was added or removed (#3348): read it again, and wake the
        refresher, which may be sleeping with no deadline because nobody listened."""
        self._phone_checked = None
        self._rearm.set()

    def _push_needs_you(self, overview: WorkOverview) -> None:
        """Tell the phone about Works new in the top bar's list since the last pass (#3348).

        What was told is stored before anything is sent: a send that fails is not tried
        again, so a phone never buzzes twice for one stop. The same pass clears, on every
        device, a notification whose Works all left the list (#3365). Passes send one after
        another, so a clear never overtakes the send it closes, and only a notification at
        least one device took counts as showing: no clear goes for one nobody got.
        """
        push = getattr(self._app.state, "push", None)
        store = getattr(self._app.state, "control_db", None)
        if push is None or store is None or not push.enabled:
            return
        if not self._pushed_read:
            self._pushed = store.load_needs_you_pushed()
            self._showing = store.load_needs_you_showing()
            self._pushed_read = True
        state = self._app.state.app_state
        held, self._push_hold_at = needs_you_holds(
            overview, self._needs_you_seen, self._pushed, datetime.now(UTC), NEEDS_YOU_PUSH_HOLD
        )
        if self._push_hold_at is not None:
            self._rearm.set()  # the loop may be asleep with no deadline: plan this one
        sends, kept = needs_you_pushes(
            overview, self._pushed, muted=state.session_is_muted, held=held
        )
        if kept != self._pushed:
            store.save_needs_you_pushed(kept)
            self._pushed = kept
        self._hold_ended = False  # what this pass owed is saved: a send that fails is not retried
        if not sends and not self._showing and not self._push_tasks:
            return

        async def send() -> None:
            async with self._push_lock:
                delivered = [
                    item for item in sends
                    if await asyncio.to_thread(
                        push.send_to_all, item.title, item.body, item.url, item.tag
                    )
                ]
                clears, showing = needs_you_clears(overview, self._showing, delivered)
                if showing != self._showing:
                    store.save_needs_you_showing(showing)
                    self._showing = showing
                if clears:
                    await asyncio.to_thread(push.clear_all, clears)

        task = asyncio.create_task(send(), name="needs-you-push")
        self._push_tasks.add(task)
        task.add_done_callback(self._push_sent)

    def _wake_needs_you(self, overview: WorkOverview) -> None:
        """Wake each chat waiting on Works that need the owner (#3446)."""
        wake_on = getattr(self._app.state, "wake_on", None)
        state = self._app.state.app_state
        identity = getattr(state, "chat_identity_key", None) or (lambda key: key)
        stops = needs_you_stops(overview, identity)
        try:
            if wake_on is not None:
                wake_on.needs_you(
                    stops,
                    # A sub-issue's question reaches a waiting chat through its epic only
                    # (#5110); the epic's own chat still hears it below.
                    quiet=epic_asked(overview),
                    complete=not overview.degraded,
                    where=needs_you_where(overview),
                )
        except Exception:  # noqa: BLE001 -- a wake is never worth a failed pass
            logger.exception("Needs you wake-on failed")
        self._tell_keepers(stops, overview)

    def _tell_keepers(self, stops: Sequence[Any], overview: WorkOverview) -> None:
        """Tell an epic's own chat that a sub-issue's Work now asks the person (#5028): the
        parent Work's owning chat, whether its hourly wake is on or not (#5092). Once per
        question (#5535)."""
        from ..work_keeper import (
            EPIC_ASK_PREFIX,
            NEEDS_SETTLE,
            epic_needs_messages,
            needs_told,
            relay_keys,
            untold_id,
        )
        from ..work_router import owner_of_issue

        messages = getattr(self._app.state, "scheduled_messages", None)
        if messages is None:
            return
        state = self._app.state.app_state

        def owner(work_id: str) -> str | None:
            ref = parse_work_id(work_id)
            if ref is None:
                return None
            found = owner_of_issue(state, ref.repository, ref.number, overview.projection)
            return found[0] if found else None

        now = datetime.now(UTC).timestamp()
        later: list[float] = []  # when each stop that is not settled yet will be (#5060)
        try:
            told = epic_needs_messages(
                stops,
                overview.open_parents,
                owner,
                getattr(state, "chat_identity_key", None) or (lambda key: key),
                now,
                later,
            )
            for message in told:
                if message.id.startswith(EPIC_ASK_PREFIX):
                    message = untold_id(messages, message)
                if not needs_told(messages, message):
                    messages.schedule(message)
            identity = getattr(state, "chat_identity_key", None) or (lambda key: key)
            asking = relay_keys(stops, overview.open_parents, owner, identity)
        except Exception:  # noqa: BLE001 -- told on a later pass
            logger.warning("epic needs-you message failed", exc_info=True)
            asking = None
        # A pass runs when the first of them settles, watched or not, and tells it only if
        # it still asks then. Only later times, and only stops a chat would be told: a stop
        # nobody is told never keeps the loop passing (#5060 design review).
        degraded = getattr(overview, "degraded", True)
        if later:
            self._relay_at = datetime.fromtimestamp(min(later), UTC)
        elif degraded and self._relay_owed:
            # A degraded pass may have dropped the unread stop that was settling: look again
            # a settle later, as ``needs_you_holds`` does for its holds (#5063 review).
            self._relay_at = datetime.fromtimestamp(now + NEEDS_SETTLE.total_seconds(), UTC)
        else:
            self._relay_at = None
        self._relay_owed = bool(later) or (degraded and self._relay_owed)
        if self._relay_at is not None:
            self._rearm.set()
        if not degraded and asking is not None:
            self._withdraw_relays(messages, asking)

    def _withdraw_relays(self, messages: Any, asking: set[str]) -> None:
        """Cancel each epic relay still unsent, read from the store so one from before a
        restart counts too (#5535 review 9), once its sub-issue left that Needs answer stop
        (#5060): it went back to Working, or stopped anew with another question. Only on a
        complete pass; a row the dispatcher already took is never touched, as ``cancel``
        moves only a ``scheduled`` (or ``failed``) row.
        ``asking`` holds each question asking now, by the chat it is told to
        (``relay_keys``): a relay is kept only while its question asks to that same chat,
        whatever the stop's time (a re-dated stop, #5535). Anything else withdraws it: back
        to Working, another question, another epic chat, or Needs answer asking nothing (an
        approval, or an answered question; #5535 review 6). Withdrawn before it was sent,
        nothing reached the chat, so the same question asking again is told once, under a
        fresh id (``untold_id``). One queued before #5535 names no question, so nothing can
        tell whether it still asks: it is withdrawn, and a question that does is told anew."""
        from ..work_keeper import EPIC_ASK_PREFIX, EPIC_NEEDS_PREFIX, relay_key_of

        try:
            unsent = {**messages.unsent(EPIC_NEEDS_PREFIX), **messages.unsent(EPIC_ASK_PREFIX)}
            for message_id, chat_id in unsent.items():
                if relay_key_of(message_id) not in asking:
                    messages.cancel(message_id, chat_id)
        except Exception:  # noqa: BLE001 -- tried again on the next pass
            logger.warning("epic relay withdraw failed", exc_info=True)

    def _push_sent(self, task: asyncio.Task) -> None:
        self._push_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning("Needs you push failed: %s", task.exception())

    def _newest_end(self) -> float:
        """The newest last message of any chat not taking a turn now, as a timestamp."""
        from ..work_overview import _leg_working

        newest = 0.0
        if getattr(self._app.state, "work_endings", None) is None:
            return newest  # nothing is asked, so nothing is owed (``_turn_ended``)
        sessions = getattr(self._app.state.app_state, "sessions", None) or {}
        for session in list(sessions.values()):
            when = getattr(session, "last_message_at", None)
            if when is None or _leg_working(session):
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            newest = max(newest, when.timestamp())
        return newest

    def _turn_ended(self) -> bool:
        """Did a chat end a turn the last pass did not see (#2960)?

        A pass then runs even with nobody watching: it is where the deck asks a Work that
        ended without a next step for one (``ask_for_next_steps``), and that must not wait
        for the owner to open the deck. Read from what each chat holds, not from tracking
        turns start and end: any idle chat whose last message is newer than the newest one
        the last pass saw (``_seen_end``, written by the pass itself).
        """
        if getattr(self._app.state, "work_endings", None) is None:
            return False
        if self.overview is None:
            return True  # nothing built since the start: the first pass looks at every Work
        return self._newest_end() > self._seen_end

    async def current(self, *, wait: float = 0.0) -> WorkOverview:
        """The last overview, building one first if none exists yet.

        A stale one is rebuilt behind the caller. ``wait`` is how long to wait for that
        rebuild: the front page waits a short moment (``FRESH_WAIT_S``), so a quick rebuild
        is painted at once rather than swapped in (#3108, #4639). A rebuild slower than
        that is still answered with the old cards, and the page's own stream receives the
        new ones as a ``works`` push.
        """
        if self.overview is None:
            await self.refresh(first_only=True)
        elif self._due():
            self.refresh_soon()
            if wait > 0 and self._soon is not None:
                await asyncio.wait({self._soon}, timeout=wait)
        return self.overview or WorkOverview()

    def connected(self) -> None:
        """A stream just subscribed to ``works`` or ``needs_you``: catch up anything it
        missed, and wake the refresher so it arms the card deadline it skipped while
        unwatched."""
        self._rearm.set()
        if self._due():
            self.refresh_soon()

    async def refresh(self, *, first_only: bool = False) -> bool:
        """Rebuild; publish ``works`` and return True only when something changed.

        ``first_only`` is a page with no overview yet: one built while it waited for the lock
        is enough. After a deploy each such page ran a full build of its own behind the one
        already running, up to half a minute more (#5629).

        Never before every account's first scan (#2760): the first scans publish sessions one
        account at a time, and an overview built from part of them drops Works for a pass.
        """
        if not await sessions_scanned(self._app):
            return False
        async with self._lock:
            if first_only and self.overview is not None:
                return False  # before the markers below: a change that came meanwhile stays owed
            self._stale = False
            changed_since, self._stale_since = self._stale_since, None
            work_counter.count(work_counter.WORK_OVERVIEW)
            now = datetime.now(UTC)
            # Before the build: an ending that lands during it is newer, and owes another.
            seen_end = self._newest_end()
            try:
                overview = await load_work_overview(
                    self._app, now=now, changed_since=changed_since
                )
            except BaseException:
                # Nothing was built: keep the change owed, and when it first arrived, so
                # a retry or the next connect still catches it up (#2865).
                self._stale = True
                if changed_since is not None and (
                    self._stale_since is None or changed_since < self._stale_since
                ):
                    self._stale_since = changed_since
                raise
            # A row going idle (#4633) redraws the page but moves no card, so only here.
            self._deadline = min(
                filter(None, (
                    time_deadline(now, overview.cards, overview.other),
                    idle_deadline(overview.front.rows, now),
                    overview.hidden_until,
                )),
                default=None,
            )
            self._seen_end = seen_end
            # The derived states the deck acts on by itself (a quiet review, an unanswered
            # request) fall due with nobody watching too (#2960), and so does a put-off's end
            # (#5341): its return is a Needs you row the counts and phone pushes read.
            self._work_deadline = min(
                (
                    moment
                    for moment in (*_derived_deadlines(overview.cards), overview.hidden_until)
                    if moment is not None and moment > now
                ),
                default=None,
            )
            changed = overview != self.overview
            # Kept every pass, published only when changed: the fields left out of equality
            # (parents, projection, chat ids) are read from it and must not go stale (#5136).
            self.overview = overview
            # Under the lock (#4384): an older pass never saves its set over a newer one.
            try:
                await self.try_waits.keep(overview.cards, degraded=overview.degraded)
            except Exception:  # noqa: BLE001 -- the next pass saves it again
                logger.exception("Deployed Works were not saved")
        # Only once the snapshot is current. On the loop: it schedules a message and
        # publishes, neither of which is thread-safe.
        held = await reread_ended_issues(self._app, overview.cards, degraded=overview.degraded)
        ask_for_next_steps(
            self._app,
            overview.cards,
            degraded=overview.degraded,
            held=held | overview.design_unknown,
        )
        try:
            self._keep_warm_at = keep_warm.tend_waiting_chats(
                self._app, overview.cards, degraded=overview.degraded, now=datetime.now(UTC)
            )
        except Exception:  # noqa: BLE001 -- a ping is never worth a failed pass
            self._keep_warm_at = None
            logger.exception("Keep-warm pings failed")
        if held:
            # A held Work owes a pass: the one its read publishes, or a retry of a failed one.
            self.refresh_soon(delay=ENDING_REREAD_RETRY_S)
        # Every pass, not only a changed one: a wake whose save failed is tried again.
        self._wake_needs_you(overview)
        # A stop whose push hold ended (#4998) is pushed by the pass after it, changed or not.
        # Cleared only once ``_push_needs_you`` saved what it told: a pass that fails before
        # that keeps the hold owed (#4998 review).
        hold_ended = self._hold_ended or (
            self._push_hold_at is not None and datetime.now(UTC) >= self._push_hold_at
        )
        if changed:
            self._app.state.app_state.bus.publish(WORKS_TOPIC)
            menu = needs_you_menu(overview).signature
            if menu != self._needs_you:
                self._needs_you = menu
                self._app.state.app_state.bus.publish(NEEDS_YOU_TOPIC)
        if changed or hold_ended:
            try:
                self._push_needs_you(overview)
            except Exception:  # noqa: BLE001 -- a push is never worth a failed pass
                logger.exception("Needs you push failed")
                # Tried again a hold later by the loop, with no page open or change needed.
                self._hold_ended = True
                self._hold_retry()
                self._rearm.set()
        return changed

    def refresh_soon(self, *, delay: float = 0.0) -> None:
        """Rebuild in the background now, not at the next change: a Work was just opened
        (#2283), a page connected to a stale overview, or a rebuild failed (``delay``).

        A refresh already scheduled covers it only until it starts: one already building may
        have read the records before this change (a Work just marked read), so a call now
        makes it build once more when it finishes, or other devices keep the Work as new
        until something unrelated changes (#3328). A delayed retry asks for no such pass;
        its own back-off covers it. One failing is logged and tried again with a
        back-off while a dashboard is open (#2865): no clock rebuilds the overview any more,
        so a connected page would otherwise keep the failed pass's cards until something
        else changed.
        """
        if self._soon is not None and not self._soon.done():
            # Its own pass asking (a held Work's retry) is not a change it missed.
            if not delay and asyncio.current_task() is not self._soon:
                self._again = True
            return

        async def run() -> None:
            wait = delay
            backoff = watch_retry.Backoff(first=self.RETRY_MIN_S, cap=self.RETRY_MAX_S)
            while True:
                if wait:
                    await asyncio.sleep(wait)
                    if not self._watched():
                        return  # the kept stale marker makes the next connect retry
                try:
                    self._again = False
                    await self.refresh()
                    if not self._again:
                        return
                    wait = 0.0
                    continue
                except Exception:  # noqa: BLE001 -- retried below, or by the next connect
                    logger.exception("work overview refresh failed")
                if not self._watched():
                    return
                wait = backoff.failed()

        self._soon = asyncio.create_task(run(), name="work-overview-opened")

    async def _run(self) -> None:
        bus = self._app.state.app_state.bus
        loop = asyncio.get_running_loop()
        built_at = loop.time()
        # Every start owes one complete pass, watched or not (#4384 review): the deployed
        # Works it saves unblock what they block, and a quiet restart has no event to wait
        # for. Owed again, with a growing wait, until ``try_waits`` says one was handed over.
        sweep = watch_retry.Backoff(first=self.RETRY_MIN_S, cap=self.RETRY_MAX_S)
        sweep_at: datetime | None = None if self.try_waits.swept else datetime.now(UTC)
        with bus.subscribe(*self.TOPICS) as sub:
            while True:
                # Sleep until a change, or until a card's clock-derived state falls due.
                # Nobody watching means no deadline either: the next connect catches up.
                timeout = None
                watched = self._watched()
                due_at = self._deadline if watched else self._work_deadline
                # A phone listening takes the cards' clock too, at its slower rate (#3348).
                phone_at = None if watched else self._phone_deadline(built_at, loop)
                if phone_at is not None:
                    due_at = phone_at if due_at is None else min(due_at, phone_at)
                if sweep_at is not None:
                    due_at = sweep_at if due_at is None else min(due_at, sweep_at)
                warm_at = self._keep_warm_at
                if warm_at is not None:
                    due_at = warm_at if due_at is None else min(due_at, warm_at)
                hold_at = self._push_hold_at
                if hold_at is not None:
                    due_at = hold_at if due_at is None else min(due_at, hold_at)
                relay_at = self._relay_at
                if relay_at is not None:
                    due_at = relay_at if due_at is None else min(due_at, relay_at)
                if due_at is not None:
                    timeout = max(0.0, (due_at - datetime.now(UTC)).total_seconds())
                changed = await self._wait_for_change(sub, timeout)
                if changed:
                    self._stale = True
                    if self._stale_since is None:
                        self._stale_since = datetime.now(UTC)
                # With nobody watching, a pass still runs when a Work chat's turn ended or a
                # Work's own inputs moved (a merge, a release record): that is where a Work
                # ended without a next step is asked for one (#2960).
                topics = sub.changed_topics() if changed else set()
                fell_due = (
                    self._work_deadline is not None
                    and datetime.now(UTC) >= self._work_deadline
                )
                owed = fell_due or (
                    changed and (WORK_INPUTS_TOPIC in topics or self._turn_ended())
                ) or (phone_at is not None and datetime.now(UTC) >= phone_at)
                if sweep_at is not None and datetime.now(UTC) >= sweep_at:
                    owed = True
                    self._stale = True
                    sweep_at = None  # set again below while the sweep is still owed
                if fell_due:
                    # Spent: the pass sets the next one, and a failed pass must not spin here.
                    self._work_deadline = None
                    self._stale = True
                if warm_at is not None and datetime.now(UTC) >= warm_at:
                    # A ping's window opened (#4737): spent the same way. A pass that ends
                    # before it judges the pings (no scan yet, a failed build) is tried again.
                    self._keep_warm_at = datetime.now(UTC) + keep_warm.LOOK_AGAIN
                    self._stale = True
                    owed = True
                if hold_at is not None and datetime.now(UTC) >= hold_at:
                    # A push hold ended (#4998): a fresh build decides whether it still needs
                    # the owner. Spent here, so a pass that returns early or fails does not
                    # spin on it; a pass that pushes sets the next hold.
                    self._push_hold_at = None
                    self._hold_ended = True
                    self._stale = True
                    owed = True
                if relay_at is not None and datetime.now(UTC) >= relay_at:
                    # A sub-issue stop settled (#5060): a fresh build decides whether it still
                    # asks. Spent here; the pass sets the next one.
                    self._relay_at = None
                    self._stale = True
                    owed = True
                if (not self._watched() and not owed) or not self._due():
                    # A connect with nothing owed only re-plans the deadline above.
                    continue
                wait = max(self.DEBOUNCE_S, built_at + self.MIN_INTERVAL_S - loop.time())
                await asyncio.sleep(wait)
                while sub.get_nowait() is not None:
                    pass
                sub.changed_topics()
                built_at = loop.time()
                try:
                    await self.refresh()
                    read = await self.backfill(loop.time())
                    read += await self.check_merges(loop.time())
                    if read:
                        await self.refresh()
                    await self.release_conflicts()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 -- one bad pass must not stop the refresher
                    logger.exception("work overview refresh failed")
                    self.refresh_soon(delay=self.RETRY_MIN_S)
                    if relay_at is not None and self._relay_at is None:
                        # A settle this pass spent: planned again by the loop itself, as
                        # ``refresh_soon`` stops retrying with no page open (#5060).
                        self._relay_at = datetime.now(UTC) + timedelta(
                            seconds=self.RETRY_MIN_S
                        )
                self._hold_retry()
                if not self.try_waits.swept:
                    sweep_at = datetime.now(UTC) + timedelta(seconds=sweep.failed())

    def _hold_retry(self) -> None:
        """A push hold the loop spent whose pass never pushed (it failed or returned early) is
        tried again a hold later by the loop itself (#4998 review): ``refresh_soon``'s retry
        stops when no page is open, and a phone alone would then never hear of the Work."""
        if self._hold_ended and self._push_hold_at is None:
            self._push_hold_at = datetime.now(UTC) + NEEDS_YOU_PUSH_HOLD

    def _phone_deadline(self, built_at: float, loop: Any) -> datetime | None:
        """When a card's clock-derived state is due for a phone, not before
        ``PHONE_CLOCK_MIN_S`` after the last build; None when no phone listens."""
        if self._deadline is None or not self._phone_listening():
            return None
        floor = datetime.now(UTC) + timedelta(
            seconds=max(0.0, built_at + self.PHONE_CLOCK_MIN_S - loop.time())
        )
        return max(self._deadline, floor)

    async def _wait_for_change(self, sub: Any, timeout: float | None) -> bool:
        """Sleep until a topic moves, a dashboard connects, or ``timeout``; whether a topic
        moved."""
        get = asyncio.ensure_future(sub.get())
        rearm = asyncio.ensure_future(self._rearm.wait())
        try:
            await asyncio.wait({get, rearm}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (get, rearm):
                task.cancel()
            await asyncio.gather(get, rearm, return_exceptions=True)
        self._rearm.clear()
        # A ``get`` that finished as it was cancelled still took a change off the queue.
        return get.done() and not get.cancelled()

    async def backfill(self, now: float) -> int:
        """Re-read a few issue records and pull request rows the overview could not use; how
        many were read.

        Issue records first, then pull request rows cached before they carried the pull
        request's size (#2236), then open pull requests' rows no webhook rewrote for
        ``OPEN_ROW_STALE_S`` (#3217), in one budget: ``BACKFILL_MAX`` per ``BACKFILL_EVERY_S``,
        through the shared metadata cache and its lease, so the same key is never read twice
        across processes.
        """
        overview = self.overview
        issues = getattr(self._app.state, "issues", None)
        refreshers = {
            "issue": getattr(issues, "refresh_issue_records", None),
            "pull": getattr(issues, "refresh_pull_rows", None),
        }
        stale = getattr(issues, "stale_pull_rows", None)
        if overview is None:
            return 0
        if self._backfilled_at is not None and now - self._backfilled_at < self.BACKFILL_EVERY_S:
            return 0
        tried = self._backfill_tried
        for key, when in list(tried.items()):
            if now - when >= self.BACKFILL_RETRY_S:
                del tried[key]
        wanted = [
            *(("issue", ref) for ref in overview.unresolved if refreshers["issue"] is not None),
            *(("pull", ref) for ref in overview.unsized if refreshers["pull"] is not None),
        ]
        if stale is not None and refreshers["pull"] is not None:
            aging = [ref for ref in overview.open_rows if ("pull", ref) not in tried]
            if aging:
                wanted += [("pull", ref) for ref in stale(aging, self.OPEN_ROW_STALE_S)]
        batch = [item for item in dict.fromkeys(wanted) if item not in tried][: self.BACKFILL_MAX]
        if not batch:
            return 0
        self._backfilled_at = now
        tried.update((item, now) for item in batch)
        read = 0
        for kind, refresh in refreshers.items():
            refs = [ref[:2] for which, ref in batch if which == kind]
            if refs and refresh is not None:
                read += await refresh(refs, limit=self.BACKFILL_MAX)
        return read


    async def release_conflicts(self) -> int:
        """Have the release look again at each Work it holds Ready for merge whose pull request
        now conflicts with its base (#4217); how many it was asked about.

        Nothing on the Work's own pull requests moves when another pull request lands on their
        base, in that repository or another, so the release would hold it Ready until a person
        pressed Merge. ``check_merges`` keeps those pull requests' merge answers read; this
        passes a conflict found there on, once per Work and heads, so its agent is told.
        """
        overview = self.overview
        release = getattr(self._app.state, "work_release", None)
        evaluate = getattr(release, "evaluate", None)
        if overview is None or evaluate is None:
            return 0
        asked = 0
        for card in overview.cards:
            awaiting = _awaiting_merge(self._app, card.work_id)
            if not awaiting:
                continue
            conflicts = tuple(
                sorted(
                    f"{output.label.lower()}@{output.head}"
                    for output in card.outputs
                    if not output.settled and output.conflicting
                )
            )
            if not conflicts or self._conflicts_told.get(card.work_id) == conflicts:
                continue
            try:
                await evaluate(card.work_id)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 -- one Work's failure must not skip the next
                # Not kept as asked, so the next pass asks again (the services process may be
                # restarting).
                logger.warning(
                    "work overview: release look at %s failed", card.work_id, exc_info=True
                )
                continue
            self._conflicts_told[card.work_id] = conflicts
            asked += 1
        return asked

    async def check_merges(self, now: float) -> int:
        """Keep Merge candidates' check rows current; how many rows are held (#2275, #2332).

        At most once per ``BACKFILL_EVERY_S`` and ``BACKFILL_MAX`` pull requests. The fetch is
        not forced, so a row still inside the cache's open TTL costs no GitHub call.
        """
        overview = self.overview
        refresh = getattr(getattr(self._app.state, "issues", None), "refresh_merge_checks", None)
        if overview is None or refresh is None or not overview.merge_watch:
            return 0
        if self._merges_checked_at is not None and now - self._merges_checked_at < (
            self.BACKFILL_EVERY_S
        ):
            return 0
        self._merges_checked_at = now
        return await refresh(overview.merge_watch, limit=self.BACKFILL_MAX)


# --- one Work -------------------------------------------------------------------------------

# The Work page's workspace is the one part that runs git. The page and its stream share one
# inspection per Work for this long, so an open page does not re-read every checkout on each
# refresh, and the stream's first pass reuses what the page load just built.
WORKSPACE_TTL_S = 30.0
_WORKSPACE_CACHE_SIZE = 16


def _workspace_cache(app: Any) -> OrderedDict[str, tuple[float, WorkWorkspace | None]]:
    cache = getattr(app.state, "work_workspace_cache", None)
    if cache is None:
        cache = app.state.work_workspace_cache = OrderedDict()
    return cache


@dataclass(frozen=True)
class WorkDiagram:
    """The Work page's Diagram button (#3827): what it is called and where it goes."""

    title: str
    href: str
    external: bool = False  # GitHub's page for the file, opened in a new tab


def work_diagram(app: Any, ref: WorkRef, chats: Sequence[WorkChat]) -> WorkDiagram | None:
    """The diagram on the live page of the Work's newest chat that has one (#3827).

    It opens that live page while the file is there. Once the worktree is gone, an
    agentdeck diagram opens from the deck's own checkout, and any other repository's from
    GitHub: only the deck's checkout is kept current, so another one could be stale.
    """
    state = app.state.app_state
    newest = sorted(
        chats, key=lambda chat: chat.last_activity or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    for chat in newest:
        record = live_prototype.read(state.chat_identity_key(chat.session_key))
        link = live_prototype.diagram_link(record, chat.session_key, ref.repository)
        if link is not None:
            return WorkDiagram(*link)
    return None


@dataclass(frozen=True)
class WorkScreenshots:
    """The Work page's Screenshots strip (#4992): the images of the newest comment the deck's
    own account posted on the issue showing any, each as ``(deck route, alt text)``, and that
    comment's link."""

    url: str
    images: tuple[tuple[str, str], ...]


#: At most this many pictures in the strip; the comment holds the rest.
SCREENSHOTS_MAX = 8


def work_screenshots(app: Any, ref: WorkRef) -> WorkScreenshots | None:
    """The Work's screenshots as the agent's newest issue comment with pinned private images
    shows them, so the owner sees them without asking (#4992), or ``None``. Only an image the
    comment embeds pinned to a commit (``chat_notes.blob_images``): the image route serves
    those alone. Read from the kept notes, never from GitHub."""
    from ..chat_notes import blob_images

    store = getattr(app.state, "control_db", None)
    try:
        notes = store.issue_notes_with_blobs(ref.repository, ref.number) if store else []
    except Exception:  # noqa: BLE001 -- unreadable: the page shows no strip
        return None
    for url, body_html in notes:
        images = blob_images(body_html)
        if images:
            return WorkScreenshots(url, tuple(images[:SCREENSHOTS_MAX]))
    return None


# What of an issue's text the Work page shows shut (#4101): the lines ``app.css`` cuts the
# preview to, and about as many characters as those lines hold on a phone.
ISSUE_PREVIEW_LINES = 3
# How many of the widest letters one row holds on the narrowest phone: the text is 275px wide
# at 320px and a letter at most one em, 13.6px. Counting every letter that wide means a text
# called short fits three rows on any screen; one that would just fit folds, which hides nothing.
ISSUE_LINE_CHARS = 20

# Markdown the page draws taller than a row of text: a heading, code, a table, a list, a rule.
_ISSUE_BLOCK_RE = re.compile(r"^\s*(#|```|~~~|>|\||---|[-*+] |\d+[.)] )", re.MULTILINE)


def _issue_line_rows(line: str) -> int:
    """The rows one line of the issue's text wraps to on a phone; a wide character, such as
    an emoji or a Chinese one, takes two characters' room."""
    room = sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in line)
    return max(1, -(-room // ISSUE_LINE_CHARS))


@dataclass(frozen=True)
class WorkDetail:
    card: WorkCard
    workspace: WorkWorkspace | None
    chats: tuple[WorkChat, ...]
    verifications: tuple[Any, ...]  # every retained RunVerification, newest first
    # Where a message sent to the Work goes (#2218); None when no chat can take one now.
    message_target: MessageTarget | None = None
    unplaced: tuple[UnplacedChat, ...] = ()  # ambiguous delegations naming this Work
    # The Work's newest action press and what became of it (#2237), or None.
    last_action: WorkActionPress | None = None
    # The Work's hide, while it holds (#2238), or None.
    hidden: HiddenWork | None = None
    # The name the operator gave the Work on this deck, "" for the derived title (#2328).
    custom_title: str = ""
    # The Work's persisted decision record (#2328), or None before the verify worker wrote it.
    resolution: WorkResolution | None = None
    # The release's ``approval`` for an early Merge (#3320), and its line once one was cleared.
    approval: str = ""
    approval_cleared: str = ""
    # Why a Work with a pull request in a repository that merges on its own still waits for a
    # person's Merge (#4172).
    approval_reason: str = ""
    # While a press stands and something holds it: what it waits for (#3869).
    approval_waits: str = ""
    # A pull request whose review waits on the agent's pre-review checklist (#3880).
    pre_review_waits: str = ""
    # Open pull requests standing at review findings, which Ship now, fix later may ship
    # (#4212), and whether the deck releases this Work at all.
    shippable: tuple[str, ...] = ()
    deck_release: bool = False
    # Where an epic's release stands, in one plain line (#5269); "" on any other Work.
    release_line: str = ""
    # The first line of those findings, quoted in Ship now's confirm (#4212 D10).
    ship_findings: tuple[tuple[str, str], ...] = ()
    # This Work's pull requests shipped with findings left to fix in it, so the page says
    # the review never passed (D12).
    shipped: tuple[str, ...] = ()
    # Every review finding the Work received and what became of it (#5049).
    review: review_findings.ReviewFindings = review_findings.ReviewFindings()
    # The issue's parent and sub-issues (#3622), or None when it is in no tree.
    tree: work_tree.WorkTree | None = None
    # The Diagram button (#3827), or None while no chat of the Work has drawn one.
    diagram: WorkDiagram | None = None
    # The issue's own text as the page shows it (#4101), "" when there is none to show.
    issue_text: str = ""
    # The agent's screenshots of the change (#4992), or None while it posted none.
    screenshots: WorkScreenshots | None = None

    @property
    def issue_short(self) -> bool:
        """Whether the issue's text fits the lines a long one previews (#4101), so it shows
        whole with nothing to open."""
        return (
            not _ISSUE_BLOCK_RE.search(self.issue_text)
            and sum(_issue_line_rows(line) for line in self.issue_text.split("\n"))
            <= ISSUE_PREVIEW_LINES
        )

    @property
    def resolution_behind(self) -> datetime | None:
        """When the newest head of the Work's open pull requests was committed, if the
        resolution was written before it (#3199); None while the resolution is current or
        either time is unknown."""
        written = self.resolution.updated_at if self.resolution is not None else None
        heads = [
            output.head_at
            for output in self.card.outputs
            if not output.settled and output.head_at is not None
        ]
        if written is None or not heads:
            return None
        if written.tzinfo is None:
            written = written.replace(tzinfo=UTC)
        newest = max(heads)
        return newest if newest > written else None

    @property
    def status(self) -> WorkStatus:
        return work_status(self.card)

    @property
    def line(self) -> WorkStatus:
        """The page's status box: the same one status as everything else on it (#2944)."""
        return self.status

    @property
    def attention(self) -> OperatorAttention | None:
        """The same operator category the front page's row shows (#2236), judged on the same
        story, so a Work its own notification woke keeps its actions here too (#2760)."""
        return operator_attention(self.card, waiting_story(self.card, self.status))

    @property
    def buttons(self) -> tuple[ActionButton, ...]:
        """The same controls the front page's row offers (#2237); Hide only while not hidden.

        A Work waiting for a person to try it (#4210) offers Works, close and Doesn't work, and
        one In testing (#5225) offers Merge."""
        return buttons(
            self.card,
            self.attention,
            self.status.where_href,
            page=True,
            hidden=self.hidden is not None,
        ) + tried_buttons(self.card, page=True)

    @property
    def finish_control(self) -> ActionButton | None:
        """Finish beside the headline when its actions offer none (#3187)."""
        return finish_control(self.card, self.attention)

    @property
    def merge_approval_control(self) -> ActionButton | None:
        """Merge when ready, or Withdraw while a press stands (#3320), beside the headline."""
        return merge_approval_control(self.card, self.attention, self.approval)

    @property
    def release_control(self) -> ActionButton | None:
        """An epic's Release beside the headline (#5261)."""
        return release_control(self.card, self.deck_release)

    @property
    def release_beside(self) -> ActionButton | None:
        """``release_control``, unless the page's button list already shows Release (#5269)."""
        shown = any(button.action == RELEASE for button in self.buttons)
        return None if shown else self.release_control

    @property
    def ship_now_control(self) -> ActionButton | None:
        """Ship now, fix later beside the headline, at review findings (#4212)."""
        return ship_now_control(self.card, self.deck_release, self.shippable, self.ship_findings)

    @property
    def merge_approved(self) -> bool:
        """Does a person's early Merge press stand (#3320)?"""
        from ..work_release import MERGE_APPROVED

        return self.approval == MERGE_APPROVED

    @property
    def star_control(self) -> ActionButton:
        """Star, or Unstar on a starred Work (#3116), beside the status headline."""
        return star_control(self.card)

    @property
    def last_action_followed(self) -> str:
        """The newest press in the past tense once it was acted on, else "" (#2460).

        A Merge is acted on once the Work merged. Until then a press that still stands says
        what it waits for now (#3869), not what held it when pressed: a base update after the
        press and its long re-test made the press look ignored.
        """
        press = self.last_action
        if press is None or press.state != "sent" or press.reserved is None:
            return ""
        if press.action == MERGE:
            outputs = self.card.outputs
            if any(o.state == "merged" for o in outputs) and all(o.settled for o in outputs):
                return "Merge asked; merged"
        if press.action in {MERGE, APPROVE_MERGE} and self.merge_approved:
            return self.approval_waits
        return ""

    @property
    def bring_back(self) -> ActionButton:
        """What a hidden Work's page offers (#2238)."""
        return BRING_BACK

    @property
    def workspace_rows(self) -> tuple[WorkspaceRow, ...]:
        return workspace_rows(self.workspace, self.card.workspace)

    @property
    def open_chat(self) -> tuple[str, str] | None:
        """``(session key, path)`` of the chat a desktop opens beside this Work (#2345); the
        same chat a phone's front-page row opens (``opening_chat``, #2512)."""
        return opening_chat(self.message_target, self.chats)


def work_checkouts(
    workspace: WorkWorkspace | None,
) -> tuple[tuple[str, WorkPullRequest | None], ...]:
    """Every checkout of this Work on this host, with the pull request to diff it against
    (#2379): each repository's registered worktrees, then its chats' directories, one entry
    per checkout. A path that no longer exists is history, not a checkout."""
    if workspace is None:
        return ()
    found: dict[str, WorkPullRequest | None] = {}
    for repo in workspace.repositories:
        pulls = [item for item in repo.pull_requests if item.base_branch]
        for item in (*repo.worktrees, *repo.cwds):
            seen = item.observation
            if seen.exists:
                found.setdefault(seen.toplevel or seen.path, _checkout_pull(seen.branch, pulls))
    for item in workspace.unresolved_observations:
        seen = item.observation
        if seen.exists:
            found.setdefault(seen.toplevel or seen.path, None)
    return tuple(found.items())


def _checkout_pull(branch: str, pulls: Sequence[WorkPullRequest]) -> WorkPullRequest | None:
    """The pull request a checkout is diffed against: the one whose head is the checkout's
    branch. A repository can hold several worktrees and pull requests, so any other pairing
    is a guess, made only when it cannot be wrong on what is known: a single pull request,
    and either side's branch unknown. A checkout on some other branch gets none."""
    if branch:
        matched = [pull for pull in pulls if pull.head_branch == branch]
        if len(matched) == 1:
            return matched[0]
    if len(pulls) == 1 and (not branch or not pulls[0].head_branch):
        return pulls[0]
    return None


def _can_send(app: Any) -> Callable[[str], bool]:
    """Whether a chat's leg takes a message now: the same test the chat's own composer has."""
    from ..models import Capability

    config = getattr(getattr(app.state, "config", None), "inject", None)
    injector = getattr(app.state, "injector", None)
    sessions = app.state.app_state.sessions

    def can_send(session_key: str) -> bool:
        session = sessions.get(session_key)
        if session is None or config is None or not config.enabled:
            return False
        if Capability.INJECT in session.capabilities:
            return True
        return bool(injector is not None and injector.can_queue(session_key))

    return can_send


class StepTimes:
    """Wall milliseconds per step of one Work page build, for its timing header (#2654).

    A step that awaits a thread also counts the time it waited for the event loop to come
    back, which is what a slow open on a busy deck is made of. ``received`` is when the
    request reached the app (``perf_counter``, stamped by a middleware): the gap to the
    handler's start is ``lag``, the time the open sat queued behind the loop, and it counts
    in the total.
    """

    def __init__(self, received: float | None = None) -> None:
        now = time.perf_counter()
        self.started = min(received, now) if received is not None else now
        self.steps: dict[str, float] = {"lag": (now - self.started) * 1000}
        self._mark = now

    def lap(self, name: str) -> None:
        now = time.perf_counter()
        self.steps[name] = self.steps.get(name, 0.0) + (now - self._mark) * 1000
        self._mark = now

    @property
    def total_ms(self) -> float:
        return (time.perf_counter() - self.started) * 1000

    def server_timing(self) -> str:
        parts = [f"{name};dur={ms:.1f}" for name, ms in self.steps.items()]
        return ", ".join([*parts, f"total;dur={self.total_ms:.1f}"])

    def summary(self) -> str:
        return " ".join(f"{name}={ms:.0f}ms" for name, ms in self.steps.items())


async def _reread_settled_issue(
    app: Any, ref: WorkRef, facts: WorkFacts, *, publish: bool = True
) -> bool:
    """Re-read a deck-run Work's open issue once its pull requests have all settled (#2947).

    The deck hears a close only from the ``issues`` ``closed`` delivery, and no Poller re-reads
    a Work the deck runs itself, so a dropped delivery would leave it open for good. Only a
    stale record is read (the cache's open TTL), so a page drawn often costs one read per few
    minutes at most. True when the record may have changed; the bus then tells the overview.
    """
    record = facts.record
    router = getattr(app.state, "work_router", None)
    switched = getattr(router, "switched", None)
    refresh = getattr(getattr(app.state, "issues", None), "refresh_stale_issue_records", None)
    if (
        refresh is None
        or switched is None
        or not switched(ref.repository)
        or not record
        or record.get("is_pr")
        or record.get("state") != "open"
        or not facts.outputs
        or not all(output.settled for output in facts.outputs)
    ):
        return False
    try:
        read = await refresh([(ref.repository, ref.number)])
    except Exception:  # noqa: BLE001 -- the page draws from the cache as it is
        logger.warning("work %s issue re-read failed", ref.work_id, exc_info=True)
        return False
    if read and publish:
        app.state.app_state.bus.publish(WORK_INPUTS_TOPIC)
    return bool(read)


async def _reread_issue(
    app: Any, ref: WorkRef, facts: WorkFacts, *, publish: bool = True
) -> bool:
    return await _reread_settled_issue(
        app, ref, facts, publish=publish
    ) or await _reread_tree_issue(app, ref, facts)


def _held_issue(app: Any, ref: WorkRef) -> Any:
    """The issue record the deck holds now; None when it cannot be read."""
    try:
        key = (ref.repository, ref.number)
        return app.state.issues.cached_issues([key]).get(key)
    except Exception:  # noqa: BLE001 -- unreadable: as no record
        logger.debug("issue record of %s unreadable", ref.work_id, exc_info=True)
        return None


def _reread_issue_behind(app: Any, ref: WorkRef, facts: WorkFacts) -> None:
    """``_reread_issue`` behind a drawn page, one run per Work at a time (#4639). A page waited
    most of a second for GitHub; now its open pages redraw when the record moved. Only then:
    redrawing after a read that failed, or answered the same, would read again, without end.
    """

    async def run() -> None:
        await _reread_issue(app, ref, facts, publish=False)
        held = await asyncio.to_thread(_held_issue, app, ref)
        if held is not None and held != facts.record:
            # Moves the page's key (``work_page_key``) whatever the overview makes of it.
            wayfinder_map.bump_generation()
            app.state.app_state.bus.publish(WORK_INPUTS_TOPIC)

    _run_behind(app, "work_issue_rereads", ref, run)


def _run_behind(
    app: Any, name: str, ref: WorkRef, run: Callable[[], Coroutine[Any, Any, None]]
) -> None:
    """``run`` in the background, one per Work at a time; ``name`` is where ``app.state``
    keeps the running ones."""
    running: dict[str, asyncio.Task] | None = getattr(app.state, name, None)
    if running is None:
        running = {}
        setattr(app.state, name, running)
    task = running.get(ref.work_id)
    if task is not None and not task.done():
        return
    task = running[ref.work_id] = asyncio.get_running_loop().create_task(run())

    def forget(done: asyncio.Task) -> None:
        if running.get(ref.work_id) is done:
            del running[ref.work_id]

    task.add_done_callback(forget)


async def load_work_detail(
    app: Any,
    ref: WorkRef,
    *,
    workspace: WorkWorkspace | None | bool = True,
    times: StepTimes | None = None,
    wait_for_issue: bool = True,
) -> WorkDetail | None:
    """One Work's page, or None when nothing on the deck names it.

    ``wait_for_issue=False`` draws a page from the issue record and text the deck holds and
    reads GitHub behind it (#4639): a text never read is drawn empty and swapped in. The
    record of a Work with none yet is still waited for, and so is an action press, which
    decides on what the record says.

    ``workspace=True`` inspects the workspace (bounded git reads, in a thread).
    """
    lap = times.lap if times is not None else (lambda _name: None)
    snapshot = await gather_pass_off_loop(app)
    work = snapshot.projection.get(ref)
    lap("pass")
    jobs = await runtime_jobs(
        app, [ref.work_id], queue=await runtime_queue(app, work_id=ref.work_id)
    )
    lap("jobs")
    claims = (await asyncio.to_thread(_read_claims, _db_path(app), [ref.work_id]))[ref.work_id]
    lap("stores")
    if workspace is True:
        cache = _workspace_cache(app)
        cached = cache.get(ref.work_id)
        if cached is not None and time.monotonic() - cached[0] < WORKSPACE_TTL_S:
            workspace = cached[1]
        else:
            assistant = getattr(app.state, "assistant", None)
            facts = gather_work_workspace(
                snapshot.state,
                ref,
                board=snapshot.board,
                git_contexts=assistant.contexts if assistant is not None else None,
                jobs=jobs,
                claims=claims,
            )
            workspace = await asyncio.to_thread(facts.build) if facts.known else None
            cache[ref.work_id] = (time.monotonic(), workspace)
            cache.move_to_end(ref.work_id)
            while len(cache) > _WORKSPACE_CACHE_SIZE:
                cache.popitem(last=False)
    elif workspace is False:
        workspace = None
    lap("workspace")
    # The same facts the front page reads, so the Work page agrees with it (#2229).
    candidate = SimpleNamespace(ref=ref, work=work)
    facts = (await asyncio.to_thread(gather_facts, app, snapshot, [candidate]))[ref.work_id]
    if facts.record and not wait_for_issue:
        _reread_issue_behind(app, ref, facts)
    elif await _reread_issue(app, ref, facts):
        facts = (await asyncio.to_thread(gather_facts, app, snapshot, [candidate]))[ref.work_id]
    lap("facts")
    card, chats = _card(
        app,
        snapshot,
        ref,
        work,
        jobs=jobs,
        claims=claims,
        facts=facts,
        workspace=workspace,
    )
    lap("card")
    if (
        work is None
        and workspace is None
        and not facts.awaiting_finish
        and not facts.start_label  # an issue no agent works on yet is a Work too (#3558)
        # A parent issue's row, and each sub-issue its page lists, opens its page whether or
        # not an agent works on it (#3622).
        and work_tree.sub_issue_counts(facts.record) is None
        and work_tree.parent_ref(facts.record) is None
        and not in_inventory(snapshot.state.db, ref)
    ):
        return None
    # One set of reads, so the tree and the issue's text share one refresh behind the page.
    reads = _TreeReads(ref, getattr(app.state, "issues", None))
    # A map's diagram is drawn from the body, so a map waits for one never read.
    labels = facts.record.get("labels") if isinstance(facts.record, Mapping) else None
    wait_for_text = wait_for_issue or wayfinder_map.is_map(
        labels if isinstance(labels, list) else ()
    )
    issue_text = page_text(
        await reads.read("issue_body", ref.repository, ref.number, wait=wait_for_text)
    )
    tree = await _work_tree(app, ref, facts.record, reads=reads)
    if reads.stale:
        _refresh_tree(app, ref, reads)
    lap("tree")
    control = getattr(app.state, "control_db", None)
    presses = control.load_work_actions(ref.work_id, limit=1) if control is not None else ()
    hidden = await asyncio.to_thread(_hidden_works, app, {ref.work_id: card})
    resolution = control.work_resolution(ref.work_id) if control is not None else None
    release = getattr(app.state, "work_release", None)
    shippable = _shippable(snapshot, card)
    detail = WorkDetail(
        card=card,
        workspace=workspace,
        chats=chats,
        verifications=run_verifications(jobs, ref.work_id, limit=None),
        last_action=_this_round(presses[0], card.round_started_at) if presses else None,
        hidden=hidden.get(ref.work_id),
        custom_title=snapshot.titles.get(ref.work_id, ""),
        resolution=resolution,
        approval=_release_read(release, "approval", ref.work_id, _shown_pulls(card)),
        approval_cleared=_release_read(release, "approval_cleared", ref.work_id),
        approval_reason=_release_read(
            release, "approval_reason", ref.work_id, _shown_pulls(card)
        ),
        approval_waits=_release_read(release, "approval_waits", ref.work_id),
        pre_review_waits=_pre_review_waits(
            app,
            snapshot.state,
            ref.work_id,
            snapshot.projection,
            drafts=[
                f"{output.repository}#{output.number}"
                for output in card.outputs
                if output.draft and output.is_open
            ],
        ),
        shippable=shippable,
        ship_findings=_ship_findings(snapshot, card, shippable),
        shipped=_shipped_of(snapshot.state, ref, card),
        review=await asyncio.to_thread(work_review_findings, app, ref, card),
        deck_release=_release_handles(release, ref.work_id),
        release_line=_release_line(app, card),
        tree=tree,
        issue_text=issue_text,
        diagram=await asyncio.to_thread(work_diagram, app, ref, chats),
        screenshots=await asyncio.to_thread(work_screenshots, app, ref),
        message_target=message_target(card, chats, _can_send(app)),
        unplaced=unplaced_chats(
            snapshot.state,
            ref,
            snapshot.projection,
            chats=snapshot.chats,
            legs_by_chat=snapshot.legs,
            presentation=snapshot.presentation,
        ),
    )
    lap("rest")
    return detail


async def _reread_tree_issue(app: Any, ref: WorkRef, facts: WorkFacts) -> bool:
    """Read a Work page's own issue record when it is missing, or stale and in a tree (#3622):
    a parent the front page links to that nothing has read yet, or one whose sub-issue
    counts a child's close moved. Through the cache's TTL, so a page drawn often
    costs one read per few minutes at most. True when the record may have changed."""
    record = facts.record
    if record and work_tree.parent_ref(record) is None and (
        work_tree.sub_issue_counts(record) is None
    ):
        return False
    refresh = getattr(getattr(app.state, "issues", None), "refresh_stale_issue_records", None)
    if refresh is None:
        return False
    try:
        return bool(await refresh([(ref.repository, ref.number)]))
    except Exception:  # noqa: BLE001 -- the page draws from the cache as it is
        logger.warning("work %s issue re-read failed", ref.work_id, exc_info=True)
        return False


def _front_rows(app: Any) -> dict[str, FrontRow]:
    """Every Work's own front-page row in the last overview, folded children included."""
    service = getattr(app.state, "work_overview", None)
    overview = getattr(service, "overview", None)
    front = getattr(overview, "front", None)
    if front is None:
        return {}
    found: dict[str, FrontRow] = {}
    for row in front.rows:
        for item in (row.own or row, *row.children):
            found.setdefault(item.card.work_id, item)
    return found


def tree_revision(overview: Any, work_id: str) -> str:
    """The revision of the parent row a Work's sub-issues fold into on the front page, or ""
    when it has none: moves whenever a child's row, or its sub-issue count, does (#3622)."""
    front = getattr(overview, "front", None)
    if front is None:
        return ""
    for row in front.rows:
        if (row.children or row.progress) and row.card.work_id == work_id:
            return row.revision
    return ""


async def _work_tree(
    app: Any, ref: WorkRef, record: Any, *, reads: _TreeReads | None = None
) -> work_tree.WorkTree | None:
    """The Work page's tree (#3622): the issue's parent from its cached record, and its
    sub-issues from GitHub's own list through the shared cache, each with its front-page
    state. None when the issue has neither."""
    parent = work_tree.parent_ref(record)
    counts = work_tree.sub_issue_counts(record)
    if parent is None and counts is None:
        return None
    issues = getattr(app.state, "issues", None)
    rows = _front_rows(app)
    parent_line = None
    if parent is not None:
        lookup = getattr(issues, "cached_issues", None)
        try:
            held = lookup([(parent.repository, parent.number)]) if lookup is not None else {}
        except Exception:  # noqa: BLE001 -- the link still shows, with its number
            held = {}
        found = held.get((parent.repository, parent.number)) or {}
        parent_line = work_tree.tree_line(
            parent,
            ref,
            title=str(found.get("title") or ""),
            state=str(found.get("state") or "open"),
            row=rows.get(parent.work_id),
            href=work_href(parent.work_id),
        )
    children: list[work_tree.TreeLine] = []
    items: Sequence[dict] | None = None
    unreadable = False
    reads = reads or _TreeReads(ref, issues)
    if counts is not None:
        items = await reads.read("sub_issues", ref.repository, ref.number)
        unreadable = items is None
        for item in items or ():
            child = WorkRef.from_issue(IssueRef(item["repository"], item["number"]))
            children.append(
                work_tree.tree_line(
                    child,
                    ref,
                    title=str(item.get("title") or ""),
                    state=str(item.get("state") or "open"),
                    row=rows.get(child.work_id),
                    href=work_href(child.work_id),
                )
            )
    diagram = await _wayfinder_diagram(app, ref, record, items or (), rows, reads=reads)
    if reads.stale:
        _refresh_tree(app, ref, reads)
    return work_tree.WorkTree(parent_line, tuple(children), counts, unreadable, diagram)


class _TreeReads:
    """A Work page tree's GitHub reads, drawn from what the cache holds (#3739).

    A held value is used even when out of date, so opening a page never waits on GitHub
    for a map its webhooks keep current; only a read with nothing held waits, and not even
    that with ``wait=False`` (#4639), which returns None and leaves it stale. Each read is
    kept, with whether it was out of date, so ``_refresh_tree`` can re-read them afterwards
    and tell the open pages to redraw only when GitHub's answer moved."""

    def __init__(self, ref: WorkRef, issues: Any) -> None:
        self.ref = ref
        self.issues = issues
        self.drawn: dict[tuple, Any] = {}
        self.stale = False

    async def read(self, name: str, *args: Any, wait: bool = True) -> Any:
        held = getattr(self.issues, f"held_{name}", None)
        try:
            value, fresh = held(*args) if held is not None else (None, False)
        except Exception:  # noqa: BLE001 -- read from GitHub instead
            logger.debug(
                "tree %s: held %s%s unreadable", self.ref.work_id, name, args, exc_info=True
            )
            value, fresh = None, False
        if value is None and wait:
            method = getattr(self.issues, name, None)
            try:
                value = await method(*args) if method is not None else None
            except Exception:  # noqa: BLE001 -- drawn without it, and said so
                logger.debug(
                    "tree %s: %s%s unreadable", self.ref.work_id, name, args, exc_info=True
                )
                value = None
            fresh = True
        self.drawn[(name, *args)] = value
        self.stale = self.stale or not fresh
        return value


def _refresh_tree(app: Any, ref: WorkRef, reads: _TreeReads) -> None:
    """Re-read a tree drawn from out-of-date rows in the background, one run per Work at a
    time, and redraw its open pages when GitHub's answer differs from what was drawn
    (#3739). The reads go through the shared cache's leases, so two pages or processes still
    fetch each row once."""

    async def again(name: str, *args: Any) -> Any:
        method = getattr(reads.issues, name, None)
        try:
            return await method(*args) if method is not None else None
        except Exception:  # noqa: BLE001 -- the next page build reads it again
            logger.debug("tree %s: %s%s refresh failed", ref.work_id, name, args, exc_info=True)
            return None

    async def run() -> None:
        drawn = list(reads.drawn.items())
        values = await asyncio.gather(*(again(*read) for read, _value in drawn))
        if any(
            value is not None and value != held
            for value, (_read, held) in zip(values, drawn, strict=True)
        ):
            wayfinder_map.bump_generation()
            app.state.app_state.bus.publish(WORKS_TOPIC)

    _run_behind(app, "work_tree_refreshes", ref, run)


async def _wayfinder_diagram(
    app: Any,
    ref: WorkRef,
    record: Any,
    items: Sequence[dict],
    rows: Mapping[str, FrontRow],
    *,
    reads: _TreeReads | None = None,
) -> wayfinder_map.Diagram | None:
    """A wayfinder map's diagram (#3627): its sub-issues as boxes, their "blocked by" as
    arrows, its body's fog and destination. None unless the issue is labelled a map and has
    sub-issues. Each ticket's title, state and type come from its own cached issue record,
    which webhooks keep current, before the sub-issue list's copy; the body and each ticket's
    dependencies are cached reads, marked out of date by their webhooks and drawn from what
    is held meanwhile (``_TreeReads``, #3739). Nothing here polls."""
    labels = record.get("labels") if isinstance(record, Mapping) else None
    if not items or not wayfinder_map.is_map(labels if isinstance(labels, list) else ()):
        return None
    issues = getattr(app.state, "issues", None)
    refs = [WorkRef.from_issue(IssueRef(item["repository"], item["number"])) for item in items]
    read = (reads or _TreeReads(ref, issues)).read
    body, *blockers = await asyncio.gather(
        read("issue_body", ref.repository, ref.number),
        *(read("blocked_by", child.repository, child.number) for child in refs),
    )
    lookup = getattr(issues, "cached_issues", None)
    try:
        held = lookup([(child.repository, child.number) for child in refs]) if lookup else {}
    except Exception:  # noqa: BLE001 -- the sub-issue list's own copy is drawn instead
        held = {}
    def closed(child: WorkRef, item: Mapping) -> bool:
        own = held.get((child.repository, child.number)) or {}
        return str(own.get("state") or item.get("state") or "").lower() == "closed"

    def key_of(repository: str, number: int) -> str:
        return WorkRef.from_issue(IssueRef(repository, number)).work_id

    mine = {child.work_id for child in refs}
    shut = {child.work_id for child, item in zip(refs, items, strict=True) if closed(child, item)}
    tickets = []
    for child, item, blocked in zip(refs, items, blockers, strict=True):
        own = held.get((child.repository, child.number)) or {}
        row = rows.get(child.work_id)
        blocked_by = wayfinder_map.blocked_keys(blocked or (), key_of)
        # Not started and still blocked by an open ticket of this map: that ticket's to
        # finish, not the owner's to start (#3736).
        waiting_on = [key for key in blocked_by if key in mine and key not in shut]
        unstarted = row is None or (
            row.attention is not None and row.attention.category == UNSTARTED
        )
        state = wayfinder_map.ticket_state(
            closed=child.work_id in shut,
            section=row.section if row is not None else None,
            # Running only while it works now (#5247), as the map's working count reads it.
            waits=not work_tree.working_now(row) if row is not None else False,
            held=bool(waiting_on) and unstarted,
        )
        # The ticket's own record first; the sub-issue list's copy for one never read (#3627).
        own_labels = own.get("labels") if "labels" in own else item.get("labels")
        tickets.append(
            wayfinder_map.Ticket(
                key=child.work_id,
                label=work_tree.label_in(child, ref),
                title=str(own.get("title") or item.get("title") or work_tree.label_in(child, ref)),
                href=work_href(child.work_id),
                state=state,
                kind=wayfinder_map.ticket_kind(own_labels if isinstance(own_labels, list) else ()),
                status=(row.line or row.status.headline) if row is not None else "",
                blocked_by=blocked_by,
                asks=(
                    wayfinder_map.question(row)
                    if row is not None and state == wayfinder_map.NEEDS_YOU
                    else None
                ),
            )
        )
    control = getattr(app.state, "control_db", None)
    diagram = wayfinder_map.layout(
        tickets,
        fog_items=wayfinder_map.fog(body or ""),
        goal=wayfinder_map.destination(body or ""),
        moved=control.wayfinder_layout(ref.work_id) if control is not None else None,
    )
    # "Waiting for you" starts with the question the map's front-page row leads with (#3696).
    plan = map_for(wayfinder_maps(getattr(_overview(app), "front", None)), ref.work_id)
    if plan is not None and diagram.questions:
        place = {item.work_id: index for index, item in enumerate(plan.questions)}
        ordered = sorted(diagram.questions, key=lambda item: place.get(item.work_id, len(place)))
        diagram = replace(diagram, questions=tuple(ordered))
    unread = body is None or any(blocked is None for blocked in blockers)
    return replace(diagram, partial=unread) if unread else diagram


def _overview(app: Any) -> Any:
    return getattr(getattr(app.state, "work_overview", None), "overview", None)


# --- rendering ------------------------------------------------------------------------------

# The Work page's sections, in the order the page shows them (#2218): the status story, the
# Work-level message box, the milestones, the result, the resolution (#2328), the workspace,
# then the collapsed Runs, Chats and technical details.
WORK_SECTIONS = (
    "status",
    "questions",
    "tree",
    "message",
    "lifecycle",
    "result",
    "screenshots",
    "issue",
    "resolution",
    "review",
    "workspace",
    "chats",
    "inspector",
)


# What each Work page section reads of the Work (#3228), from ``work_detail.html``, so a live
# build renders only the sections whose inputs moved: a review verdict moves the status, the
# milestones, the result and the details, but not the resolution, the workspace or the chats.
# ``line`` is the status as of the build, which also carries what moves with the clock. A
# section that starts reading more of the Work must say so here, or it shows stale markup.
SECTION_INPUTS: dict[str, Callable[[WorkDetail, Any], tuple]] = {
    # The status reads the whole card through its controls, and moves with every chat.
    "status": lambda d, line: (
        d.card, line, d.hidden, d.last_action, d.message_target, d.custom_title, d.chats,
        # Its controls and notes, as rendered: derived from the fields above today, named
        # here so a control that starts reading something else cannot go stale.
        d.attention, d.buttons, d.finish_control, d.star_control,
        d.last_action_followed, d.bring_back, d.merge_approval_control,
        d.approval, d.approval_cleared, d.approval_reason, d.approval_waits, d.pre_review_waits,
        d.diagram, d.ship_now_control, d.shipped, d.release_beside,
        d.release_line,
    ),
    # The open question boxes (#5400): fetched by the page, so drawn again only when a chat
    # starts or stops asking, never on a status tick that would clear a pick being made.
    "questions": lambda d, line: (
        d.card.work_id,
        tuple(
            (a.session_key, a.interaction, a.question, a.question_ids)
            for a in d.card.attention
            if a.asks
        ),
        getattr(d.card.derived, "kind", None),
        getattr(d.card.derived, "question_ids", ()),
    ),
    # The issue's parent and sub-issues (#3622), each line as the front page last drew it.
    "tree": lambda d, line: (d.tree,),
    "message": lambda d, line: (d.card, line, d.message_target, d.chats),
    "lifecycle": lambda d, line: (d.card.derived, line.milestones),
    "result": lambda d, line: (
        d.card.outputs, d.card.staging, d.card.verification
    ),
    "screenshots": lambda d, line: (d.screenshots,),
    "issue": lambda d, line: (d.card.work_id, d.issue_text),
    "resolution": lambda d, line: (d.resolution, d.resolution_behind),
    "review": lambda d, line: (d.card.work_id, d.review),
    "workspace": lambda d, line: (
        d.card.work_id, d.card.workspace_note, d.card.workspace, d.workspace, d.workspace_rows
    ),
    "chats": lambda d, line: (d.card.work_id, d.card.derived, d.chats, d.unplaced),
    "inspector": lambda d, line: (
        d.card.work_id, d.chats, d.verifications, d.workspace,
    ),
}


# Which section shows which pre-rendered fragment (``work_detail.html``); no other reads one.
SECTION_FRAGMENTS: dict[str, tuple[str, ...]] = {
    "inspector": ("workspace_html",),
}


def render_work_sections(
    templates: Any,
    detail: WorkDetail,
    *,
    names: Sequence[str] = WORK_SECTIONS,
    previous: Mapping[str, tuple[tuple, str]] | None = None,
) -> list[tuple[str, str]]:
    """The Work page's sections in ``names``, each rendered on its own.

    With ``previous`` (``render_changed_sections``), a section whose inputs are as they were
    keeps its markup and is not rendered again.
    """
    return [
        (name, html)
        for name, (_inputs, html) in render_changed_sections(
            templates, detail, names=names, previous=previous or {}
        ).items()
    ]


def render_changed_sections(
    templates: Any,
    detail: WorkDetail,
    *,
    names: Sequence[str] = WORK_SECTIONS,
    previous: Mapping[str, tuple[tuple, str]],
) -> dict[str, tuple[tuple, str]]:
    """``name -> (inputs, html)``, rendering only the sections whose ``SECTION_INPUTS`` moved
    since ``previous`` (#3228). Counted as ``work_counter.WORK_SECTION`` per render."""
    from .work_workspace_view import render_work_workspace

    line = detail.line
    template = templates.get_template("partials/work_detail.html")
    # The workspace fragment, built only for the section that shows it (#3228): a status or
    # chats change does not render it.
    builders: dict[str, Callable[[], str]] = {
        "workspace_html": lambda: (
            render_work_workspace(templates, detail.workspace, show_verifications=False)
            if detail.workspace is not None
            else ""
        ),
    }
    built: dict[str, str] = {}

    def extra(name: str) -> dict[str, Any]:
        fragments = {key: "" for key in builders}
        for key in SECTION_FRAGMENTS.get(name, ()):
            if key not in built:
                work_counter.count(work_counter.WORK_FRAGMENT)
                built[key] = builders[key]()
            fragments[key] = built[key]
        return {"status": line, **fragments}

    rendered: dict[str, tuple[tuple, str]] = {}
    for name in names:
        inputs = SECTION_INPUTS[name](detail, line)
        kept = previous.get(name)
        if kept is not None and kept[0] == inputs:
            rendered[name] = kept
            continue
        work_counter.count(work_counter.WORK_SECTION)
        rendered[name] = (inputs, template.render(section=name, detail=detail, **extra(name)))
    return rendered


# The front page's live parts (#2219), each its own stream event and swap target, in the order
# the page lists them (#3818): the Work sections swap keyed by Work, the board line and the
# other activity whole. ``starred`` leads them (#4121), then ``opened`` (#4962). Each Needs you
# group is its own part, named by its category (#5131), at its place on the page
# (``work_attention.PLACE_GROUPS``).
FRONT_GROUP_PARTS = tuple(category for groups in PLACE_GROUPS.values() for category in groups)
FRONT_ROW_PARTS = frozenset(
    {
        "starred", "opened", "active", "waiting", "live", "try", "testing",
        "finished", "parked", "stopped", "hidden", *FRONT_GROUP_PARTS,
    }
)
FRONT_PARTS = (
    "summary", "starred", "opened", *PLACE_GROUPS["start"], *PLACE_GROUPS["release"],
    *PLACE_GROUPS["stuck"], "active", *PLACE_GROUPS["cleanup"], "testing", "waiting",
    "live", "try", "finished", "parked", "stopped", "board",
)
# The ``/events?view=`` values that show Works: the front page, ``/works?view=hidden`` and the
# default ``/works`` list. Every other page's stream neither subscribes to ``works`` nor sends it.
WORKS_FRONT_VIEW = "works"
WORKS_HIDDEN_VIEW = "works-hidden"
WORKS_INDEX_VIEW = "works-index"
# The Inbox page (#5349, ``/inbox``): Needs you as cards, its count and the rest of the deck.
WORKS_INBOX_VIEW = "works-inbox"
WORKS_VIEWS = frozenset({WORKS_FRONT_VIEW, WORKS_HIDDEN_VIEW, WORKS_INDEX_VIEW, WORKS_INBOX_VIEW})


class RowRenders:
    """Each front-page and ``/works`` row rendered once per revision, for every tab (#3228).

    A pass that changed one Work of a hundred re-renders that one row: the others are served
    from here. The key is everything the row's macro reads besides its card's facts, which
    ``FrontRow.revision`` already covers. Bounded, like ``SharedFragments``: an entry
    nobody has asked for in a while is the first to go.
    """

    MAXSIZE = 1000

    def __init__(self) -> None:
        self._entries: OrderedDict[tuple, Markup] = OrderedDict()

    def get(self, key: tuple, build: Callable[[], Any]) -> Markup:
        html = self._entries.get(key)
        if html is None:
            work_counter.count(work_counter.WORK_ROW)
            html = Markup(str(build()))
            self._entries[key] = html
            while len(self._entries) > self.MAXSIZE:
                self._entries.popitem(last=False)
        else:
            self._entries.move_to_end(key)
        return html


def row_renders(app_state: Any) -> RowRenders:
    """The web process's one ``RowRenders``, kept on ``app.state`` (or a test's stand-in)."""
    renders = getattr(app_state, "work_row_renders", None)
    if renders is None:
        renders = RowRenders()
        try:
            app_state.work_row_renders = renders
        except AttributeError:  # a stand-in that cannot hold it renders every row
            pass
    return renders


def row_stub(work_id: str, revision: str, *, tag: str = "article") -> Markup:
    """A row the reader already shows at this revision: ``keyed-works`` keeps its own node.

    Sent in place of the row on a stream that already sent it, so a push carries only the
    rows that changed, and still says where every row goes.
    """
    return Markup(
        '<{0} hidden data-work-same data-work-id="{1}" data-work-rev="{2}"></{0}>'
    ).format(Markup(tag), work_id, revision)


def row_sig(work_id: str, revision: str) -> str:
    """A row's short fingerprint: 32-bit FNV-1a of ``"<work_id> <revision>"``, as hex.

    ``work_list.js`` (``rowSig``) sends one per row a page shows when its stream connects
    (``?sig=``), so the stream need not send those rows again (#3228). Nothing is trusted from
    it: a fingerprint names a row the reader claims to hold, and a wrong claim only means that
    row arrives as a placeholder, which the page answers by reconnecting without it.
    """
    value = 0x811C9DC5
    for char in f"{work_id} {revision}":
        value = ((value ^ ord(char)) * 0x01000193) & 0xFFFFFFFF
    return f"{value:08x}"


class SentRows(dict):
    """A stream's record of the rows its reader holds: ``(part, work_id) -> revision`` for what
    it sent, and ``held``, the fingerprints the reader named when it connected (``row_sig``)."""

    MAX_SIGS = 400

    def __init__(self, sig: str = "") -> None:
        super().__init__()
        self.held = set(part for part in sig.split(".")[: self.MAX_SIGS] if len(part) == 8)


def mark_sent(sent: dict, shown: set[str], part: str, work_id: str, revision: str) -> bool:
    """Record a row a stream is sending; True when its reader already holds it, so it can go
    as a ``row_stub``: it sent that revision before, or the reader named it on connecting. A
    Work's second row in one part always goes whole: its first row takes the node the page
    holds, and a placeholder would find nothing left to keep."""
    slot = (part, work_id)
    held = sent.get(slot) == revision
    if slot not in sent and row_sig(work_id, revision) in getattr(sent, "held", ()):
        held = True
    held = held and work_id not in shown
    shown.add(work_id)
    sent[slot] = revision
    return held


def forget_unsent(sent: dict, part: str, html: str) -> None:
    """Drop the rows ``part`` no longer lists from a stream's ``sent``: the page removes them,
    so one coming back later must be sent whole, not as a placeholder."""
    held = getattr(sent, "held", None)
    for slot in [slot for slot in sent if slot[0] == part]:
        if f'data-work-id="{slot[1]}"' not in html:
            if held:
                held.discard(row_sig(slot[1], sent[slot]))
            del sent[slot]


def front_row_html(
    overview: WorkOverview,
    *,
    renders: RowRenders | None,
    part: str = "",
    sent: dict | None = None,
) -> Callable[..., Markup]:
    """The ``row_html`` ``work_front.html`` calls for each row (its ``put`` macro).

    ``renders`` reuses rows built for an earlier pass; ``sent`` is a stream's record of the
    rows it already sent its reader, ``(part, work_id) -> revision``, and a row it holds at
    that revision goes as a ``row_stub`` (#3228).
    """
    one_repository = overview.front.one_repository
    shown: set[str] = set()

    def row_html(macro: Any, item: Any, **flags: Any) -> Markup:
        work_id = item.card.work_id
        revision = item.revision
        if sent is not None:
            if mark_sent(sent, shown, part, work_id, revision):
                return row_stub(work_id, revision)
        if renders is None:
            return Markup(macro(item, **flags))
        key = (
            macro.name,
            work_id,
            revision,
            item.section,
            item.reason,
            repr(item.attention),
            repr(item.status),
            one_repository,
            tuple(sorted(flags.items())),
        )
        return renders.get(key, lambda: macro(item, **flags))

    return row_html


def render_work_front(
    templates: Any,
    overview: WorkOverview,
    part: str,
    *,
    renders: RowRenders | None = None,
    sent: dict | None = None,
    opened: Sequence[FrontRow] = (),
) -> str:
    """One front-page part; ``renders`` and ``sent`` as in ``front_row_html``, ``opened`` the
    Recently opened rows (``opened_rows``)."""
    html = templates.get_template("partials/work_front.html").render(
        work_overview=overview,
        part=part,
        opened_rows=opened,
        row_html=front_row_html(overview, renders=renders, part=part, sent=sent),
    )
    if sent is not None:
        forget_unsent(sent, part, html)
    return html


def render_work_other(templates: Any, overview: WorkOverview) -> str:
    return templates.get_template("partials/work_other.html").render(work_overview=overview)


def render_work_other_decks(templates: Any, overview: WorkOverview) -> str:
    return templates.get_template("partials/work_other_decks.html").render(work_overview=overview)


def other_deck_work(app: Any, ref: WorkRef) -> OtherDeckWork | None:
    """The issue as another deck's Work, read fresh from the cached lists, or None (#3834).

    The Work page and Take over ask this rather than the last overview, so a press made
    after the issue came to this deck is refused instead of reassigning it again.
    """
    _, backlog = _board_and_backlog(app)
    found = other_deck_works(
        backlog, now=datetime.now(UTC), mine=getattr(app.state, "deck_claims", None)
    )
    item = next((item for item in found if item.work_id == ref.work_id), None)
    return dress_other_decks(app, (item,), backlog)[0] if item is not None else None


def _spec_label(app: Any, repository: str) -> str:
    try:
        policy = app.state.work_release.ports.policy(repository)
    except Exception:  # noqa: BLE001 -- no policy read: no spec-only label known
        return ""
    return str(getattr(policy, "spec_only_label", "") or "")


def dress_other_decks(
    app: Any, items: Sequence[OtherDeckWork], backlog: Any
) -> tuple[OtherDeckWork, ...]:
    """Each of another deck's Works with the facts your own read and its status (#3855).

    Local reads only, as ``gather_facts``: the cached open pull requests joined to the issue,
    their cached rows, and the marks and newest comment the webhook log left
    (``issue_marks``, ``issue_latest_comment``). No GitHub call.
    """
    from ..issue_latest_comment import comment_positions
    from ..issue_marks import issue_marks

    if not items:
        return ()
    by_issue = _open_pulls(backlog)
    inputs = [
        (item, by_issue.get(f"{item.ref.repository}#{item.ref.number}".lower(), ()))
        for item in items
    ]
    urls = [url for item, pulls in inputs for url in discovery_urls(item.ref, pulls)]
    rows = _cached_pulls(app, urls)
    labels: dict[str, str] = {}
    dressed = []
    for item, pulls in inputs:
        item = replace(item, facts=work_facts(item.ref, rows=rows, open_pulls=pulls))
        key = f"{item.ref.repository}#{item.ref.number}"
        repository = item.ref.repository.lower()
        if repository not in labels:
            labels[repository] = _spec_label(app, item.ref.repository)
        marks = issue_marks(key)
        status = other_deck_status(
            item,
            marks=marks,
            newest_comment=comment_positions(key)[1],
            spec_label=labels[repository],
        )
        verdicts = tuple(
            (output.url, mark)
            for output in item.outputs
            if output.head and (mark := marks.verdict(output.head)) is not None
        )
        dressed.append(replace(item, status=status, verdicts=verdicts))
    return tuple(dressed)
