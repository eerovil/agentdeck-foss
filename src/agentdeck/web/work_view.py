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
import functools
import json
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata
from collections import Counter, OrderedDict
from collections.abc import Callable, Collection, Coroutine, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any

import httpx
from markupsafe import Markup

from .. import (
    deck_notices,
    keep_warm,
    live_chats,
    live_prototype,
    new_work,
    review_history,
    review_refs,
    row_counts,
    voice_lines,
    watch_retry,
    wayfinder_map,
    work_counter,
    work_date,
    work_timeline,
    work_tree,
    work_waits,
)
from ..board_watch import BOARD_TOPIC
from ..chat_notes import TOPIC as CHAT_NOTES_TOPIC
from ..chat_owners import controller_chat_link, owner_of_issue
from ..epic_answers import epic_asks, tell_asked
from ..jobs import WorkRows, rows_for_work
from ..loop_watchdog import steps_since
from ..memory_retry import wake_pending as memory_wake_pending
from ..models import BACKGROUND_ACTIVITIES, IssueRef
from ..poller_engine import verification
from ..quota_retry import message_id_for as quota_retry_message_id
from ..run_evidence import DEFAULT_DIRNAME as EVIDENCE_DIRNAME
from ..run_evidence import RunEvidenceLedger
from ..runtime_feed import RUNTIME_TOPIC
from ..scheduled_messages import ScheduledMessage
from ..staging_deploys import staging_copy
from ..state import READ, REVIEWS_TOPIC, chat_topic
from ..triage import CAUSE_UNREAD, KIND_WAITING, attention_card
from ..wake_on import (
    KIND_NEEDS_YOU,
    KIND_WATCH,
    NeedsYouStop,
    WakeRequest,
)
from ..work import Work, WorkRef, work_id_for
from ..work_actions import (
    ActionButton,
    WorkActionPress,
    buttons,
    finish_control,
    star_control,
)
from ..work_attention import (
    ISSUE_CLOSED,
    MERGE,
    NEEDS_ANSWER,
    UNSTARTED,
    OperatorAttention,
    operator_attention,
)
from ..work_chats import ChatRow, chat_rows, replied, star_rows
from ..work_controller import view as controller_view
from ..work_date import WorkDate
from ..work_drafts import WAITING, Draft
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
    source_size,
    work_facts,
    work_finished_at,
)
from ..work_hidden import (
    asked_now,
    box_question_ids,
)
from ..work_overview import (
    CONTINUED_GRACE,
    MAX_DASHBOARD_WORKS,
    RECENT_CHAT,
    RECENT_WORK,
    OtherChat,
    OtherDeckWork,
    WorkAttention,
    WorkCandidate,
    WorkCard,
    WorkChat,
    as_shown,
    attribute_insights,
    build_work_card,
    chat_job_pending,
    chat_legs,
    chat_row,
    continued_at,
    front_page_works,
    in_inventory,
    other_activity,
    other_deck_status,
    other_deck_works,
    own_chats,
    unstarted_issues,
    work_candidates,
    work_chats,
    work_href,
    work_jobs,
    work_project,
    work_title,
)
from ..work_resolution import WorkResolution
from ..work_status_log import GONE, StatusPoint, changes
from ..work_stops import FORGET_AFTER, facts_mark, is_unseen, track_stops, utc
from ..work_story import (
    DRAFT_STEP,
    FINISHED_SHOWN,
    NEEDS_YOU,
    PERSON_STEPS,
    YOUR_TURN,
    FrontRow,
    FrontSections,
    MessageTarget,
    WorkStatus,
    all_landed,
    asking,
    front_row,
    front_sections,
    idle_deadline,
    message_target,
    opening_chat,
    shown_stage,
    waiting_attention,
    work_status,
)
from ..work_waits import Wait
from ..work_workspace import (
    WorkPullRequest,
    WorkWorkspace,
    gather_work_workspace,
    parse_work_id,
    run_verifications,
)
from ..work_workspace_claims import WorkspaceClaim, read_claims_of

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


def _degraded(source: str) -> None:
    found = _DEGRADED.get()
    if found is not None and source not in found:
        found.append(source)


# --- shared reads ---------------------------------------------------------------------------


# A slow Runtime must not hold the dashboard's Work cards back; a missed read shows no
# verification, never "verified".
_RUNTIME_READ_TIMEOUT_S = 5.0

# How soon dates that could not be read are read again (#5766).
_DATES_AGAIN = timedelta(minutes=1)


async def _runtime_rows(
    client: httpx.AsyncClient,
    path: str,
    key: str,
    params: dict | None = None,
    *,
    strict: bool = False,
    times: StepTimes | None = None,
) -> list[dict]:
    """The rows under ``key`` of the Runtime's ``path``; none when unread, or with
    ``strict`` an error, so a caller can tell an unread list from an empty one (#4326)."""
    try:
        if times:
            times.begin("http." + key)
        response = await client.get(path, params=params, timeout=_RUNTIME_READ_TIMEOUT_S)
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        if times:
            times.begin("failed." + key)
        _degraded(f"runtime{path}")
        if strict:
            raise
        return []
    found = payload.get(key) if isinstance(payload, dict) else None
    if times:
        times.begin("rows" if isinstance(found, list) else "invalid." + key)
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


async def runtime_queue(
    app: Any, *, work_id: str = "", times: StepTimes | None = None,
) -> list[dict]:
    """The Runtime's live job queue, or no rows when it cannot be reached.

    ``work_id`` asks for only the rows that Work's page reads (#2837). Filtered here as well,
    so a Runtime from before the filter, which sends the whole queue, gives the same rows.
    """
    client: httpx.AsyncClient | None = getattr(app.state, "runtime_http", None)
    if client is None:
        return []
    if not work_id:
        return await _runtime_rows(client, "/jobs", "jobs")
    rows = await _runtime_rows(client, "/jobs", "jobs", {"work_id": work_id}, times=times)
    return rows_for_work(rows, work_id)


async def _listed_evidence(
    app: Any, client: httpx.AsyncClient, work_ids: Sequence[str]
) -> list[list[dict]] | None:
    """The front page's evidence, one batch per Work, from one request a pass (#6283).

    The rows are kept between passes and the Runtime sends only those whose file changed. A
    failed read gives no rows, as it does for one Work; None is a Runtime from before this
    route, which a deploy restarts after the web process.
    """
    if not work_ids:
        return []
    held: dict[str, dict] = getattr(app.state, "work_evidence", None) or {}
    marks = {work_id: held[work_id]["mark"] if work_id in held else "" for work_id in work_ids}
    try:
        response = await client.post(
            "/job-evidence", json={"marks": marks}, timeout=_RUNTIME_READ_TIMEOUT_S
        )
        if response.status_code == 405:
            return None
        response.raise_for_status()
        changed = response.json()["changed"]
        # Only the listed Works are kept, so this never grows with the deck's history.
        kept = {work_id: changed.get(work_id) or held[work_id] for work_id in work_ids}
        rows = [entry["rows"] for entry in kept.values()]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        _degraded("runtime/job-evidence")
        return []
    app.state.work_evidence = kept
    return rows


async def runtime_jobs(
    app: Any, work_ids: Sequence[str], *, queue: list[dict] | None = None,
    times: StepTimes | None = None, listed: bool = False,
) -> list[dict]:
    """These Works' verification jobs: their retained evidence plus the live queue (#2148).

    One queue read for all of them (none when ``queue`` was already read this pass), and only
    these Works' evidence: the ledger keeps every finished job, so reading all of it would
    grow with the deck's whole history. ``listed`` is the front page's list, read in one
    request (``_listed_evidence``). An unreachable runtime gives no rows, which the cards
    show as no verification.
    """
    client: httpx.AsyncClient | None = getattr(app.state, "runtime_http", None)
    if client is None:
        return []
    evidence = await _listed_evidence(app, client, work_ids) if listed else None
    if evidence is None:
        evidence = await asyncio.gather(
            *(
                _runtime_rows(
                    client, "/job-evidence", "evidence", {"work_id": work_id}, times=times
                )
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


# How long a chat's registered restart nudge counts as its Work's next step (#5495). The deploy
# restarts a held-back runtime anyway after ``QUIET_WAIT_S`` (30 min, scripts/deploy-live.sh);
# a nudge registered when no restart is coming must not hide an idle Work for the registry's
# whole 24-hour TTL.
RESTART_NUDGE_HOLD = timedelta(minutes=60)

# How long an agent's stop must last before its Work reads as stopped (#6257). Of 650 such
# entries on 22-25 December 2026, 414 ended by themselves sooner; twice as long ends 44 more.
YOUR_TURN_SETTLE = timedelta(seconds=60)
# How long after its chat's last message a stopped agent has to record what it waits for, once
# the deck has asked it (#6346). One that stopped longer ago is never asked.
STOPPED_ASK_LIMIT = timedelta(minutes=10)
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
    return frozenset(wake_ons_by_work(app, projection, waits=waits, chats=chats))


def wake_ons_by_work(
    app: Any, projection: Any, *, waits: Sequence[Any] | None = None, chats: Any = READ
) -> dict[str, Any]:
    """The wake-on each Work of ``waiting_work_ids`` waits for, the soonest of several."""
    if waits is None:
        registry = _wake_registry(app)
        if registry is None:
            return {}
        try:
            waits = registry.all()
        except Exception:  # noqa: BLE001 -- an unreadable registry keeps no Work current
            return {}
    waits = [wait for wait in waits if wait.kind not in UNTIED_KINDS]
    if not waits:
        return {}
    works_of = _direct_works(projection, {wait.chat_id for wait in waits})
    state = getattr(app.state, "app_state", None)
    found: dict[str, Any] = {}
    for wait in sorted(waits, key=lambda wait: wait.deadline):
        works = works_of.get(wait.chat_id, ())
        candidates = wait_works(state, wait, works, chats=chats)
        if len(candidates) == 1 and set(candidates) <= set(works):
            found.setdefault(next(iter(candidates)), wait)
    return found


#: How long a command an agent left running counts as what its Work waits for (#6429). Of 541
#: that outlived their chat's turn in 45 days to 27 December 2026, the longest ran 112 minutes
#: more; a dev server never ends, and past this its Work reads as stopped again.
BACKGROUND_RUN_LIMIT = timedelta(hours=2)
MAC_RUN_TITLE = "the Mac command you approved"


def _mac_runs(app: Any, now: datetime) -> dict[str, datetime]:
    """The approved Mac commands still running, by the session key that asked (#6513)."""
    control = getattr(app.state, "control_db", None)
    if control is None:
        return {}
    try:
        return control.mac_runs_going(now - BACKGROUND_RUN_LIMIT)
    except Exception:  # noqa: BLE001 -- an unreadable ledger hides no Work
        logger.warning("could not read the running Mac commands", exc_info=True)
        return {}


def _direct_chats(work: Work | None) -> set[str]:
    return {m.chat_id for m in work.memberships if m.direct} if work is not None else set()


def core_waits(told: Mapping[str, list], work: Work | None) -> list[Wait]:
    """Both pages need to show messages that only the person can settle (#6695)."""

    def instant(at: float | None) -> datetime | None:
        return datetime.fromtimestamp(at, UTC) if at is not None else None

    return [
        Wait(
            "" if wait.who == "not known" else wait.who,
            wait.kind,
            wait.thing,
            instant(wait.since),
            instant(wait.until),
        )
        for chat in _direct_chats(work)
        for wait in told[chat]
    ]


def background_waits(
    app: Any,
    snapshot: Any,
    work: Work | None,
    now: datetime,
    mac_runs: Mapping[str, datetime] | None = None,
) -> list[Wait]:
    """What wakes the Work's own idle agent when it ends: the command it left running, the
    newest named, and one the person approved on the Mac (``mac_runs``, #6513).

    Read only for a chat its provider says is kept going by such a command alone, so few
    transcripts are opened. One that cannot be read or named there is still a wait (#6701), for
    as long after the chat last moved. A reviewer's or a helper's is not the Work's wait.
    """
    from ..agent_review import is_reviewer_prompt
    from ..providers import PROVIDERS
    from .background_view import command_title  # imports this module

    found, approved, unnamed, unknown = [], [], [], False
    for chat_id in {m.chat_id for m in (work.memberships if work is not None else ()) if m.direct}:
        legs = snapshot.legs.get(chat_id, ()) or (chat_id,)
        for key in legs:
            session = snapshot.state.sessions.get(key)
            if (
                session is None
                or session.parent_session_key
                or session.is_delegated
                or is_reviewer_prompt(session.initial_prompt)
            ):
                continue
            if (started := (mac_runs or {}).get(key)) is not None:
                approved.append(started)
            session = as_shown(session, snapshot.presentation)
            if session.state_unknown and not unknown:  # its present session speaks for a chat
                present, _ = chat_row(snapshot.state, chat_id, legs, snapshot.chats)
                unknown = present is not None and present.key == key
            if not session.only_command:
                continue
            account = next((a for a in app.state.accounts if a.key == session.account_key), None)
            commands = ()
            if account is not None:
                try:
                    provider = PROVIDERS[account.provider_id]
                    commands = provider.background_commands(account, session)
                except Exception:  # noqa: BLE001 -- one unreadable transcript hides no Work
                    logger.warning("could not read %s's background commands", key, exc_info=True)
            dated = [command for command in commands if command.started_at]
            found += dated
            if not dated and session.last_activity is not None:
                unnamed.append(_utc(session.last_activity) + BACKGROUND_RUN_LIMIT)
    waits = []
    live = [c for c in found if now < c.started_at + BACKGROUND_RUN_LIMIT]
    if live:
        newest = max(live, key=lambda command: command.started_at)
        more = f" (+{len(live) - 1} more)" if len(live) > 1 else ""
        waits.append(Wait(
            work_waits.PROGRAM, work_waits.COMMAND,
            f"its background run: {command_title(newest).rstrip('.')}{more}",
            newest.started_at, newest.started_at + BACKGROUND_RUN_LIMIT,
        ))  # fmt: skip
    if approved and now < (since := max(approved)) + BACKGROUND_RUN_LIMIT:
        waits.append(Wait(
            work_waits.PROGRAM, work_waits.MAC_COMMAND, MAC_RUN_TITLE,
            since, since + BACKGROUND_RUN_LIMIT,
        ))  # fmt: skip
    if unnamed and now < (until := max(unnamed)):
        waits.append(work_waits.unknown(until))
    elif unknown:  # nobody can tell whether its agent stopped (#6721)
        waits.append(work_waits.not_told())
    return waits


def _action_answered(app: Any, work_id: str, waits: Sequence[Wait], view: Any) -> bool:
    """Whether a Mac command among ``waits`` was approved after the agent's request before its
    live check (#6513). A request recorded since the command started is a new one and is asked."""
    approved = next((w.since for w in waits if w.kind == work_waits.MAC_COMMAND), None)
    if approved is None or not view.has(controller_view.LIVE_ACTION):
        return False
    check = app.state.control_db.work_live_check(work_id)
    return check is not None and check.checked_at is not None and check.checked_at < approved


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
    return read_claims_of(db_path, work_ids)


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


def _quota_retry_id(session: Any) -> str | None:
    """Of the retry on its way, also while the answer is old for a moment."""
    told = getattr(session, "told", None)
    return quota_retry_message_id(session, replace(told, confirmed=True)) if told else None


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
        session = as_shown(sessions.get(insight.session_key), presentation)
        shown = presentation.display(session) if session is not None and presentation else session
        asks, question, interaction, header, key, ids = _open_question(
            state, assistant, insight, session
        )
        if insight.cause == CAUSE_UNREAD and not (asks or interaction):
            interaction = CAUSE_UNREAD
        retry_id = _quota_retry_id(session)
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
    # Each visible Deckhand card's rendered attention state, by session key: one walk of the
    # insights per pass, not one per Work card (#2841).
    insight_states: dict[str, str] = field(default_factory=dict)
    # Every scheduled/dispatching message id in one pass-wide DB read. A cancelled or failed
    # quota retry is absent, so its stopped chat returns to Needs you (#2928 review).
    pending_message_ids: frozenset[str] = frozenset()
    # The quota retries a person cancelled: their chat is theirs, not a bug (#4074).
    cancelled_retry_ids: frozenset[str] = frozenset()
    # The chats a message is being handed to, or was just delivered to (#3084).
    message_handoffs: dict[str, datetime] = field(default_factory=dict)
    # Every wake-on, read with the pass (#4845); ``None`` when not, and ``waiting_work_ids``
    # reads the registry itself.
    waits: tuple | None = None
    # ``unstarted_issues`` of the pass's backlog, read with it (#4845); ``None`` when not.
    unstarted: dict | None = None
    # Each chat's restart-nudge registration by chat identity (#5495), read with the pass.
    dates: dict[str, WorkDate] = field(default_factory=dict)
    dates_held: datetime | None = None  # when ``dates`` were read, if not by this pass
    restart_nudges: dict[str, datetime] = field(default_factory=dict)
    # ``Db.controller_starts``, read with the pass (#6358).
    controller_starts: Mapping[str, tuple[str, str]] | None = None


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


def _cached_pulls(
    app: Any, urls: Sequence[str], *, strict: bool = False, times: StepTimes | None = None,
) -> dict[str, dict]:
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
        if times:
            times.begin("epic.cache")
        records = lookup(wanted)
        if times:
            times.begin("epic.decode")
    except Exception:  # noqa: BLE001 -- unknown pull request state is never a guess
        if times:
            times.begin("epic.cache_failed")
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
    pending_message_ids: frozenset[str]
    cancelled_retry_ids: frozenset[str]
    message_handoffs: dict[str, datetime]
    chats: Any = READ
    work_links: tuple | None = None
    wake_fresh: tuple | None = None
    unstarted: dict | None = None
    restart_nudges: tuple[tuple[str, float], ...] = ()
    dates: dict[str, WorkDate] = field(default_factory=dict)
    dates_held: datetime | None = None  # when ``dates`` were read, if not by this pass
    controller_starts: Mapping[str, tuple[str, str]] | None = None
    unread: tuple[str, ...] = ()


def _wake_registry(app: Any) -> Any:
    return getattr(getattr(app.state, "wake_on", None), "registry", None)


def _pass_reads(app: Any) -> _PassReads:
    """Every file and database read the pass makes (#2841, #4845).

    The rule: the pass's part on the event loop reads only Python objects the loop itself
    changes (the deck state's maps, the chat board's rows, the bus, the deck's memos). Every
    SQLite statement and every file read or ``stat``, a read behind a store's lock included,
    is made here, in a worker thread when ``gather_pass_off_loop`` runs it, and handed in as
    a value: the Poller board, the cached backlog and its unstarted issues (``deck_claims``
    reads the accounts and the Poller overlays), the control DB's names,
    the chat map, the Work link rows and the wake-on file.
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
    not_read = getattr(getattr(app.state, "injector", None), "unread_sessions", None)
    try:
        unread = not_read() if not_read is not None else ()
    except Exception:  # noqa: BLE001 -- the page goes on without them
        _degraded("unread_messages")
        logger.warning("Which messages were not read is unknown", exc_info=True)
        unread = ()
    dates, dates_held = _work_dates(app)
    starts = getattr(getattr(state, "db", None), "controller_starts", None)
    return _PassReads(
        board=board,
        backlog=backlog,
        titles=_custom_titles(app),
        agent_titles=_agent_titles(app),
        chat_titles=_chat_titles(app),
        pending_message_ids=pending_message_ids,
        cancelled_retry_ids=cancelled_retry_ids,
        message_handoffs=message_handoffs,
        unread=unread,
        # Before the chat map, so a start read here has its chat in the map read after it.
        controller_starts=starts() if starts is not None else None,
        chats=state.chat_snapshot() if hasattr(state, "chat_snapshot") else READ,
        work_links=links() if links is not None else None,
        wake_fresh=wake_fresh,
        unstarted=unstarted_issues(
            backlog, now=now, mine=getattr(app.state, "deck_claims", None), dated=dates
        ),
        restart_nudges=_read_restart_nudges(app),
        dates=dates,
        dates_held=dates_held,
    )


def _work_dates(app: Any) -> tuple[dict[str, WorkDate], datetime | None]:
    """Every Work's date (``work_date``, #5766), and None. Unreadable answers the ones read
    last with when that was, and marks the pass degraded: the dates are judged as of then, so
    none passes or goes until they can be read. With none read since the start it raises, so
    the last page stays up rather than every dated Work asking at once."""
    read = getattr(getattr(app.state, "control_db", None), "work_dates", None)
    if read is None:
        return {}, None
    try:
        dates = read()
    except sqlite3.Error:
        known = getattr(app.state, "work_dates_read", None)
        if known is None:
            raise
        _degraded("work_dates")
        logger.warning("Unreadable Work dates; keeping the last ones", exc_info=True)
        return known
    app.state.work_dates_read = (dates, datetime.now(UTC))
    return dates, None


def _read_restart_nudges(app: Any) -> tuple[tuple[str, float], ...]:
    """The restart-nudge registry's ``(session key, registered at)`` pairs (#5495), read off
    the loop with the pass, again only once the file was replaced: two writes within one clock
    tick share an mtime, never an inode (#6292). Unreadable is none."""
    settings = getattr(getattr(app.state, "config", None), "restart_nudge", None)
    if settings is None:
        return ()
    from ..restart_nudge import RestartNudgeRegistry
    from ..shared_file import stamp as file_stamp

    try:
        stamp = file_stamp(settings.path)
    except OSError:
        return ()
    if stamp is None:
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


async def gather_pass_off_loop(app: Any, times: StepTimes | None = None) -> _Pass:
    """``gather_pass`` with its file and database reads in a thread, so a rebuild of the Work
    cards does not hold every other request on the event loop while it reads (#2841). The
    in-memory snapshot is still taken on the loop, where the state it reads is changed."""
    reads = await _page_thread(times, _pass_reads, app)
    if times:
        times.begin("snapshot")
    return gather_pass(app, reads)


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
    except Exception:  # noqa: BLE001 -- the registry is asked itself (``wake_ons_by_work``)
        logger.debug("wake-on registry not adopted for the Work overview", exc_info=True)
        waits = None
    insights = tuple(assistant.visible_insights) if assistant is not None else ()
    shown = {insight.session_key for insight in insights}
    insights += tuple(
        attention_card(key, KIND_WAITING, CAUSE_UNREAD) for key in reads.unread if key not in shown
    )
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
        insight_states=assistant_insight_states(assistant) if assistant is not None else {},
        pending_message_ids=reads.pending_message_ids,
        cancelled_retry_ids=reads.cancelled_retry_ids,
        message_handoffs=reads.message_handoffs,
        waits=waits,
        unstarted=reads.unstarted,
        restart_nudges=_chat_restart_nudges(state, reads.restart_nudges, chats),
        dates=reads.dates,
        dates_held=reads.dates_held,
        controller_starts=reads.controller_starts,
    )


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


def time_deadline(now: datetime, *values: Any) -> datetime | None:
    """The first moment after ``now`` a clock-derived state of these may change."""
    return min(
        (
            moment
            for value in values
            for stamp in _stamps(value)
            for gap in _TIME_THRESHOLDS
            if (moment := stamp + gap) > now
        ),
        default=None,
    )


#: Published when a derived status's own inputs move: a wake-on (#2895).
WORK_INPUTS_TOPIC = "work_inputs"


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


def _resume_waits(snapshot: Any, work: Work | None) -> list[Wait]:
    """The deck itself starts one of the Work's chats again (#6257).

    A message handed to the chat counts for ``HANDOFF_GRACE``, as the turn it starts shows as
    running only seconds later (#3084), unless the agent has answered it since. A registered
    restart nudge counts for ``RESTART_NUDGE_HOLD`` (#5495).
    """
    from ..work_derived import HANDOFF_GRACE

    now = datetime.now(UTC)
    handoffs = getattr(snapshot, "message_handoffs", None) or {}
    waits = []
    for chat in {m.chat_id for m in (work.memberships if work is not None else ()) if m.direct}:
        if (at := _restart_nudged(snapshot, chat)) is not None:
            waits.append(Wait(
                work_waits.DECK, work_waits.RESTART, "the deck's update, which wakes its agent",
                at, at + RESTART_NUDGE_HOLD,
            ))  # fmt: skip
        handed = handoffs.get(chat)
        if handed is None or now >= handed + HANDOFF_GRACE:
            continue
        legs = snapshot.legs.get(chat, ()) or (chat,)
        sessions = [s for leg in legs if (s := snapshot.state.sessions.get(leg)) is not None]
        if not any(_answered_since(session, handed) for session in sessions):
            waits.append(Wait(
                work_waits.AGENT, work_waits.HANDOVER, "a message on its way to it",
                handed, handed + HANDOFF_GRACE,
            ))  # fmt: skip
    return waits


def _held(card: WorkCard, until: datetime) -> WorkCard:
    """``card``, whose agent's stop does not count until then."""
    wait = Wait(work_waits.AGENT, work_waits.SETTLING, "its next turn", until=until)
    return replace(card, waits=work_waits.ordered((*card.waits, wait)))


def _settled(app: Any, card: WorkCard) -> WorkCard:
    """``card``, held out of Agent stopped until its stop has lasted ``YOUR_TURN_SETTLE`` (#6257).

    [Help] Most stops end by themselves within seconds: the next turn or question comes, or
    one read of the Runtime's jobs failed. A Work last logged as stopped is never held, so
    a deploy does not hide the ones already listed. One the front page does not list (Show
    older, a search, its own page) is held only by its chats' last activity: it stopped long
    before somebody opened it.
    """
    seen: dict[str, datetime] | None = getattr(app.state, "work_turn_seen", None)
    if seen is None:
        seen = app.state.work_turn_seen = {}
    points = getattr(app.state, "work_status_points", None)
    if points is None or work_status(card).kind != YOUR_TURN:
        seen.pop(card.work_id, None)
        return card
    logged = points.get(card.work_id)
    if logged is not None and logged.kind == YOUR_TURN:
        return card
    if card.old_since:
        # An old state neither says the agent stopped nor has it asked (#6699).
        return _held(card, card.old_since + controller_view.KEPT_FOR)
    now = datetime.now(UTC)
    # The chats' last activity too: a turn no pass saw starts the minute again.
    starts = [] if card.last_activity is None else [min(_utc(card.last_activity), now)]
    if logged is not None and logged.section != GONE:
        starts.append(seen.setdefault(card.work_id, now))
    ends = max(starts, default=now - YOUR_TURN_SETTLE) + YOUR_TURN_SETTLE
    return _held(card, ends) if now < ends else _asked_first(app, card, now)


def _asked_first(app: Any, card: WorkCard, now: datetime) -> WorkCard:
    """``card``, held out of Agent stopped while its agent is asked what it waits for (#6346).

    One ask per stop: once the chat's newest prompt is the ask and the agent has answered it,
    recording nothing means it could not go on. A failed turn is not asked, as it would only
    fail again, nor is any chat on a deck that sends nothing (staging).
    """
    if card.main_chat is None or not app.state.config.inject.enabled:
        return card
    session = app.state.app_state.sessions.get(card.main_chat[0])
    if session is None or session.last_message_at is None:
        return card
    session = app.state.app_state.told(session)
    if session.turn_failed or session.turn_cut_off or session.turn_refusal:
        return card
    asked = deck_notices.STOPPED_PREFIX in (session.last_prompt or "")
    if asked == (session.last_role == "agent"):
        return card  # it answered the ask, or its last prompt has no answer
    last = _utc(session.last_message_at)
    if now >= last + STOPPED_ASK_LIMIT:
        return card
    return replace(_held(card, last + STOPPED_ASK_LIMIT), ask_stopped=None if asked else last)


STOPPED_ASK = (
    deck_notices.STOPPED_PREFIX
    + """on {works}, so the person would be told that you need help. Do what applies now:
- You can go on: go on.
- You wait for something, also something the deck cannot follow, such as another agent's reply: \
mark yourself as waiting with `POST $AGENTDECK_URL/api/sessions/<session-key>/wake-on` and \
`{{"after_minutes": <n>, "waiting_for": "<what, in a few words>"}}`. It also wakes you then. An \
event the deck knows (CI, a deploy, a merge) has its own wait: `GET $AGENTDECK_URL/api/guide/waits`.
- The person must do or answer something: ask in your question box, or list it with \
`PUT $AGENTDECK_URL/api/sessions/<session-key>/person-steps` and `{{"steps": ["<one step>"]}}`.
- The work is done: ask in your question box whether to close the issue.
- The person asked to leave it until they write: label the issue `parked`.
In a chat with several Works, add `"work_id": "<owner/repo#issue>"` to a wait or a list. \
Answer in one or two sentences. If you record nothing, the Work shows as Agent stopped."""
)


def stopped_ask_wanted(message: ScheduledMessage, session: Any) -> bool:
    """Whether an unsent ask still fits its chat: no turn began and nothing was said there
    since the stop its id names (#6346). True for every other row."""
    if not message.id.startswith("work-stopped:"):
        return True
    last = session.last_message_at
    resting = not session.thinking and not session.state_unknown
    return resting and last is not None and (
        message.id.endswith(f":{_utc(last).isoformat()}")
    )


def ask_stopped_agents(app: Any, cards: Sequence[WorkCard], *, degraded: Sequence[str]) -> None:
    """Ask each agent that stopped with nothing recorded, once per stop (#6346).

    The message's id is its chat and that chat's last message, so another pass or a restarted
    web process finds the row there. Nothing on a pass that failed a read: a wait or a list of
    steps that was not read looks like none.
    """
    if degraded:
        return
    state, outbox = app.state.app_state, app.state.scheduled_messages
    stopped: dict[tuple[str, datetime], list[str]] = {}
    for card in cards:
        if card.ask_stopped is None or card.main_chat is None:
            continue
        session = state.sessions.get(card.main_chat[0])
        if session is None or session.last_message_at is None:
            continue
        shown = state.told(session)
        if shown.thinking or shown.state_unknown:
            continue
        if _utc(session.last_message_at) == card.ask_stopped:  # nothing came since the pass read it
            chat_id = state.chat_identity_key(session.key)
            stopped.setdefault((chat_id, card.ask_stopped), []).append(card.source_label)
    now = datetime.now(UTC)
    for (chat_id, last), works in stopped.items():
        message_id = f"work-stopped:{chat_id}:{last.isoformat()}"
        if not outbox.exists(message_id):
            text = STOPPED_ASK.format(works=", ".join(sorted(works)))
            outbox.schedule(ScheduledMessage(message_id, chat_id, text, now, now))


def _answered_since(session: Any, handed: datetime) -> bool:
    """The agent has said something since ``handed``, so that message's turn is no longer owed."""
    said = getattr(session, "last_message_at", None)
    by_agent = getattr(session, "last_role", None) == "agent"
    return by_agent and said is not None and _aware(said) > handed


def own_rows(app, rows: list[FrontRow], theirs: set[str]) -> list[FrontRow]:
    """The rows this deck's own sections keep: none Other decks lists (#4450)."""
    return [row for row in rows if row.card.work_id not in theirs]


def _epoch(value: object) -> float | None:
    """``value`` as a time in seconds, else ``None``: a flag is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _stamp(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(value), UTC) if value else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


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
        if not _is_earlier(record.pull, earlier.earlier)
        and record.fix != review_history.FIX_DECLINED
    )


def _is_earlier(pull: str, earlier: frozenset[str]) -> bool:
    """Whether ``pull`` (a URL or ``owner/repo#n``) is one of an earlier round's (#4585)."""
    parts = pull.rstrip("/").split("/")
    if len(parts) >= 4 and parts[-2] == "pull" and parts[-1].isdigit():
        return f"{parts[-4]}/{parts[-3]}#{parts[-1]}".lower() in earlier
    return pull.lower() in earlier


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


def _controller_link(snapshot: _Pass, ref: WorkRef) -> tuple[str, str] | None:
    return controller_chat_link(
        snapshot.state,
        ref.repository,
        ref.number,
        chats=snapshot.chats,
        starts=snapshot.controller_starts,
    )


def _card_inputs(
    app: Any,
    snapshot: _Pass,
    ref: WorkRef,
    work: Work | None,
    *,
    jobs: list[dict],
    claims: Any,
    facts: WorkFacts,
) -> tuple[tuple, tuple]:
    """What ``_card`` reads for one Work: ``(compared by value, compared by identity)``.

    Reads only what the pass holds, never the database: every listed Work asks, twice a
    pass, so one read here was a fifth of the pass (#6358).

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
    handoffs = getattr(snapshot, "message_handoffs", None) or {}
    by_value = (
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
                _quota_retry_id(session) in snapshot.pending_message_ids,
                _quota_retry_id(session) in snapshot.cancelled_retry_ids,
                memory_wake_pending(session, snapshot.pending_message_ids),
            )
            if session is not None
            else False
            for key in owned_keys
            for session in (as_shown(sessions.get(key), presentation),)
        ),
        snapshot.titles.get(ref.work_id, ""),
        snapshot.agent_titles.get(ref.work_id, ""),
        start_chat_title(snapshot, ref.work_id),
        snapshot.backlog.issue(ref.repository, ref.number) if snapshot.backlog else None,
        work_project(ref.repository, snapshot.board),
        # A Continue moves the Controller's chat to a new leg with no topic of this Work's.
        _controller_link(snapshot, ref)
        if facts.controller is not None
        else None,
    )
    return by_value, by_identity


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
    by_value, by_identity = _card_inputs(app, snapshot, ref, work, **inputs)
    # The board by identity: ``read_board`` hands back the same object while its files
    # have not moved, and comparing a whole board per card would cost more than the card.
    by_identity = (*by_identity, snapshot.board)
    if (
        entry is not None
        and entry[0] == by_value
        and len(entry[1]) == len(by_identity)
        and all(a is b for a, b in zip(entry[1], by_identity, strict=True))
        and (entry[2] is None or now < entry[2])
    ):
        return entry[3]
    work_counter.count(work_counter.WORK_CARD)
    built = _card(app, snapshot, ref, work, **kwargs)
    cache[key] = (
        by_value,
        by_identity,
        time_deadline(now, built[0], kwargs["facts"]),
        built,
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
        jobs=work_jobs(jobs, chats),
        job_pending=chat_job_pending(jobs, chats),
    )
    if facts.controller is not None:
        # A Controller Work's own chat is not among the old router's records (#5886).
        main = _controller_link(snapshot, ref)
        built = replace(built, main_chat=main)
    if resumes := _resume_waits(snapshot, work):
        built = replace(built, waits=work_waits.ordered((*built.waits, *resumes)))
    opening = opening_chat(message_target(built, chats, _can_send(app)), chats, built.main_chat)
    if opening is not None:
        built = replace(built, chat_href=opening[1], chat_key=opening[0])
    return built, chats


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
    scan_soon = getattr(collector, "scan_soon", None)
    if missing and scan_soon is not None:
        for account_key in sorted(missing):
            scan_soon(account_key)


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
    from ..chat_owners import pulls_by_work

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


def _staging_sites(app: Any, repositories: Iterable[str]) -> dict[str, Any]:
    """Each repository's ``StagingSite`` from its manifest's ``[staging]`` (#3180), by
    lowercased ``owner/repo``; a repository that deploys into no staging copy is absent."""
    found = {}
    for repository in {name.lower() for name in repositories if name}:
        try:
            rules = _policy(app, repository)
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
    # The Controller's links too, so one it alone knows shows its size (#5948).
    views = {
        item.ref.work_id: controller_view.view_of(app, item.ref.work_id) for item in candidates
    }
    urls += [pull.url for view in views.values() if view is not None for pull in view.pulls]
    rows = _cached_pulls(app, urls, strict=strict)
    wanted = _PASS_COUNTS.get()
    if wanted is not None:
        wanted.extend(_wanted_counts(snapshot, inputs, candidates, rows))
    cutoff, signoffs = signoff_inputs(app)
    starred = starred_ids(app)
    working_boxes = boxes_while_working(app, snapshot)
    for_person = person_steps_labels(
        app, {work_id: len(ids) for work_id, (_key, ids) in working_boxes.items()}
    )
    dates = getattr(snapshot, "dates", None) or {}
    dates_held = getattr(snapshot, "dates_held", None)
    unstarted = unstarted_issues(
        snapshot.backlog, now=now, mine=getattr(app.state, "deck_claims", None), dated=dates
    )
    finished_maps = _finished_maps(app, records, signoffs, cutoff)
    chat_waits = wake_ons_by_work(
        app,
        snapshot.projection,
        waits=getattr(snapshot, "waits", None),
        chats=getattr(snapshot, "chats", READ),
    )
    mac_runs = _mac_runs(app, now)
    works = [getattr(item, "work", None) for item in candidates]
    told = app.state.injector.door.waits(set().union(*map(_direct_chats, works)))
    found = {}
    for (ref, open_pulls, registered), item in zip(inputs, candidates, strict=True):
        facts = work_facts(
            ref,
            record=records.get(ref.work_id),
            rows=rows,
            open_pulls=open_pulls,
            registered=registered,
            homes=homes,
        )
        signed = signoffs.get(ref.work_id)
        if awaiting_finish(
            facts.finished_at, signed[1] if signed else None, cutoff
        ) and not _finishes_by_itself(facts, finished_maps):
            facts = replace(facts, awaiting_finish=True)
        if ref.work_id.casefold() in starred:
            facts = replace(facts, starred=True)
        if (date := dates.get(ref.work_id)) is not None and date.ahead(dates_held or now):
            facts = replace(facts, date=date)
        if ref.work_id.casefold() in for_person:
            # On a finished Work too (#6393): an agent often asks right after the live check
            # that completed it, and the question stays until it is answered or removed.
            label, count, items = for_person[ref.work_id.casefold()]
            facts = replace(
                facts,
                for_person=label,
                for_person_count=count,
                person_items=items,
                working_box=working_boxes.get(ref.work_id.casefold()),
            )
        if ref in unstarted and getattr(item, "work", None) is None:
            # No agent works on it yet (#3558): the label that would start one.
            labels = snapshot.backlog.board.ownership_labels(ref.repository)
            facts = replace(facts, start_label=labels[0])
        work = getattr(item, "work", None)
        waits = background_waits(app, snapshot, work, now, mac_runs)
        waits.extend(core_waits(told, work))
        if (wait := chat_waits.get(ref.work_id)) is not None:
            waits.append(work_waits.of_wake_on(wait))
        if waits:
            facts = replace(facts, waits=tuple(waits))
        if (view := views.get(ref.work_id)) is not None:
            if _action_answered(app, ref.work_id, waits, view):
                view = replace(view, action_answered=True)
            facts = _with_controller(facts, view, rows)
        found[ref.work_id] = facts
    emojis = work_emojis(app, found, (), give=False)
    for work_id, emoji in emojis.items():
        found[work_id] = replace(found[work_id], emoji=emoji)
    return _staging(app, found)


def _with_controller(
    facts: WorkFacts,
    view: Any,
    rows: Mapping[str, Any] | None = None,
) -> WorkFacts:
    """A Controller Work's facts (#5826): its pull requests are the Controller's links, read
    or not, so a cached one it does not link leaves the card and one only it links joins it.
    The Controller's own state, draft, head and base win over the cache; the cache adds the
    title, size and the rest. Unknown keeps what the cache says.

    A closed issue the Controller never ran is never decided (#5883): it reads as it did
    before the Controller, its Finish included, rather than as unknown for good."""
    if view.not_run and facts.finished_at is not None:
        return facts
    if not view.known:
        return replace(facts, controller=view)
    cached = {
        f"{o.repository}#{o.number}".casefold(): (o, earlier)
        for earlier, rows in ((True, facts.earlier_outputs), (False, facts.outputs))
        for o in rows
    }
    outputs, earlier_outputs = [], []
    for pull in view.pulls:
        output, earlier = cached.get(pull.ref.casefold(), (None, False))
        if output is None and (row := (rows or {}).get(pull.url.lower())):
            # Linked by the Controller alone, but cached: its size and title (#5948).
            from ..work_facts import FOUND_BY_CONTROLLER, output_from_row

            output = output_from_row(pull.url, FOUND_BY_CONTROLLER, row)
        (earlier_outputs if earlier else outputs).append(_linked_output(pull, output))
    return replace(
        facts,
        controller=view,
        outputs=tuple(outputs),
        earlier_outputs=tuple(earlier_outputs),
    )


def _linked_output(pull: Any, output: Any) -> Any:
    """One Controller link as an output: the cached row with the Controller's facts over it,
    or, with none cached, the link alone. The cache's size is for one head: it
    goes when the Controller read another, so nothing from an older head is shown as current."""
    from ..work_facts import FOUND_BY_CONTROLLER, OutputFact

    if output is None:
        repository, _, number = pull.ref.partition("#")
        output = OutputFact(
            pull.url, repository, int(number) if number.isdigit() else 0, FOUND_BY_CONTROLLER
        )
    if not pull.state:
        return output
    state = pull.state.lower()
    head = pull.head or output.head
    base = pull.base or output.base
    moved = head != output.head
    return replace(
        output,
        state=state,
        draft=pull.draft,
        head=head,
        base=base,
        additions=None if moved else output.additions,
        deletions=None if moved else output.deletions,
        files=None if moved else output.files,
        new_lines=None if moved else output.new_lines,
        new_files=None if moved else output.new_files,
        file_list=False if moved else output.file_list,
    )


def person_steps_label(steps: int, questions: int) -> str:
    """"2 steps, 1 question": what a Work's agent left for a person (#5039)."""
    parts = []
    if steps:
        parts.append(f"{steps} step{'s' if steps != 1 else ''}")
    if questions:
        parts.append(f"{questions} question{'s' if questions != 1 else ''}")
    return ", ".join(parts)


def boxes_while_working(app: Any, snapshot: Any) -> dict[str, tuple[str, tuple[str, ...]]]:
    """The question box open in each Work's own chat while it works, by casefolded Work id:
    the chat's session key and the box's question ids (#6045), named as its card names them
    so the page's box is not drawn again when the chat stops.

    An agent may ask and carry on. Its Work then stays in Working with no Deckhand card, so
    the row's ✋ and the Work page read the box here. Once the chat stops, the Work is in
    Needs answer instead, by its card.
    """
    from ..providers import pending_interaction_for

    accounts = getattr(getattr(app.state, "assistant", None), "accounts", None)
    found: dict[str, tuple[str, tuple[str, ...]]] = {}
    for session in list(snapshot.state.sessions.values()) if accounts else ():
        # The box first: hardly any session has one, and its shown state costs more (#6922).
        box = pending_interaction_for(session, accounts)
        if box is None or box.kind != "question":
            continue
        session = as_shown(session, snapshot.presentation)
        if not session.thinking or session.activity in BACKGROUND_ACTIVITIES:
            continue
        chat = snapshot.state.chat_identity_key(session.key, snapshot.chats)
        for ref in snapshot.projection.works_for_chat(chat):
            # Its owner's box only, as ``/works/<id>/questions`` reads it.
            owner = owner_of_issue(
                snapshot.state, ref.repository, ref.number, snapshot.projection
            )
            if owner is not None and snapshot.state.chat_identity_key(owner[0]) == chat:
                found[ref.work_id.casefold()] = (
                    session.key, box_question_ids(session.key, box)
                )
    return found


def person_steps_labels(
    app: Any, asked: Mapping[str, int] = MappingProxyType({})
) -> dict[str, tuple[str, int, tuple[str, ...]]]:
    """Each Work's ``person_steps_label``, item count and stored items by casefolded id
    (#5039), in one control-DB read. ``asked`` adds the box questions of
    ``boxes_while_working`` to the count. A failed read keeps the last good one (#6346)."""
    control = getattr(app.state, "control_db", None)
    reader = getattr(control, "person_steps", None)
    try:
        found = reader() if reader is not None else {}
        for work_id in control.works_with_drafts() if reader is not None else ():
            left, asks = found.get(work_id, ((), ()))
            found = {**found, work_id: ((DRAFT_STEP, *left), asks)}
        app.state.person_steps_read = found
    except Exception:  # noqa: BLE001 -- the last good read stands, and nobody is asked
        logger.debug("person steps unreadable for the Work overview", exc_info=True)
        _degraded("person_steps")
        found = getattr(app.state, "person_steps_read", None) or {}
    steps = {work_id.casefold(): len(left) for work_id, (left, _) in found.items()}
    questions = Counter(asked)
    questions.update({work_id.casefold(): len(left) for work_id, (_, left) in found.items()})
    items = {work_id.casefold(): (*left, *asks) for work_id, (left, asks) in found.items()}
    return {
        work_id: (
            person_steps_label(count, questions[work_id]),
            count + questions[work_id],
            items.get(work_id, ()),
        )
        for work_id in {**steps, **questions}
        if (count := steps.get(work_id, 0)) or questions[work_id]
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


def _end_dates(
    app: Any,
    dates: Mapping[str, WorkDate],
    cards: Mapping[str, WorkCard],
    moved: Mapping[str, datetime | None],
    now: datetime,
) -> None:
    """Drop each date that is over (``work_date.ended``, #5766). The cards already show it so;
    only the date this pass read goes, so one set meanwhile stands. ``moved`` is when each
    Work's chats last did: an issue's own change is no reason to drop a date.

    That does not say when the turn began, so ``work_date_rests`` keeps when a Work past its
    day was first seen with no turn running: what moves after that is a turn begun after the
    day. After a restart of the web process the next pass notes it anew."""
    before = getattr(app.state, "work_date_rests", {})
    rests = app.state.work_date_rests = {}
    for work_id, date in dates.items():
        if (card := cards.get(work_id)) is None:
            continue
        last, row = moved.get(work_id), (work_id, date.written_at)
        rested = None if date.ahead(now) else before.get(row)
        if rested is not None:
            rests[row] = rested
        elif not date.ahead(now) and not (card.working_count or card.unclear):
            rests[row] = max(now, last) if last is not None else now
        why = work_date.ended(
            date,
            now=now,
            asked=asked_now(card),
            finished=card.work_state == "done" and not card.awaiting_finish,
            chat_moved=last,
            turned=rested is not None
            and (card.working_count > 0 or (last is not None and last > rested)),
        )
        if not why:
            continue
        logger.info("the date of %s ended: %s", work_id, why)
        try:
            app.state.control_db.clear_work_date(work_id, date.written_at)
        except sqlite3.Error:
            logger.warning("the date of %s stays: not removed", work_id, exc_info=True)


def _mark_stops(
    app: Any,
    rows: Sequence[FrontRow],
    now: datetime,
    changed_since: datetime | None = None,
    dates: Mapping[str, WorkDate] | None = None,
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
    watches, the gap is one debounce and the date is as before. A Work whose date passed in
    the gap (#5766) stopped no earlier than that: it was waiting until then.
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
    seed = {row.card.work_id: row.card.last_activity for row in rows}
    for work_id, date in (dates or {}).items():
        if work_id in seed and date.until is not None and date.until <= now:
            seed[work_id] = max(filter(None, (seed[work_id], date.until)))
    previous = control.work_stops()
    bootstrap = control.work_stops_started() is None
    changed = track_stops(
        previous,
        present,
        now=now,
        seed=seed,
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


def _read_epics(app: Any, rows: Sequence[FrontRow]) -> list[FrontRow]:
    """Folded rows, an epic's no longer new once the epic itself was opened after the stop of
    the sub-issue that leads it: that is what a tap on the row opens (#6230). The sub-issue's
    own row in ``children``, which the top bar lists, stays new until it is opened."""
    control = getattr(app.state, "control_db", None)
    if control is None or not any(row.unseen and row.lead is not None for row in rows):
        return list(rows)
    opened = control.works_opened()

    def read(row: FrontRow) -> bool:
        at = opened.get(row.card.work_id)
        return (
            row.lead is not None
            and row.stopped_at is not None
            and at is not None
            and utc(at) >= utc(row.stopped_at)
        )

    return [replace(row, unseen=False) if row.unseen and read(row) else row for row in rows]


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


def _status_points(app: Any) -> dict[str, StatusPoint] | None:
    """The newest status logged for each Work, read from the log once a process; None
    without a log."""
    last = getattr(app.state, "work_status_points", None)
    control = getattr(app.state, "control_db", None)
    if last is None and control is not None:
        last = app.state.work_status_points = control.latest_work_status_points()
    return last


def _log_status(
    app: Any,
    rows: Sequence[FrontRow],
    now: datetime,
    *,
    degraded: Sequence[str],
) -> list[StatusPoint]:
    """Append every Work whose front-page status this pass changed to the status log (#2751).

    The pass compares with the newest status this process logged for each Work, read from the
    log itself the first time, so a restart does not log every Work again. A Work the pass no
    longer builds is logged once as gone.
    """
    control = getattr(app.state, "control_db", None)
    last = _status_points(app)
    if control is None or last is None:
        return []
    found = changes(
        last,
        rows,
        now=now,
        degraded=degraded,
        pid=os.getpid(),
        revision=getattr(app.state, "revision", None),
    )
    if found:
        control.append_work_status_log(found)
        for item in found:
            last[item.work_id] = item
    return found


@dataclass(frozen=True)
class WorkOverview:
    cards: tuple[WorkCard, ...] = ()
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
    # The parts whose question the owner gets through their epic's chat only (#5110, #7058).
    # Compared: the top bar is drawn again when only this moved.
    epic_asked: frozenset[str] = frozenset()
    # The reads this pass failed, so the refresher asks no Work for a next step from it
    # (#3031). Not part of equality.
    degraded: tuple[str, ...] = field(default=(), compare=False)
    # When each Work began what it does now, from the status log (#5763): where a working
    # row stands on the chats front page. It moves only with the status, so it is not compared.
    since: Mapping[str, datetime] = field(default_factory=dict, compare=False, repr=False)
    # When the next Work's date arrives (#5766): the refresher wakes then, with nobody
    # watching too, so the Work asks on a quiet night as well. Not part of equality.
    next_date: datetime | None = field(default=None, compare=False)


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


def chat_work_id(app: Any, chat_id: str, *, wanted: str = "") -> str | None:
    """The one Work that owns ``chat_id``, or None (#2346).

    A chat page loaded on its own puts this Work beside it, the way opening the chat from
    that Work does, and links up to it (#2512). A chat several Works share names the one it
    was opened from (``wanted``, from its address), and only one it is still part of
    (#2567). Without that it names none, the rule the cards use for a shared chat's problems.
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
    return None


def chat_work_actions(
    app: Any, work_id: str | None, chat_paths: Sequence[str] = ()
) -> tuple[WorkCard | None, tuple[ActionButton, ...]]:
    """The chat's Work and the buttons its Work page offers now, for the chat page (#2972).

    Read from the refresher's snapshot, so it builds nothing. Inspect
    is left out (the chat's header already links to the Work), and so is a link that only
    opens this same chat, named by ``chat_paths``: its own message box is already here.
    """
    service = getattr(app.state, "work_overview", None)
    overview = getattr(service, "overview", None)
    if work_id is None or overview is None:
        return None, ()
    card = next((c for c in overview.cards if c.work_id == work_id), None)
    if card is None:
        return None, ()
    status = work_status(card)
    attention = operator_attention(card, status)
    chat = (card.chat_key, card.chat_href) if card.chat_href else None
    found = [
        button
        for button in buttons(card, attention, status.where_href, page=True, chat=chat)
        if not (button.href and button.href.split("?", 1)[0] in chat_paths)
    ]
    return card, tuple(found)


def render_chat_work_actions(templates: Any, app: Any, work_id: str | None, key: str) -> str:
    """``chat_work_actions`` as HTML, for the page's load and its live updates (#6126)."""
    paths = (app.state.app_state.chat_path_for_session(key), f"/sessions/{key}")
    card, found = chat_work_actions(app, work_id, paths)
    if not found:
        return ""
    control = templates.get_template("partials/work_actions.html").module.control
    return "".join(str(control(card, button)) for button in found)


async def note_work_opened(app: Any, work_id: str, at: datetime | None = None) -> bool:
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

    The save runs in a thread: it can wait seconds for the database, and only this page
    should wait with it (#6753).
    """
    control = getattr(app.state, "control_db", None)
    service = getattr(app.state, "work_overview", None)
    had_reply = _shown_as_replied(app, getattr(service, "overview", None), work_id)
    if control is None or not await asyncio.to_thread(
        control.note_work_opened, [work_id], at or datetime.now(UTC)
    ):
        return False
    # Read after the save: a rebuild may have landed while it waited.
    overview = getattr(service, "overview", None)
    if service is None or not hasattr(service, "refresh_soon"):
        return True
    if overview is not None and not _shown_as_new(overview, work_id):
        if had_reply:
            publish_works(app)
        return True
    service.refresh_soon()
    return True


# How soon after an agent's message its Work stops when that message is what asks: one pass.
ASKED_WITHIN = timedelta(minutes=2)


async def note_work_read(
    app: Any, work_id: str, session_key: str, shown: datetime, at: datetime
) -> bool:
    """A person left this Work's chat (#5763): ``shown`` is the time of the newest agent message
    they had on screen in ``session_key``, and ``at`` when they last had it there.

    The Work is read up to ``at``, or to just before the earliest thing they did not see: a
    reply that came later or to another of its chats, or a stop since it was last read. The
    chat shows only one kind of stop, the question its agent just asked; a stop the deck made
    itself (ready for merge, a review's findings) stays new.
    """
    overview = getattr(getattr(app.state, "work_overview", None), "overview", None)
    projection = getattr(overview, "projection", None)
    if projection is None:
        return False
    rows = [row for row in overview.front.rows if row.card.work_id == work_id]
    state = app.state.app_state

    def chats_of(ids: Collection[str]) -> list[WorkChat]:
        # Read now: the last overview may be older than a chat's newest reply.
        return own_chats([
            chat
            for work in projection.works
            if work.ref.work_id in ids
            for chat in work_chats(state, work, projection)
        ])

    def on_screen(chats: Sequence[WorkChat]) -> bool:
        return any(session_key in (chat.session_key, *chat.legs) for chat in chats)

    # An epic's row also speaks for the step it names.
    chats = chats_of({work_id} | {row.actor.work_id for row in rows})
    if not on_screen(chats_of({work_id})):
        # The person went on from the epic to a sub-issue's chat: that Work is the one read,
        # whichever sub-issue the row has moved on to since.
        work_id, chats = next(
            (
                (child.card.work_id, own)
                for row in rows
                for child in row.children
                if on_screen(own := chats_of({child.card.work_id}))
            ),
            (work_id, []),
        )
        if not chats:
            return False  # the chat on screen was another Work's
    opened = getattr(getattr(app.state, "control_db", None), "works_opened", None)
    read = opened().get(work_id) if opened else None
    for chat in chats:
        said = chat.said_at
        if said is None or (read is not None and said <= read):
            continue
        if said > shown or session_key not in (chat.session_key, *chat.legs):
            at = min(at, said - timedelta(microseconds=1))
    stops = getattr(app.state.control_db, "work_stops", None)
    stop = stops().get(work_id) if stops else None
    if is_unseen(stop, read):
        asked = stop.category == NEEDS_ANSWER and (read is None or shown > read)
        if not asked or utc(stop.stopped_at) - shown > ASKED_WITHIN:
            at = min(at, utc(stop.stopped_at) - timedelta(microseconds=1))
    return await note_work_opened(app, work_id, at)


async def note_works_read(app: Any, marks: Mapping[str, datetime]) -> bool:
    """"Mark all read" on the chats front page (#5763): each Work is read up to the newest
    thing its row showed, so what came after the page drew it stays unread.

    The overview is rebuilt first, as Finish does: the redraw reads it, and one from before a
    reply that came ahead of the press would show that Work as read.

    One write and one redraw for them all. False when the rebuild or the write failed: then
    no Work is marked.
    """
    control = getattr(app.state, "control_db", None)
    if control is None:
        return False
    now = datetime.now(UTC)
    service = getattr(app.state, "work_overview", None)
    before = getattr(service, "overview", None)
    try:
        if service is not None:
            await service.refresh()
    except Exception:  # noqa: BLE001 -- nothing was written; the page says so
        logger.exception("work overview refresh before Mark all read failed")
        return False
    overview = getattr(service, "overview", None)
    if overview is not None and overview is before:
        return False  # not rebuilt: the sessions are not all scanned yet
    capped = {work_id: min(at, now) for work_id, at in marks.items()}
    if not await asyncio.to_thread(control.note_works_opened, capped):
        return False
    publish_works(app)
    if overview is not None and any(_shown_as_new(overview, work_id) for work_id in marks):
        service.refresh_soon()
    return True


def publish_works(app: Any) -> None:
    """Ask the open front pages to redraw from the overview they have, rebuilding nothing."""
    bus = getattr(getattr(app.state, "app_state", None), "bus", None)
    if bus is not None:
        bus.publish(WORKS_TOPIC)


def _shown_as_replied(app: Any, overview: WorkOverview | None, work_id: str) -> bool:
    """The chats front page shows this Work unread for its agent's reply alone (#5763)."""
    if overview is None:
        return False
    reader = getattr(getattr(app.state, "control_db", None), "works_opened", None)
    opened = reader() if reader else {}
    # An epic's row is also read by opening the sub-issue it shows (#5793).
    return any(
        replied(row, opened)
        for row in overview.front.rows
        if work_id in (row.card.work_id, row.actor.work_id)
    )


def _shown_as_new(overview: WorkOverview, work_id: str) -> bool:
    """An epic's row also shows the stop of the sub-issue that leads it (#5793)."""
    front = overview.front
    return any(
        row.unseen and work_id in (row.card.work_id, row.actor.work_id)
        for row in (*front.needs_you, *front.needs_you_works)
    )


# How many Works the top bar's list shows before "+N more" (#3239).
NEEDS_YOU_MENU_LIMIT = 8
_EPOCH = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True)
class NeedsYouMenu:
    """The top bar's list (#3239): Needs you Works stopped since their page was last opened.

    The same rows as the front page's unseen marks, so the icon and the front page agree;
    a Work whose issue closed and only waits for a Finish is left out, here and on the phone
    (#3368): nothing is urgent about it, and the front page still lists it.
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


def _epic_asked(app: Any, overview: WorkOverview, states: Collection[str]) -> frozenset[str]:
    """``epic_asks`` for this overview; a failure hides nothing."""
    try:
        # Not the epic's to ask: a permission, a question with no name yet, a Merge press.
        other = {
            row.card.work_id
            for row in overview.front.needs_you_works
            if row.attention is None
            or MERGE in row.attention.actions
            or not all(i.asks and _question_name(i) for i in waiting_attention(row.card))
        }
        identity = app.state.app_state.chat_identity_key
        stops = [each for each in needs_you_stops(overview, identity) if each.work_id not in other]
        return epic_asks(app, stops, _can_send(app), states)
    except Exception:  # noqa: BLE001 -- shown on its own rather than lost
        logger.warning("the parts an epic asks for could not be read", exc_info=True)
        return frozenset()


def _new_needs_you(overview: WorkOverview, skip: set[str]) -> list[FrontRow]:
    skip = skip | getattr(overview, "epic_asked", frozenset())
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
# A stopped agent's Work whose chats were quiet this long is listed without telling anyone
# (#6106): old Works at a deploy, or the same ones again after the Controller restarts. Well
# past ``STOPPED_ASK_LIMIT``, or an agent that never answered would be told to nobody.
YOUR_TURN_OLD = timedelta(minutes=30)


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
    now: datetime | None = None,
) -> tuple[list[NeedsYouPush], set[tuple[str, str]]]:
    """The notifications owed for the top bar's list, and the stops to remember as told (#3348).

    A stop is a Work and when it entered its category: a Work new in the list since ``sent``
    is pushed once, and pushed again only when it stops anew. ``sent`` None is the first pass
    ever, which records the list unsent rather than buzz about every Work already in it. A
    Work whose chat holds a mute lease is remembered without a push. A degraded overview may
    have dropped Works for a pass, so it forgets none: one coming back is not news. A stop in
    ``held`` is still in its hold (#4998): neither pushed nor remembered, so a later pass that
    still lists it pushes it then. A stopped agent's Work, or one with steps for the person,
    is remembered without a push once it is old (``_turn_old``).
    """
    now = now or datetime.now(UTC)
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
        if stop not in sent
        and not (row.card.chat_key and muted(row.card.chat_key))
        and not _turn_old(row, now)
    ]
    maps = wayfinder_maps(overview.front)
    pushes = [_needs_you_push(row, maps) for row in fresh[:NEEDS_YOU_PUSH_LIMIT]]
    if more := len(fresh) - len(pushes):
        title = "1 more Work needs you" if more == 1 else f"{more} more Works need you"
        rest = tuple(row.card.work_id for row in fresh[NEEDS_YOU_PUSH_LIMIT:])
        pushes.append(NeedsYouPush(title, "", "/", NEEDS_YOU_SUMMARY_TAG, rest))
    return pushes, kept


NEEDS_YOU_SUMMARY_TAG = "needs-you"


def _turn_age(row: FrontRow, now: datetime) -> timedelta | None:
    """How long the chats of a row its agent left to the person, stopped or with steps, have
    been quiet (#6106); None for every other row."""
    if row.status.kind not in {YOUR_TURN, PERSON_STEPS} or row.card.last_activity is None:
        return None
    return now - _utc(row.card.last_activity)


def _turn_old(row: FrontRow, now: datetime) -> bool:
    """Whether such a row has needed the person for over ``YOUR_TURN_OLD``.

    Listed steps count from when the row began to need them: a date or ``parked`` hides them
    while the chat is quiet for days (#6346). After a deploy or a Controller restart that is
    the chat's last activity (``track_stops``), so old ones stay quiet.
    """
    age = _turn_age(row, now)
    if age is not None and row.status.kind == PERSON_STEPS and row.stopped_at is not None:
        age = now - _utc(row.stopped_at)
    return age is not None and age > YOUR_TURN_OLD


def quiet_turns(overview: WorkOverview, now: datetime) -> frozenset[str]:
    """The stopped or listed Works no waiting chat is woken for: the agent may only be between two
    turns (``NEEDS_YOU_PUSH_HOLD``), or it stopped long ago."""
    return frozenset(
        row.card.work_id
        for row in overview.front.needs_you_works
        if (age := _turn_age(row, now)) is not None
        and (age < NEEDS_YOU_PUSH_HOLD or _turn_old(row, now))
    )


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
    said = row.attention.label if row.attention else "Needs you"
    if row.status.kind == PERSON_STEPS and row.attention:
        said = f"{said}: {row.attention.reason}"  # what to do (#6346)
    return NeedsYouPush(
        card.title,
        f"{said} · {row.source}",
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
    """Whether a talk is on in the chat ``keys`` name (#3875). A talk ends by itself soon after
    its page is gone, so no open page is asked for: the new chat page was not seen as one, and
    the deck's messages were then answered, and read aloud, in English (#6947)."""
    keys = tuple(key for key in keys if key)
    chat = {state.chat_identity_key(key) for key in keys}
    on = (*voice_lines.voice_on, *state.talks)
    return any(key in keys or state.chat_identity_key(key) in chat for key in on)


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
            else asked or row.attention.reason or row.reason,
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
    answer is the same question.
    """
    asked: list[tuple[str, str, str, str]] = []
    for item in waiting:
        if item.asks and (name := _question_name(item)):
            asks = "chat" if item.answered_by_message else "box"
            asked.append((asks, item.question, name, identity(item.session_key)))
    return asked


async def standin_answers(app: Any, overview: WorkOverview) -> dict[str, datetime]:
    """The Works whose every question the stand-in may still answer, or just did (#6417), and
    when each is told to the deck chat anyway. Empty when that cannot be read: a question told
    for nothing is better than one lost."""
    from .standin import answering  # it imports the routes, which import this module

    asking: dict[str, dict[str, str]] = {}  # each Work's asking chats and their questions
    try:
        chat_of = app.state.app_state.chat_identity_key
        for row in overview.front.needs_you_works:
            if row.attention is None or row.attention.category != NEEDS_ANSWER:
                continue
            items = waiting_attention(row.card)
            if items and all(item.asks and not item.answered_by_message for item in items):
                asking[row.card.work_id] = {chat_of(i.session_key): i.question for i in items}
        if not asking:
            return {}
        asked = {chat: text for chats in asking.values() for chat, text in chats.items()}
        held = await answering(app, asked, datetime.now(UTC).timestamp())
    except Exception:  # noqa: BLE001 -- see above
        logger.warning("Could not read what the stand-in is answering", exc_info=True)
        return {}
    return {
        work: datetime.fromtimestamp(min(held[chat] for chat in chats), UTC)
        for work, chats in asking.items()
        if chats.keys() <= held.keys()
    }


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
    "active": "Active",
    "waiting": "Waiting",
    "idle": "Starred, quiet",
    "finished": "Finished",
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
    skip: Collection[str] = (),
) -> tuple[list[dict[str, Any]], int]:
    """The front page's Needs you section as short rows to answer "do you need me?" from
    (#3773): one call for the deck chat, in the page's order.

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

    ``skip`` leaves out Works by id (#6417: the stand-in is answering), and unfolds a row that
    shows one, so its other waiting Works stay listed.
    """
    wanted = (repo or "").strip().lower()
    rows: list[dict[str, Any]] = []
    older = 0
    for row_item in overview.front.needs_you:
        unfold = since is not None or row_item.actor.work_id in skip
        for item, actor in _needs_you_members(row_item, unfold=unfold):
            if actor.work_id in skip:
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
    waiting = list(asking(row))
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


def _last_known(row: FrontRow) -> dict[str, str]:
    """When a row's state was read, while the Work Controller does not answer (#6699)."""
    since = getattr(row, "old_since", None)
    return {"last_known_at": since.isoformat()} if since else {}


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
        ("active", front.active),
        ("waiting", front.waiting),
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
                    "headline": item.headline,
                    "reason": op.reason if op is not None else item.reason,
                    "line": item.line,
                    "actions": list(op.actions) if op is not None else [],
                    **_last_known(item),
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
                        **_last_known(child),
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


async def _work_candidates(app: Any, snapshot: _Pass, queue: Sequence[dict]) -> Sequence[Any]:
    """Every Work the dashboard builds this pass, the front page's and ``pull_work``'s alike."""
    return work_candidates(
        snapshot.state,
        snapshot.projection,
        owned_insights=snapshot.owned,
        legs_by_chat=snapshot.legs,
        chats=snapshot.chats,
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
        # list however long it sits quiet (#4121).
        awaiting_work_ids=(
            await asyncio.to_thread(awaiting_work_ids, app)
            | await asyncio.to_thread(starred_works, app)
            # A dated Work stays built too, its passed date included, so it asks on its day
            # however long ago its chats moved (#5766).
            | frozenset(getattr(snapshot, "dates", None) or ())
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
                dated=getattr(snapshot, "dates", None) or (),
            )
        ),
    )


def _finished_without_chat(
    app: Any, candidates: Sequence[WorkCandidate], now: datetime
) -> tuple[WorkCandidate, ...]:
    """The Works completed within ``FINISHED_SHOWN`` that no candidate names (#6268): an old
    Work closed today has no loaded chat, and the front page lists every finished one."""
    completed = getattr(getattr(app.state, "control_db", None), "works_completed_since", None)
    if completed is None:
        return ()
    held = {item.ref for item in candidates}
    refs = (parse_work_id(work_id) for work_id in completed(now - FINISHED_SHOWN))
    return tuple(
        WorkCandidate(ref, None, None, False) for ref in refs if ref is not None and ref not in held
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


# The oldest pass a Work page is drawn from at once (#5785). Nobody watching the front page
# leaves the last pass standing; past this the page waits for a new one instead.
HELD_PASS_S = 600.0
#: How soon an open front page or Work page asks a silent Work Controller again (#6699).
SILENT_RETRY = timedelta(seconds=15)


@dataclass(frozen=True)
class HeldPass:
    """The last whole front-page pass, kept so a Work opens without waiting for another (#5785).

    A first paint reads it, and the page's stream then builds the Work afresh and sends every
    section this one drew differently. A redraw that only a newer pass caused reads it too
    (``pass_since``, #6910). With two programs it is kept in the background program.
    """

    snapshot: _Pass
    facts: Mapping[str, WorkFacts]
    cards: Mapping[str, tuple[WorkCard, tuple[WorkChat, ...]]]
    began: datetime  # before its first read, so a press after it is surely not in it
    began_s: float  # the same on the monotonic clock, which its age is told by
    # The Works it read all of, as a build of their own would; the rest is for a first paint.
    whole: frozenset[str] = frozenset()

    def holds(self, work_id: str) -> bool:
        return work_id in self.cards and time.monotonic() - self.began_s < HELD_PASS_S

    def part(self, work_id: str) -> WorkPart | None:
        facts = self.facts.get(work_id)
        if not self.holds(work_id) or facts is None or not facts.record:
            return None
        card, chats = self.cards[work_id]
        title = self.snapshot.titles.get(work_id, "")
        return WorkPart(card, chats, facts, title, self.began, self.began_s)


@dataclass(frozen=True)
class WorkPart:
    """What a Work page needs of a pass over all Works, and nothing of the other Works: with
    two programs it comes from the background program (#6910)."""

    card: WorkCard
    chats: tuple[WorkChat, ...]
    facts: WorkFacts
    custom_title: str
    began: datetime  # nothing in it was read before
    began_s: float  # the same on the monotonic clock, which every program here shares
    workspace: WorkWorkspace | None = None
    #: Whether anything on the deck names the Work apart from its issue's own record.
    named: bool = True


async def _load_work_overview(
    app: Any, *, now: datetime, degraded: list[str], changed_since: datetime | None = None
) -> WorkOverview:
    began, began_s = datetime.now(UTC), time.monotonic()
    snapshot = await gather_pass_off_loop(app)
    _note_interactions_unknown(app)
    queue = await runtime_queue(app)
    candidates = await _work_candidates(app, snapshot, queue)
    chatless = await asyncio.to_thread(_finished_without_chat, app, candidates, now)
    candidates = [*candidates, *chatless]
    # The Controller's decisions first: ``gather_facts`` puts each on its Work (#5826).
    await controller_view.read_views(app, [item.ref.work_id for item in candidates])
    facts = await asyncio.to_thread(
        functools.partial(gather_facts, app, snapshot, candidates, strict=True)
    )
    # The Controller's log says these are over: none asks for Finish or has its chats loaded.
    for item in chatless:
        facts[item.ref.work_id] = replace(facts[item.ref.work_id], awaiting_finish=False)
    await asyncio.to_thread(_note_awaiting, app, facts)
    dates = getattr(snapshot, "dates", None) or {}
    _publish_live_works(app, snapshot, facts, candidates, now=now)
    finished_at = {
        work_id: item.finished_at for work_id, item in facts.items() if item.finished_at is not None
    }
    awaiting = frozenset(
        work_id
        for work_id, item in facts.items()
        if item.awaiting_finish or item.starred or item.person_items or work_id in dates
    )
    selection = front_page_works(candidates, now=now, finished_at=finished_at, awaiting=awaiting)
    await asyncio.to_thread(_status_points, app)  # ``_settled`` reads it for each card
    # Each queue row by its Work, from one walk of the queue (#2841): the whole queue scanned
    # again for every card was much of a pass's time on a deck with a long job history.
    queue_rows = WorkRows(queue)
    shown = tuple(selection.shown)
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

    held: dict[str, tuple[WorkCard, tuple[WorkChat, ...]]] = {}

    def light(item: Any) -> tuple[WorkCard, FrontRow]:
        card, chats = _cached_card(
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
        card = _settled(app, card)
        held[item.ref.work_id] = (card, chats)
        return card, front_row(card, current=item.live)

    built: dict[str, tuple[WorkCard, FrontRow]] = {}
    for item in shown:
        built[item.ref.work_id] = light(item)
        # Let a waiting page request in between cards: a pass is pure work on the event loop,
        # and one long run of it held every request behind it for up to a second (#2841).
        await asyncio.sleep(0)
    light_cards = {work_id: card for work_id, (card, _) in built.items()}
    moved = {item.ref.work_id: item.last_activity for item in shown if item.work is not None}
    dates_held = getattr(snapshot, "dates_held", None) is not None
    if not dates_held:
        await asyncio.to_thread(_end_dates, app, dates, light_cards, moved, now)

    def folded(rows: Sequence[FrontRow]) -> list[FrontRow]:
        return work_tree.fold(rows, parents=parents, counts=counts, tree_only=tree_ids)

    classified = front_sections(
        folded([row for _, row in built.values()]),
        now=now,
        max_active=MAX_DASHBOARD_WORKS,
    )
    # 2. The section policy decides what is listed: every Needs you row, Active up
    #    to its limit and every Recently finished one (#6268). 3. Only those rows are hydrated
    #    with their claims and their retained evidence (#2148).
    listed = list(
        dict.fromkeys(
            item.card.work_id
            for row in (
                *classified.needs_you,
                *classified.active,
                *classified.idle,
                *classified.finished,
            )
            # A parent row draws its children's state, so they are hydrated with it (#3622).
            for item in (row, *row.children)
        )
    )
    jobs = WorkRows(await runtime_jobs(app, listed, queue=queue, listed=True))
    stores = await asyncio.to_thread(_read_claims, db_path, listed)
    by_id = {item.ref.work_id: item for item in shown}
    for work_id in listed:
        item = by_id[work_id]
        card, chats = _cached_card(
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
        card = _settled(app, card)
        built[work_id] = (card, front_row(card, current=item.live))
        held[work_id] = (card, chats)
        await asyncio.sleep(0)
    cards = [built[item.ref.work_id][0] for item in shown if item.ref.work_id not in tree_ids]
    # A Work this pass no longer builds keeps no card in the cache (#2865).
    card_cache = getattr(app.state, "work_card_cache", None)
    if card_cache:
        for key in [key for key in card_cache if key[0] not in built]:
            del card_cache[key]
    rows = await asyncio.to_thread(
        _mark_stops,
        app,
        [built[item.ref.work_id][1] for item in shown if item.ref.work_id not in tree_ids],
        now,
        changed_since,
        dates,
    )
    tree_rows = [built[work_id][1] for work_id in tree_ids]
    # Another deck's Works (#3834), this deck's own former ones among them: one whose issue
    # went to another deck while its chat ran here leaves this deck's own sections for that
    # list, as its Work page shows it read only (#4450). Kept in Needs you, it could be
    # neither answered nor put off there, and its stopped chat read as a bug.
    elsewhere = tuple(
        other_deck_works(snapshot.backlog, now=now, mine=getattr(app.state, "deck_claims", None))
    )
    theirs = {item.work_id for item in elsewhere}
    rows = own_rows(app, rows, theirs)
    tree_rows = own_rows(app, tree_rows, theirs)
    board = snapshot.board
    if board is not None and not getattr(board, "complete", True):
        _degraded("board_incomplete")
    _note_interactions_unknown(app)  # again: the runtime may have gone during the pass
    await asyncio.to_thread(_log_status, app, rows, now, degraded=tuple(degraded))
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
    front_rows = await asyncio.to_thread(_read_epics, app, folded([*rows, *tree_rows]))
    overview = WorkOverview(
        tuple(cards),
        other,
        other_hidden,
        other_decks=other_decks,
        front=front_sections(front_rows, now=now, max_active=MAX_DASHBOARD_WORKS),
        unresolved=(
            *unresolved_issues(candidates, records, snapshot.backlog),
        ),
        # Another deck's pull requests are sized and kept current like your own (#3855), but
        # never merge-watched: this deck merges none of them.
        unsized=tuple(
            dict.fromkeys((*unsized_pulls(listed_cards), *other_deck_pulls(other_decks)))
        ),
        work_chat_ids=owned_chat_ids(snapshot.projection),
        projection=snapshot.projection,
        degraded=tuple(degraded),
        open_parents=open_parents(parents, facts),
        closed_parents=open_parents(parents, facts, state="closed"),
        since={
            work_id: point.at
            for work_id, point in (getattr(app.state, "work_status_points", None) or {}).items()
            if work_id in built
        },
        # Dates that could not be read are read again soon, as one may have passed meanwhile.
        next_date=now + _DATES_AGAIN if dates_held else work_date.soonest(dates, now),
    )
    # A pass that could not read something opens no page (#5785): its Works are half read.
    app.state.work_held_pass = (
        None
        if degraded
        else HeldPass(
            snapshot,
            facts,
            held,
            began,
            began_s,
            # Of one the Controller says is over the pass changes a fact (above).
            frozenset(listed) - {item.ref.work_id for item in chatless},
        )
    )
    return replace(overview, epic_asked=_epic_asked(app, overview, {"delivered"}))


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
        self._backfilled_at: float | None = None
        # ``("issue" | "pull", (repository, number))`` -> when it was last tried.
        self._backfill_tried: dict[tuple[str, tuple[str, int]], float] = {}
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
        # The next put-off's end (``next_date``), kept with nobody watching.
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
        # When the deck chat is told of the first question still left to the stand-in (#6417).
        self._standin_until: datetime | None = None
        # A pass sent nothing because the version this one replaces still ran (#6659).
        self._sends_owed = False

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="work-overview")

    async def stop(self) -> None:
        tasks = [task for task in (self._task, self._soon) if task is not None]
        self._task = self._soon = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _may_send(self) -> bool:
        """Whether the version this one replaces is gone (#6659): until then it still sends."""
        old = getattr(self._app.state, "old_version", None)
        if old is None or old.may_act:
            return True
        self._sends_owed = True
        return False

    def old_version_gone(self) -> None:
        """Send what a pass left to the old version, watched or not: a push hold that ends
        now makes the loop build afresh, so what the old one told is not told again."""
        if self._sends_owed:
            self._sends_owed = False
            self._push_hold_at = datetime.now(UTC)
            self._rearm.set()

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

    async def _wake_needs_you(self, overview: WorkOverview) -> None:
        """Wake each chat waiting on Works that need the owner (#3446), but for those whose
        question the stand-in may still answer: a pass runs when that time ends (#6417)."""
        wake_on = getattr(self._app.state, "wake_on", None)
        held: dict[str, datetime] = {}
        # An epic's chat hears of its parts' questions with nobody watching too (#7058).
        if wake_on is not None and (self._watched() or overview.open_parents):
            held = await standin_answers(self._app, overview)
            if self.overview is not overview:
                return  # a newer pass finished during the read, and tells its own list
        self._standin_until = min(held.values(), default=None)
        if held:
            self._rearm.set()  # the loop may be asleep with no deadline: plan this one
        state = self._app.state.app_state
        identity = getattr(state, "chat_identity_key", None) or (lambda key: key)
        stops = needs_you_stops(overview, identity)
        try:
            quiet = quiet_turns(overview, datetime.now(UTC)) | held.keys()
        except Exception:  # noqa: BLE001 -- a wake is never worth a failed pass
            logger.exception("the questions that wait could not be read; the next pass tries again")
            return
        try:
            tell_asked(self._app, [stop for stop in stops if stop.work_id not in quiet])
        except Exception:  # noqa: BLE001 -- the next pass tries again
            logger.exception("an epic's chat was not told of a part's question")
        try:
            if wake_on is not None:
                # A wake on its way counts here: the deck chat would ask the same at once.
                told = _epic_asked(self._app, overview, {"scheduled", "dispatching", "delivered"})
                wake_on.needs_you(
                    stops,
                    quiet=quiet | told,
                    complete=not overview.degraded,
                    where=needs_you_where(overview),
                )
        except Exception:  # noqa: BLE001 -- a wake is never worth a failed pass
            logger.exception("Needs you wake-on failed")

    def _push_sent(self, task: asyncio.Task) -> None:
        self._push_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning("Needs you push failed: %s", task.exception())

    async def front_page(self, *, wait: float) -> WorkOverview | None:
        """A missing list can arrive on the page's stream, just like a stale one (#5629)."""
        if self.overview is not None:
            return await self.current(wait=wait)
        self.refresh_soon(first_only=True)
        if self._soon is not None:
            # A timeout or a disconnected visitor must leave the shared build running.
            await asyncio.wait({self._soon}, timeout=wait)
        return self.overview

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
            self.refresh_soon(first_only=self.overview is None)

    async def _build(self, *, now: datetime, changed_since: datetime | None) -> WorkOverview:
        return await load_work_overview(self._app, now=now, changed_since=changed_since)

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
        may_send = self._may_send()  # asked first: a build that began before the exit is old news
        async with self._lock:
            if first_only and self.overview is not None:
                return False  # before the markers below: a change that came meanwhile stays owed
            self._stale = False
            changed_since, self._stale_since = self._stale_since, None
            work_counter.count(work_counter.WORK_OVERVIEW)
            now = datetime.now(UTC)
            try:
                overview = await self._build(now=now, changed_since=changed_since)
            except BaseException:
                # Nothing was built: keep the change owed, and when it first arrived, so
                # a retry or the next connect still catches it up (#2865).
                self._stale = True
                if changed_since is not None and (
                    self._stale_since is None or changed_since < self._stale_since
                ):
                    self._stale_since = changed_since
                raise
            ends = min(
                filter(None, (
                    overview.next_date,
                    # A wait's end (#6701), but a reminder or an event reports its own.
                    *(
                        wait.until for card in overview.cards for wait in card.waits
                        if wait.kind not in {work_waits.REMINDER, work_waits.EVENT}
                    ),
                )),
                default=None,
            )
            # A row going idle (#4633) redraws the page but moves no card, so only here.
            self._deadline = min(
                filter(None, (
                    time_deadline(now, overview.cards, overview.other),
                    idle_deadline(overview.front.rows, now),
                    ends,
                    # An open page asks the silent Controller again soon (#6699).
                    now + SILENT_RETRY if any(c.control_silent for c in overview.cards) else None,
                )),
                default=None,
            )
            # A put-off's end falls due with nobody watching (#5341), as does a stop the deck
            # did not start again (#6257): each is a Needs you row the counts read. The 2 minute
            # end is also pushed to the phone; the 60 minute end is only listed, as
            # ``YOUR_TURN_OLD`` has passed by then.
            self._work_deadline = ends if ends is not None and ends > now else None
            changed = overview != self.overview
            # Kept every pass, published only when changed: the fields left out of equality
            # (parents, projection, chat ids) are read from it and must not go stale (#5136).
            self.overview = overview
        # Only once the snapshot is current. On the loop: it schedules a message and
        # publishes, neither of which is thread-safe.
        try:
            self._keep_warm_at = keep_warm.tend_waiting_chats(
                self._app, overview.cards, degraded=overview.degraded, now=datetime.now(UTC),
                projection=overview.projection,
            ) if may_send else None
        except Exception:  # noqa: BLE001 -- a ping is never worth a failed pass
            self._keep_warm_at = None
            logger.exception("Keep-warm pings failed")
        try:
            ask_stopped_agents(self._app, overview.cards, degraded=overview.degraded)
        except Exception:  # noqa: BLE001 -- the next pass asks; the row's id keeps it to one
            logger.exception("Asking stopped agents failed")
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
        if may_send and (changed or hold_ended):
            try:
                self._push_needs_you(overview)
            except Exception:  # noqa: BLE001 -- a push is never worth a failed pass
                logger.exception("Needs you push failed")
                # Tried again a hold later by the loop, with no page open or change needed.
                self._hold_ended = True
                self._hold_retry()
                self._rearm.set()
        # Every pass, not only a changed one: a wake whose save failed is tried again. Last, as
        # it waits for a read and another pass may finish meanwhile (#6417).
        if may_send:
            await self._wake_needs_you(overview)
        return changed

    def refresh_soon(self, *, delay: float = 0.0, first_only: bool = False) -> None:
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
            if not first_only and not delay and asyncio.current_task() is not self._soon:
                self._again = True
            return

        self._again = False

        async def run() -> None:
            wait = delay
            initial = first_only
            backoff = watch_retry.Backoff(first=self.RETRY_MIN_S, cap=self.RETRY_MAX_S)
            while True:
                if wait:
                    await asyncio.sleep(wait)
                    if not self._watched():
                        return  # the kept stale marker makes the next connect retry
                try:
                    # A change before this pass starts upgrades a first-list request.
                    initial = initial and not self._again
                    self._again = False
                    if initial:
                        await self.refresh(first_only=True)
                    else:
                        await self.refresh()
                    if self._again:
                        wait = 0.0
                        continue
                    if self.overview is not None:
                        return
                    # Initial scans still pending. Use the same watched backoff as a failure.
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
                warm_at = self._keep_warm_at
                if warm_at is not None:
                    due_at = warm_at if due_at is None else min(due_at, warm_at)
                hold_at = self._push_hold_at
                if hold_at is not None:
                    due_at = hold_at if due_at is None else min(due_at, hold_at)
                standin_at = self._standin_until
                if standin_at is not None:
                    due_at = standin_at if due_at is None else min(due_at, standin_at)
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
                owed = fell_due or (changed and WORK_INPUTS_TOPIC in topics) or (
                    phone_at is not None and datetime.now(UTC) >= phone_at
                )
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
                if standin_at is not None and datetime.now(UTC) >= standin_at:
                    self._standin_until = None  # spent, as above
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
                    if read:
                        await self.refresh()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 -- one bad pass must not stop the refresher
                    logger.exception("work overview refresh failed")
                    self.refresh_soon(delay=self.RETRY_MIN_S)
                self._hold_retry()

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
        request's size (#2236), in one budget: ``BACKFILL_MAX`` per ``BACKFILL_EVERY_S``,
        through the shared metadata cache and its lease, so the same key is never read twice
        across processes.
        """
        overview = self.overview
        issues = getattr(self._app.state, "issues", None)
        refreshers = {
            "issue": getattr(issues, "refresh_issue_records", None),
            "pull": getattr(issues, "refresh_pull_rows", None),
        }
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

# --- one Work -------------------------------------------------------------------------------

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


#: At most this many pictures in the strip; the comment holds the rest. Above the most one
#: comment held in a month (20, #6017), as the large view steps through them.
SCREENSHOTS_MAX = 24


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


def work_timeline_of(
    app: Any, ref: WorkRef, card: WorkCard, parts: Sequence[work_timeline.Event] = ()
) -> work_timeline.Timeline | None:
    """What happened to the Work, in order, and who had it (#5948), or ``None`` when nothing
    is recorded or the records cannot be read: the page then shows no timeline. An epic's
    ``parts`` add their starts, merges and completions (#5958)."""
    store = getattr(app.state, "control_db", None)
    if store is None:
        return None
    try:
        rows = store.work_timeline_rows(ref.work_id, ref.repository, ref.number)
    except Exception:  # noqa: BLE001 -- unreadable: the page shows no timeline
        logger.debug("work timeline read failed for %s", ref.work_id, exc_info=True)
        return None
    if (ledger := run_evidence_ledger(app)) is not None:
        # Its finished test runs (#5950); a read that fails gives none, as the ledger logs.
        rows = {**rows, "runs": ledger.rows(work_id=ref.work_id)}
    sizes = {
        output.url.lower(): _size_text(output.additions, output.deletions, output.files)
        for output in card.outputs
        if output.files is not None
    }
    return work_timeline.build(rows, sizes=sizes, extra=parts)


def run_evidence_ledger(app: Any) -> RunEvidenceLedger | None:
    """The runtime's run evidence ledger, read in place: append-only lines, one file per Work,
    so a reader needs no runtime call and the page key can watch its file (#5950)."""
    jobs = getattr(getattr(app.state, "config", None), "jobs", None)
    path = getattr(jobs, "path", None)
    return RunEvidenceLedger(path / EVIDENCE_DIRNAME) if path is not None else None


def run_evidence_mark(app: Any, work_id: str) -> tuple[int, int] | None:
    """The Work's evidence file's change time and size, which move with each finished run
    (#5950); None without one."""
    ledger = run_evidence_ledger(app)
    try:
        stat = ledger.path(work_id).stat() if ledger is not None else None
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size) if stat is not None else None


def _size_text(additions: int | None, deletions: int | None, files: int) -> str:
    """A pull request's source change as the Result section words it."""
    if not files:
        return "no source change"
    return f"+{additions}/−{deletions} · {files} {'file' if files == 1 else 'files'}"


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
    # Where a message sent to the Work goes (#2218); None when no chat can take one now.
    message_target: MessageTarget | None = None
    # The Work's newest action press and what became of it (#2237), or None.
    last_action: WorkActionPress | None = None
    # The chat that set the Work's date (#5766), as its address and name; None without one.
    date_by: tuple[str, str] | None = None
    # The name the operator gave the Work on this deck, "" for the derived title (#2328).
    custom_title: str = ""
    # The Work's persisted decision record (#2328), or None before the verify worker wrote it.
    resolution: WorkResolution | None = None
    # This Work's pull requests shipped with findings left to fix in it, so the page says
    # the review never passed (D12).
    shipped: tuple[str, ...] = ()
    # The issue's parent and sub-issues (#3622), or None when it is in no tree.
    tree: work_tree.WorkTree | None = None
    # The Diagram button (#3827), or None while no chat of the Work has drawn one.
    diagram: WorkDiagram | None = None
    # The issue's own text as the page shows it (#4101), "" when there is none to show.
    issue_text: str = ""
    # The agent's screenshots of the change (#4992), or None while it posted none.
    screenshots: WorkScreenshots | None = None
    # What happened to the Work and who had it (#5948), or None when nothing is recorded.
    timeline: work_timeline.Timeline | None = None
    standin_replies: tuple[tuple[str, str, str], ...] = ()
    # Moves when the Work's conversations with people do (#6471); None on a deck with none.
    threads_mark: int | None = None
    # The one message that waits in them, for the card's Don't send (#6563); None with several,
    # as a press there could not say which.
    draft: Draft | None = None
    # When the reads behind its card began (``WorkPart.began_s``).
    read_s: float = field(default=0.0, compare=False)

    @property
    def stage(self) -> str:
        """How far its change has got (#7063); an epic tells of its parts instead."""
        epic = self.tree is not None and (self.tree.children or self.tree.counts)
        return "" if epic else shown_stage(self.card, self.status)

    @property
    def asks_about_draft(self) -> bool:
        return self.draft is not None and self.status.summary.startswith(DRAFT_STEP)

    @property
    def presentation_heads(self) -> dict[str, str]:
        """Only offer the displayed revision. A cached fallback is not a Controller read."""
        view = self.card.controller
        current = view and view.known and not view.old_since
        linked = {p.ref.lower(): p.head for p in view.pulls} if current else {}
        heads = {}
        for output in (*self.card.outputs, *self.card.earlier_outputs):
            pull = f"{output.repository.lower()}#{output.number}"
            head = linked.get(pull, "") if view else output.head
            heads.setdefault(pull, head if re.fullmatch("[a-f0-9]{40}", head) else "")
        return heads

    @property
    def epic(self) -> work_tree.WorkTree | None:
        """The tree when the status card speaks for an epic (#5958): an open issue whose
        sub-issues are listed (not a map) and that has no pull request of its own, so its
        card says how far the parts are rather than "no pull request"."""
        tree = self.tree
        card = self.card
        if tree is None or not tree.epic or card.outputs:
            return None
        if card.finished_at is not None or card.awaiting_finish:
            return None
        return tree

    @property
    def last_event(self) -> work_timeline.Event | None:
        """The newest thing the timeline tells (#5948), the status card's Last line. An epic's
        parts' events stay out of it: Last is the epic's own newest note (#5958)."""
        rows = self.timeline.rows if self.timeline is not None else ()
        parts = set(self.tree.events) if self.tree is not None else set()
        own = (row.event for row in reversed(rows) if row.event is not None)
        return next((event for event in own if event not in parts), None)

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
    def status(self) -> WorkStatus:
        return work_status(self.card)

    @property
    def line(self) -> WorkStatus:
        """The page's status box: the same one status as everything else on it (#2944)."""
        return self.status

    @property
    def attention(self) -> OperatorAttention | None:
        """The same operator category the front page's row shows (#2236), judged on the same
        status."""
        return operator_attention(self.card, self.status)

    @property
    def buttons(self) -> tuple[ActionButton, ...]:
        """The same controls the front page's row offers (#2237)."""
        return buttons(
            self.card,
            self.attention,
            self.status.where_href,
            page=True,
            chat=self.open_chat,
        )

    @property
    def finish_control(self) -> ActionButton | None:
        """Finish beside the headline when its actions offer none (#3187)."""
        return finish_control(self.card, self.attention)

    @property
    def issue_ticks(self) -> tuple[tuple[str, str, bool, str, str], ...]:
        """The ticks read from lines of the issue's text (#6035, #6124): name, label, whether
        ticked, and what ticking and unticking sends the agent. None on a Work that is
        finished or not the Controller's, or whose text is not read."""
        if self.card.controller is None or self.card.work_state == "done" or not self.issue_text:
            return ()
        text = self.issue_text
        return (
            (
                "draft-only",
                "Draft only — wait for my go-ahead",
                new_work.is_draft_only(text),
                new_work.DRAFT_ONLY_ON,
                new_work.DRAFT_ONLY_OFF,
            ),
            (
                "show-first",
                "Show me the changes before merge",
                new_work.is_show_first(text),
                new_work.SHOW_FIRST_ON,
                new_work.SHOW_FIRST_OFF,
            ),
        )

    @property
    def star_control(self) -> ActionButton:
        """Star, or Unstar on a starred Work (#3116), beside the status headline."""
        return star_control(self.card)

    @property
    def last_action_followed(self) -> str:
        """The newest press in the past tense once it was acted on, else "" (#2460).

        A Merge is acted on once the Work merged.
        """
        press = self.last_action
        if press is None or press.state != "sent" or press.reserved is None:
            return ""
        if press.action == MERGE:
            if all_landed(self.card):
                return "Merge asked; merged"
        return ""

    @property
    def open_chat(self) -> tuple[str, str] | None:
        """``(session key, path)`` of the chat a desktop opens beside this Work (#2345); the
        same chat a phone's front-page row opens (``opening_chat``, #2512)."""
        return opening_chat(self.message_target, self.chats, self.card.main_chat)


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


async def _page_thread(times: StepTimes | None, read: Callable, *args):
    """Separate pool wait, worker time and return to the loop on slow opens (#6244)."""
    if times is None:
        return await asyncio.to_thread(read, *args)
    name = getattr(read, "__name__", "worker")

    def run():
        times.begin(name)
        try:
            return read(*args)
        finally:
            times.begin(name + ".resume")

    times.begin(name + ".queue")
    result = await asyncio.to_thread(run)
    times.begin("loop")
    return result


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
        self.phases: list[tuple[str, float]] = []
        self._guard = threading.Lock()
        self.mode = ""

    def begin(self, name: str) -> None:
        # Only the loop or the one worker it awaits appends. A cancelled wait can
        # leave that worker running, so never iterate the live list in a log.
        with self._guard:
            self.phases.append((name, time.perf_counter()))

    def trace(self, *, interrupted: bool = False) -> str:
        with self._guard:
            phases = self.phases.copy()
            end = time.perf_counter()
        parts = []
        for name, start in reversed(phases):
            suffix = "(unfinished)" if interrupted and not parts else ""
            parts.append(f"{name}={(end - start) * 1000:.1f}ms{suffix}")
            end = start
        return " ".join(reversed(parts))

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
        steps = " ".join(f"{name}={ms:.0f}ms" for name, ms in self.steps.items())
        if self.mode:
            steps += f" navigation={self.mode}"
        if ran := steps_since(self.started):
            steps += f" loop=[{ran}]"
        trace = self.trace()
        if not trace:
            return steps
        try:
            load = f"{os.getloadavg()[0]:.1f}"
        except (AttributeError, OSError):
            load = "unknown"
        return f"{steps} load1={load} phases=[{trace}]"


async def _reread_issue(
    app: Any, ref: WorkRef, facts: WorkFacts, *, publish: bool = True
) -> bool:
    return await _reread_tree_issue(app, ref, facts)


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


def _date_by(state: Any, date: WorkDate | None) -> tuple[str, str] | None:
    """The chat that set a Work's date; None for the Later button's, which names none."""
    if date is None or not date.set_by:
        return None
    chat = state.sessions.get(date.set_by)
    return state.chat_path_for_session(date.set_by), getattr(chat, "display_title", "") or "a chat"


async def load_work_card(app: Any, ref: WorkRef) -> WorkCard | None:
    """One issue's card, whether or not the deck lists it as a Work (#5766); None when GitHub
    has no such issue. Raises when anything it reads cannot be read: what it asks is decided
    on this card, so a half-read one must not pass for a quiet one."""
    from ..epic_preview import read_issue

    degraded: list[str] = []
    token = _DEGRADED.set(degraded)
    try:
        snapshot = await gather_pass_off_loop(app)
        work = snapshot.projection.get(ref)
        candidates = [SimpleNamespace(ref=ref, work=work)]
        await controller_view.read_views(app, [ref.work_id])
        read = functools.partial(gather_facts, app, snapshot, candidates, strict=True)
        facts = (await asyncio.to_thread(read))[ref.work_id]
        if await _reread_issue(app, ref, facts):
            facts = (await asyncio.to_thread(read))[ref.work_id]
        absent = not facts.record and await read_issue(ref.repository, ref.number) is None
        if not facts.record and not absent:
            # GitHub answers now, and the failed read before it holds the next one back.
            await app.state.issues.refresh_issue_records(
                [(ref.repository, ref.number)], limit=1, ignore_backoff=True
            )
            facts = (await asyncio.to_thread(read))[ref.work_id]
            if not facts.record:
                raise RuntimeError(f"the issue record of {ref.work_id} could not be read")
        card = None
        if not absent:
            card = _card(app, snapshot, ref, work, jobs=[], claims=None, facts=facts)[0]
        _note_interactions_unknown(app)
    finally:
        _DEGRADED.reset(token)
    if degraded:  # also when GitHub has no such issue: a half-read pass decides nothing
        raise RuntimeError(f"{ref.work_id} was only partly read: {', '.join(degraded)}")
    return card


async def _pass_since(
    app: Any, since: float, times: StepTimes | None
) -> tuple[_Pass, datetime, float]:
    """What every Work's card reads, and when its reads began: at ``since`` or later. Pages that
    ask close together share one (#6910)."""
    lock = getattr(app.state, "work_pass_lock", None)
    if lock is None:
        lock = app.state.work_pass_lock = asyncio.Lock()
    async with lock:
        last = getattr(app.state, "work_shared_pass", None)
        if last is None or last[2] < since:
            began, began_s = datetime.now(UTC), time.monotonic()
            # What another program saved about chats, though it may not have rung yet.
            if take_in := getattr(app.state, "take_in_saved", None):
                await take_in()
            last = (await gather_pass_off_loop(app, times), began, began_s)
            app.state.work_shared_pass = last
        return last


async def read_work_part(
    app: Any,
    ref: WorkRef,
    *,
    workspace: bool = False,
    since: float | None = None,
    pass_since: float | None = None,
    times: StepTimes | None = None,
) -> WorkPart | None:
    """One Work's part of a pass, in the program that makes the passes. ``since``: nothing older
    than this will do, but a last whole pass that began at ``pass_since`` or later. None: the
    last whole pass, or no answer."""
    held: HeldPass | None = getattr(app.state, "work_held_pass", None)
    if since is None:
        return held.part(ref.work_id) if held is not None else None
    if (
        held is not None
        and pass_since is not None
        and held.began_s >= pass_since
        and ref.work_id in held.whole
    ):
        if (part := held.part(ref.work_id)) is not None:
            return part
    lap = times.lap if times is not None else (lambda _name: None)
    begin = times.begin if times else (lambda _: None)
    begin("full")
    snapshot, began, began_s = await _pass_since(app, since, times)
    work = snapshot.projection.get(ref)
    lap("pass")
    begin("runtime_queue")
    queue = await runtime_queue(app, work_id=ref.work_id, times=times)
    begin("runtime_jobs")
    jobs = await runtime_jobs(app, [ref.work_id], queue=queue, times=times)
    lap("jobs")
    claims = (await _page_thread(times, _read_claims, _db_path(app), [ref.work_id]))[ref.work_id]
    lap("stores")
    inspected = None
    if workspace:
        known = _workspace_facts(app, snapshot, ref, jobs=jobs, claims=claims)
        inspected = await asyncio.to_thread(known.build) if known.known else None
        lap("workspace")
    # The same facts the front page reads, so the Work page agrees with it (#2229).
    candidate = SimpleNamespace(ref=ref, work=work)
    begin("controller")
    await controller_view.read_views(app, [ref.work_id])
    facts = (await _page_thread(times, gather_facts, app, snapshot, [candidate]))[ref.work_id]
    lap("facts")
    begin("card")
    card, chats = _card(
        app,
        snapshot,
        ref,
        work,
        jobs=jobs,
        claims=claims,
        facts=facts,
        workspace=inspected,
    )
    card = _settled(app, card)
    lap("card")
    named = (
        work is not None
        or in_inventory(snapshot.state.db, ref)
        or ref.work_id in (snapshot.dates or ())  # listed for its date alone (#5766)
        # Or only a workspace claim or a Run's chat names it.
        or _workspace_facts(app, snapshot, ref, jobs=jobs, claims=claims).known
    )
    title = snapshot.titles.get(ref.work_id, "")
    return WorkPart(card, chats, facts, title, began, began_s, inspected, named)


async def _work_part(app: Any, ref: WorkRef, **how: Any) -> WorkPart | None:
    """``read_work_part`` where the passes are made: the background program of a pair, or here.
    Without its answer this program reads for itself, from its copies of the lists."""
    copy = getattr(app.state, "page_copy", None)
    if copy is None:
        return await read_work_part(app, ref, **how)
    times = how.pop("times", None)
    try:
        part = await copy.work_part(ref, **how)
    except RuntimeError as error:  # ``NotLive``, or it failed there
        logger.info("%s is read here: %s", ref.work_id, error)
        return await read_work_part(app, ref, times=times, **how)
    if times:
        times.lap("pass")
    return part


async def load_work_detail(
    app: Any,
    ref: WorkRef,
    *,
    workspace: bool = False,
    times: StepTimes | None = None,
    wait_for_issue: bool = True,
    pass_since: float | None = None,
) -> WorkDetail | None:
    """One Work's page, or None when nothing on the deck names it.

    ``wait_for_issue=False`` draws a page from the issue record and text the deck holds and
    reads GitHub behind it (#4639): a text never read is drawn empty and swapped in. The
    record of a Work with none yet is still waited for, and so is an action press, which
    decides on what the record says.

    ``workspace=True`` inspects the workspace (bounded git reads, in a thread), for what reads
    the Work's checkouts: its diff, and where a new chat of it runs.

    ``pass_since``: a pass that began then or later (monotonic) will do. Without it nothing read
    before this call is used, as an action press needs.
    """
    part = await _work_part(
        app, ref, workspace=workspace, since=time.monotonic(), pass_since=pass_since, times=times
    )
    if part.facts.record and not wait_for_issue:
        _reread_issue_behind(app, ref, part.facts)
    elif await _reread_issue(app, ref, part.facts):
        part = await _work_part(app, ref, workspace=workspace, since=part.began_s, times=times)
    facts = part.facts
    if (
        not part.named
        and not facts.awaiting_finish
        and not facts.start_label  # an issue no agent works on yet is a Work too (#3558)
        # A parent issue's row, and each sub-issue its page lists, opens its page whether or
        # not an agent works on it (#3622).
        and work_tree.sub_issue_counts(facts.record) is None
        and work_tree.parent_ref(facts.record) is None
    ):
        return None
    return await _work_detail(app, ref, part, wait_for_issue=wait_for_issue, times=times)


def _workspace_facts(app: Any, snapshot: _Pass, ref: WorkRef, *, jobs: Any, claims: Any) -> Any:
    """What the deck knows of the Work's workspace, before any git read."""
    assistant = getattr(app.state, "assistant", None)
    return gather_work_workspace(
        snapshot.state,
        ref,
        board=snapshot.board,
        git_contexts=assistant.contexts if assistant is not None else None,
        jobs=jobs,
        claims=claims,
    )


def _saved_since(app: Any, ref: WorkRef, part: WorkPart) -> bool:
    """Whether a press, a name or a date was saved that ``part`` may not know. Presses end in
    any order, so not only the newest one is asked."""
    control = getattr(app.state, "control_db", None)
    if control is None:
        return False
    if not all(press.done_before(part.began) for press in control.load_work_actions(ref.work_id)):
        return True
    try:
        date = control.work_date(ref.work_id)
    except sqlite3.Error:
        return True  # not known, so not from an old pass
    if date is not None and not date.ahead(part.began):
        date = None
    return date != part.facts.date or part.custom_title != _custom_titles(app).get(ref.work_id, "")


async def load_held_detail(
    app: Any, ref: WorkRef, *, times: StepTimes | None = None
) -> WorkDetail | None:
    """One Work's page from the last front-page pass, waiting for no new pass, no job queue,
    no git and no GitHub (#5785); None when that cannot draw it and ``load_work_detail`` must.

    Its card is as old as that pass, so a page drawn from it must be corrected by a later
    build: the Work page's stream makes one as it connects. Nothing is decided on it. A Work
    with a press, name or date newer than the pass is not drawn from it: the person would see
    their own press undone.
    """
    part = await _work_part(app, ref, times=times)
    if part is None:
        return None
    if _saved_since(app, ref, part):
        return None
    state = app.state.app_state
    if not any(leg in state.sessions for chat in part.chats for leg in chat.legs) and any(
        leg in state.sessions for legs in live_chats.work_chats(state, ref.work_id) for leg in legs
    ):
        return None  # its chat was let go, and opening this page just loaded it (#3229)
    detail = await _work_detail(app, ref, part, held_only=True, times=times)
    tree = detail.tree
    if tree is not None and (tree.unreadable or (tree.diagram and tree.diagram.partial)):
        return None  # sub-issues or a map never read yet: the whole build waits for them
    _reread_issue_behind(app, ref, part.facts)
    return detail


async def _work_detail(
    app: Any,
    ref: WorkRef,
    part: WorkPart,
    *,
    wait_for_issue: bool = False,
    held_only: bool = False,
    times: StepTimes | None,
) -> WorkDetail:
    """The Work page around a card: its issue's text and tree, and the deck's own records.
    ``held_only`` waits for no GitHub read, not even of something never read."""
    card, chats, facts, state = part.card, part.chats, part.facts, app.state.app_state
    lap = times.lap if times else (lambda _: None)
    if times:
        times.begin("held.tree" if held_only else "full.tree")
    # One set of reads, so the tree and the issue's text share one refresh behind the page.
    reads = _TreeReads(ref, getattr(app.state, "issues", None), held_only=held_only)
    # A map's diagram is drawn from the body, so a map waits for one never read.
    labels = facts.record.get("labels") if isinstance(facts.record, Mapping) else None
    wait_for_text = wait_for_issue or wayfinder_map.is_map(
        labels if isinstance(labels, list) else ()
    )
    issue_text = page_text(
        await reads.read("issue_body", ref.repository, ref.number, wait=wait_for_text)
    )
    if times:
        times.begin("tree")
    tree = await _work_tree(app, ref, facts.record, reads=reads, times=times)
    if reads.stale:
        _refresh_tree(app, ref, reads)
    lap("tree")
    if times:
        times.begin("rest")
    control = getattr(app.state, "control_db", None)
    presses = control.load_work_actions(ref.work_id, limit=1) if control is not None else ()
    resolution = control.work_resolution(ref.work_id) if control is not None else None
    detail = WorkDetail(
        card=card,
        workspace=part.workspace,
        chats=chats,
        read_s=part.began_s,
        last_action=_this_round(presses[0], card.round_started_at) if presses else None,
        standin_replies=tuple(control._query(
            "SELECT t.chat,t.status,s.status FROM standin_turns t JOIN standin_sends s"
            " ON s.previous=t.id WHERE t.work_id=? ORDER BY s.rowid DESC", (ref.work_id,)
        )) if control is not None else (),
        date_by=_date_by(state, card.date),
        custom_title=part.custom_title,
        resolution=resolution,
        shipped=_shipped_of(state, ref, card),
        tree=tree,
        issue_text=issue_text,
        diagram=await _page_thread(times, work_diagram, app, ref, chats),
        screenshots=await _page_thread(times, work_screenshots, app, ref),
        timeline=await _page_thread(
            times,
            work_timeline_of, app, ref, card, tree.events if tree is not None else ()
        ),
        message_target=message_target(card, chats, _can_send(app)),
        threads_mark=control.work_threads_mark(ref.work_id)
        if control is not None and app.state.config.messages.socket else None,
        draft=_only_draft(control, ref.work_id)
        if control is not None and app.state.config.messages.socket else None,
    )
    lap("rest")
    return detail


def _only_draft(control: Any, work_id: str) -> Draft | None:
    places = [link.place for link in control.work_threads(work_id)]
    found = list(control.open_drafts(places).values()) if places else []
    return found[0] if len(found) == 1 and found[0].state == WAITING else None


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
    when it has none: moves whenever a child's row, or its sub-issue count, does (#3622). A
    sub-issue folded into such a row follows it too, for its list of the others (#6187)."""
    front = getattr(overview, "front", None)
    if front is None:
        return ""
    for row in front.rows:
        if not (row.children or row.progress):
            continue
        if work_id in (row.card.work_id, *(child.card.work_id for child in row.children)):
            return row.revision
    return ""


async def _work_tree(
    app: Any, ref: WorkRef, record: Any, *, reads: _TreeReads | None = None,
    times: StepTimes | None = None,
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
    front = getattr(_overview(app), "front", None)
    waits_on_another = {key for row in getattr(front, "rows", ()) for key in row.held}
    reads = reads or _TreeReads(ref, issues)

    def line_of(item: Mapping) -> work_tree.TreeLine:
        child = WorkRef.from_issue(IssueRef(item["repository"], item["number"]))
        return work_tree.tree_line(
            child,
            ref,
            title=str(item.get("title") or ""),
            state=str(item.get("state") or "open"),
            row=rows.get(child.work_id),
            href=work_href(child.work_id),
            held=waits_on_another,
        )

    parent_line = parent_counts = None
    siblings: tuple[work_tree.TreeLine, ...] = ()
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
        if counts is None:
            # Never waits for GitHub: the epic's name stands alone until its list is held.
            parent_counts = work_tree.sub_issue_counts(found)
            others = await reads.read("sub_issues", parent.repository, parent.number, wait=False)
            siblings = tuple(line_of(item) for item in others or ())
            if siblings:
                siblings, _ = await _page_thread(times, _epic_parts, app, siblings, times)
    children: list[work_tree.TreeLine] = []
    items: Sequence[dict] | None = None
    unreadable = False
    if counts is not None:
        items = await reads.read("sub_issues", ref.repository, ref.number)
        unreadable = items is None
        children = [line_of(item) for item in items or ()]
    diagram = await _wayfinder_diagram(app, ref, record, items or (), rows, reads=reads)
    events: tuple = ()
    if children:
        children, events = await _page_thread(times, _epic_parts, app, children, times)
    if reads.stale:
        _refresh_tree(app, ref, reads)
    return work_tree.WorkTree(
        parent_line, tuple(children), counts, unreadable, diagram, events=() if diagram else events,
        siblings=siblings, parent_counts=parent_counts,
    )


def _epic_parts(
    app: Any, children: Sequence[work_tree.TreeLine], times: StepTimes | None = None,
) -> tuple[tuple[work_tree.TreeLine, ...], tuple]:
    """An epic's parts with their newest activity, size and timeline events (#5958), from the
    deck's own records and the pull request cache; no GitHub call. A failed read leaves
    the parts as GitHub listed them."""
    refs = [WorkRef.from_work_id(child.work_id) for child in children]
    store = getattr(app.state, "control_db", None)
    reader = getattr(store, "epic_part_rows", None)
    if reader is None:
        if times:
            times.begin("epic.unavailable")
        return tuple(children), ()
    try:
        if times:
            times.begin("epic.sql")
        rows = reader([(r.work_id, r.repository, r.number) for r in refs])
    except Exception:  # noqa: BLE001 -- unreadable: the parts show without sizes or times
        if times:
            times.begin("epic.failed")
        logger.debug("epic parts read failed", exc_info=True)
        return tuple(children), ()
    if times:
        times.begin("epic.links")
    pulls = {str(pull) for _work_id, pull, _at, _merged in rows.get("pulls", ())}
    pulls |= {str(pull) for _work_id, pull, _at in rows.get("merges", ()) if pull}
    urls = {pull.lower(): work_timeline._pull_url(pull) for pull in pulls}
    cached = _cached_pulls(app, [url for url in urls.values() if url], times=times)
    if times:
        times.begin("epic.sizes")
    held = {pull: cached.get(url.lower()) if url else None for pull, url in urls.items()}
    sizes = {pull: source_size(row) if row else None for pull, row in held.items()}
    states = {p: (pull_state(r), str((r or {}).get("baseRefName") or "")) for p, r in held.items()}
    return work_tree.with_parts(children, refs, rows, sizes, states)


class _TreeReads:
    """A Work page tree's GitHub reads, drawn from what the cache holds (#3739).

    A held value is used even when out of date, so opening a page never waits on GitHub
    for a map its webhooks keep current; only a read with nothing held waits, and not even
    that with ``wait=False`` (#4639), which returns None and leaves it stale. Each read is
    kept, with whether it was out of date, so ``_refresh_tree`` can re-read them afterwards
    and tell the open pages to redraw only when GitHub's answer moved."""

    def __init__(self, ref: WorkRef, issues: Any, *, held_only: bool = False) -> None:
        self.ref = ref
        self.issues = issues
        self.held_only = held_only  # no read waits, whatever it asks (#5785)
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
        if value is None and wait and not self.held_only:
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

# The Work page's sections, in the order the page shows them (#2218): the status story with its
# controls, the open question boxes, the issue's tree, then what came of the Work. The chat
# opens beside it, so nothing here repeats the chat (#5785).
WORK_SECTIONS = (
    "epic",  # the epic's name and its parts, one tap apart (#6187)
    "status",
    "agent",  # the agent's chat, first of the Work's chats (#6471)
    "people",  # only a number that moves when a conversation with people does (#6471)
    "more",  # the ⋯ panel's live part (#6070)
    "questions",
    "tree",
    "result",
    "timeline",
    "screenshots",
    "issue",
    "resolution",
)


# What each Work page section reads of the Work (#3228), from ``work_detail.html``, so a live
# build renders only the sections whose inputs moved: a review verdict moves the status and the
# result, but not the issue's text or the resolution.
# ``line`` is the status as of the build, which also carries what moves with the clock. A
# section that starts reading more of the Work must say so here, or it shows stale markup.
SECTION_INPUTS: dict[str, Callable[[WorkDetail, Any], tuple]] = {
    # The status reads the whole card through its controls, and moves with every chat.
    "status": lambda d, line: (
        d.card, line, d.date_by, d.last_action, d.message_target, d.custom_title, d.chats,
        # Its controls and notes, as rendered: derived from the fields above today, named
        # here so a control that starts reading something else cannot go stale.
        d.attention, d.buttons, d.finish_control, d.star_control,
        d.last_action_followed, d.diagram, d.shipped, d.standin_replies,
        # The Last line (#5948), and the Result's pull requests the Controller rows leave out.
        d.last_event, d.card.outputs, d.draft,
        # An epic's card (#5958): its parts' kinds and sizes.
        d.tree,
    ),
    "agent": lambda d, line: (d.threads_mark is None, d.open_chat, d.card.said, d.card.said_at),
    "people": lambda d, line: (d.threads_mark,),
    "more": lambda d, line: (d.card.work_id, d.card.href, d.star_control, d.card.controller),
    # The open question boxes (#5400): fetched by the page, so drawn again only when a chat
    # starts or stops asking, never on a status tick that would clear a pick being made.
    "questions": lambda d, line: (
        d.card.work_id,
        line.asks_held,
        tuple(
            (a.session_key, a.interaction, a.question, a.question_ids)
            for a in d.card.attention
            if a.asks
        ),
        d.card.working_box,
    ),
    "epic": lambda d, line: (d.tree.line if d.tree is not None else None, d.card.work_id),
    # The issue's parent and sub-issues (#3622), each line as the front page last drew it.
    "tree": lambda d, line: (d.tree,),
    "result": lambda d, line: (
        d.card.outputs,
        d.card.earlier_outputs,
        d.presentation_heads,
        d.card.work_id,
        d.card.staging,
        d.card.verification,
        d.tree is not None and d.tree.epic,
    ),
    "timeline": lambda d, line: (d.timeline,),
    "screenshots": lambda d, line: (d.screenshots,),
    "issue": lambda d, line: (d.card.work_id, d.issue_text, d.issue_ticks),
    "resolution": lambda d, line: (d.resolution,),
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
    line = detail.line
    template = templates.get_template("partials/work_detail.html")
    rendered: dict[str, tuple[tuple, str]] = {}
    for name in names:
        inputs = SECTION_INPUTS[name](detail, line)
        kept = previous.get(name)
        if kept is not None and kept[0] == inputs:
            rendered[name] = kept
            continue
        work_counter.count(work_counter.WORK_SECTION)
        rendered[name] = (inputs, template.render(section=name, detail=detail, status=line))
    return rendered


# The ``/events?view=`` values that show Works. Every other page's stream neither subscribes to
# ``works`` nor sends it.
WORKS_INDEX_VIEW = "works-index"
# The Inbox page (#5349, ``/inbox``): Needs you as cards, its count and the rest of the deck.
WORKS_INBOX_VIEW = "works-inbox"
# The front page as chats (#5763, ``chats_front.html``).
WORKS_CHATS_VIEW = "works-chats"
WORKS_VIEWS = frozenset({WORKS_INDEX_VIEW, WORKS_INBOX_VIEW, WORKS_CHATS_VIEW})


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
) -> str:
    """One part of ``work_front.html``; ``renders`` and ``sent`` as in ``front_row_html``."""
    html = templates.get_template("partials/work_front.html").render(
        work_overview=overview,
        part=part,
        row_html=front_row_html(overview, renders=renders, part=part, sent=sent),
    )
    if sent is not None:
        forget_unsent(sent, part, html)
    return html


def chats_front(app: Any, overview: WorkOverview | None) -> tuple[ChatRow, ...]:
    """The front page's Works as chats (#5763), with when each was last opened read fresh."""
    if overview is None:
        return ()
    reader = getattr(getattr(app.state, "control_db", None), "works_opened", None)
    return chat_rows(overview.front, since=overview.since, opened=reader() if reader else {})


def chats_starred(overview: WorkOverview | None) -> tuple[ChatRow, ...]:
    """The starred Works' faces above that list (``star_rows``)."""
    return star_rows(overview.front, since=overview.since) if overview is not None else ()


def render_chat_rows(
    templates: Any,
    rows: Sequence[ChatRow],
    part: str,
    *,
    renders: RowRenders | None = None,
    sent: dict | None = None,
) -> Markup:
    """The ``list`` of chats, or the ``starred`` strip above it: the front page's keyed rows
    again, each built once per revision, and one a stream's reader holds sent as a stub."""
    module = templates.get_template("partials/chat_rows.html").module
    strip = part == "starred"
    shown: set[str] = set()
    html = []
    for row in rows:
        # Its own revision in the strip: holding the row in the list is not holding its star.
        revision = row.star_revision if strip else row.revision
        if sent is not None and mark_sent(sent, shown, part, row.work_id, revision):
            html.append(row_stub(row.work_id, revision))
            continue
        macro = module.star if strip else module.row
        build = functools.partial(macro, row, revision)
        key = ("chats", part, row.work_id, revision)
        html.append(renders.get(key, build) if renders is not None else Markup(build()))
    out = Markup("\n").join(html)
    if sent is not None:
        forget_unsent(sent, part, out)
    return out


def render_chats_more(templates: Any, overview: WorkOverview) -> Markup:
    """The links under the chats to what their list leaves out (#5763)."""
    return templates.get_template("partials/chat_rows.html").module.more(overview.front)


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
        policy = _policy(app, repository)
    except Exception:  # noqa: BLE001 -- no policy read: no spec-only label known
        return ""
    return str(getattr(policy, "spec_only_label", "") or "")


def _policy(app: Any, repository: str) -> Any:
    """``repository``'s poller manifest policy, read once per overview pass (#5829: the
    release that used to hold it is gone). Raises when the manifests cannot be read."""
    from ..poller_ops import Policy, release_policies

    root = str(app.state.config.poller.root)
    policies = _per_pass(("policies", root), lambda: release_policies(root))
    return policies.get(repository.lower()) or Policy()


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
